"""Mail lesen/senden über ein hinterlegtes Konto des Users."""
from __future__ import annotations

import datetime as _dt
import hashlib
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated
from urllib.parse import quote

import httpx
from aiosmtplib.errors import SMTPRecipientsRefused
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from fastapi.responses import StreamingResponse
from pydantic import AfterValidator
from sqlmodel import Session, select
from starlette.concurrency import run_in_threadpool

from ..core import jobs
from ..core.crypto import decrypt, seal_json
from ..core.db import engine, get_session
from ..core.ratelimit import check_rate_limit
from ..dav.client import DavUrlError
from ..events import bus
from ..mail import cache as cache_mod
from ..mail import imap as imap_mod
from ..mail import migrate as migrate_mod
from ..mail import scan as scan_mod
from ..mail import security as security_mod
from ..mail import smtp as smtp_mod
from ..mail import timing
from ..mail.counts_control import counts_gate
from ..models import CachedMessage, FolderSync, MailAccount, MailIdentity, ScheduledMail, User
from ..schemas import (
    MAX_ATTACHMENTS_B64_BYTES,
    BatchLabelRequest,
    BatchRequest,
    MessageDetail,
    MessageHeader,
    MigrateRequest,
    ScheduleCreate,
    SendRequest,
    TransferRequest,
    UnifiedHeader,
)
from .deps import get_current_user, require_admin

router = APIRouter(prefix="/api/v1/mail", tags=["mail"])

logger = logging.getLogger(__name__)


@timing.measured("account_lookup")
def _account(account_id: int, user: User, session: Session) -> MailAccount:
    acc = session.get(MailAccount, account_id)
    if acc is None or acc.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Konto nicht gefunden")
    timing.authorize(account_id)
    return acc


# Steuerzeichen (inkl. CR/LF) in Werten, die als IMAP-Befehlsargumente über den
# rohen Socket gehen (Ordnernamen, Label-Keyword, Suchbegriff), ablehnen — sonst
# ließe sich per \r\n eine zweite IMAP-Zeile einschleusen (CRLF-Injection).
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


def _reject_ctrl(*values: str) -> None:
    for v in values:
        if v and _CTRL_RE.search(v):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Ungültige Zeichen im Namen")


def _pruefe_ordner(v: str) -> str:
    """Ordnername aus einem Query-Parameter auf Steuerzeichen prüfen.

    Durchsicht 2026-09-27, Befund 13: _reject_ctrl wurde von Hand aufgerufen und
    dabei auf den vielen Lese-Endpunkten mit `folder: str = "INBOX"` vergessen.
    Als Annotated-Typ ruft pydantic die Prüfung für JEDEN so deklarierten
    Parameter selbst auf - kein Endpunkt kann sie mehr übersehen.
    Antwort bleibt 400 mit derselben Meldung wie bisher (geprüft: HTTPException
    aus einem AfterValidator kommt unverändert beim Client an).
    """
    _reject_ctrl(v)
    return v


# Zentraler Typ für Ordner-Parameter (Befund 13). Verhalten wie vorher: der Wert
# bleibt ein freier String (IMAP-Ordnernamen dürfen Leerzeichen, /, Umlaute und
# UTF-7 enthalten), nur Steuerzeichen inkl. CR/LF sind verboten.
FolderParam = Annotated[str, AfterValidator(_pruefe_ordner)]


# Durchsicht 2026-09-27, Befund 16: der Content-Type eines Anhangs kommt
# unverändert aus der fremden Mail und landete so im Antwort-Header. Praktisch
# entschärft durch Content-Disposition: attachment und X-Content-Type-Options:
# nosniff, bleibt aber eine ungeprüfte Fremdangabe. Deshalb Allowlist: was nicht
# draufsteht, wird als application/octet-stream ausgeliefert (Download statt
# Anzeige). Bewusst OHNE text/html und ohne image/svg+xml - beide könnten im
# Browser-Tab Skript ausführen, wenn jemand die Datei direkt öffnet.
_ATTACHMENT_TYPES_OK = frozenset({
    "application/pdf",
    "application/json",
    "application/rtf",
    "application/zip",
    "application/gzip",
    "application/x-7z-compressed",
    "application/x-tar",
    "application/msword",
    "application/vnd.ms-excel",
    "application/vnd.ms-powerpoint",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.oasis.opendocument.text",
    "application/vnd.oasis.opendocument.spreadsheet",
    "application/vnd.oasis.opendocument.presentation",
    "audio/mpeg", "audio/ogg", "audio/wav", "audio/webm", "audio/mp4",
    "image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp",
    "image/tiff", "image/avif", "image/heic",
    "message/rfc822",
    "text/calendar", "text/csv", "text/plain", "text/vcard", "text/x-vcard",
    "video/mp4", "video/mpeg", "video/ogg", "video/webm", "video/quicktime",
})
_ATTACHMENT_FALLBACK = "application/octet-stream"


def _safer_attachment_type(content_type: str | None) -> str:
    """Content-Type eines Anhangs auf die Allowlist abbilden (Befund 16).

    Parameter wie charset/name werden für den Vergleich abgeschnitten und nur
    charset wieder angehängt, wenn es harmlos aussieht. Alles Unbekannte,
    text/html und image/svg+xml werden zu application/octet-stream.
    """
    roh = (content_type or "").strip()
    if not roh:
        return _ATTACHMENT_FALLBACK
    haupt, _, rest = roh.partition(";")
    haupt = haupt.strip().lower()
    if haupt not in _ATTACHMENT_TYPES_OK:
        return _ATTACHMENT_FALLBACK
    if haupt.startswith("text/") or haupt == "application/json":
        m = re.search(r"charset\s*=\s*\"?([A-Za-z0-9._:+-]{1,40})\"?", rest)
        if m:
            return f"{haupt}; charset={m.group(1)}"
    return haupt


def _valid_keyword(keyword: str) -> None:
    """IMAP-Keyword (Label) auf sichere Atom-Zeichen einschränken: sichtbares ASCII
    ohne Leerzeichen/Klammern/Anführungszeichen/Backslash und ohne Steuerzeichen."""
    if not keyword or not re.fullmatch(r"[\x21-\x7e]+", keyword) or re.search(r'[()\{\}"\\%*\x7f]', keyword):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Ungültiges Label-Keyword")


def _reject_if_too_large(data: SendRequest) -> None:
    """Server-seitige Obergrenze für die Anhang-Gesamtgröße (base64). Schützt vor
    riesigen Uploads, die das Frontend-Limit umgehen — HTTP 413 statt 500/OOM."""
    total = sum(len(a.content_b64 or "") for a in data.attachments)
    if total > MAX_ATTACHMENTS_B64_BYTES:
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "Anhänge zu groß (max. 25 MB)"
        )


def _account_secret(acc: MailAccount) -> str:
    """Entschlüsselt das gespeicherte Konto-Passwort. Schlägt die Entschlüsselung
    fehl (z. B. nach Schlüsselwechsel/Datenkorruption), wird ein sauberes 400
    statt eines unbehandelten 500 geliefert."""
    try:
        return decrypt(acc.secret_enc)
    except ValueError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Zugangsdaten nicht entschlüsselbar")


def _virus_scan_required(user: User) -> bool:
    """Nur dann vor Downloads pruefen, wenn Nutzer und Server ihn aktivieren."""
    return security_mod.flag(user.id, "sec_virus_scan") and scan_mod.clamav_configured()


# Verstaendliche Texte je maschinenlesbarem Grund (scan_reason). Die Antwort
# traegt zusaetzlich die Felder scan_reason/scan_status, damit Browser und App
# den konkreten Grund zuordnen koennen.
_SCAN_GRUNDE = {
    scan_mod.SCAN_REASON_TOO_LARGE: "Datei zu groß zum Virenscan – nicht prüfbar, Download gesperrt",
    scan_mod.SCAN_REASON_SCANNER_UNREACHABLE: "Virenscanner nicht erreichbar – Download gesperrt",
    scan_mod.SCAN_REASON_SCANNER_ERROR: "Virenscanner-Fehler – Download gesperrt",
    scan_mod.SCAN_REASON_NOT_READABLE: "Datei nicht lesbar – Virenprüfung nicht möglich, Download gesperrt",
    scan_mod.SCAN_REASON_EXPORT_CHANGED: "Export hat sich während der Prüfung geändert – Download gesperrt",
    scan_mod.SCAN_REASON_EXPORT_ERROR: "Export nicht prüfbar – Download gesperrt",
}


def _raise_for_scan(befund: str, sig: str, account_id: int, meta: dict | None = None) -> None:
    """Infiziert sperren (403); Fehler und uebersprungene Pruefung als 503.

    ``meta`` identifiert bei Sammelexporten (mbox) die betroffene Mail in der
    Fehlermeldung (Betreff, UID, Ordner, Absender). Es landet NUR im Antworttext
    beim Nutzer, niemals in Logs — dort stehen nur account_id, uid, folder und
    der Grund (Metadaten, keine privaten Mailinhalte).
    """
    if befund == "clean":
        return
    reason = scan_mod.reason_for(befund, sig)
    if reason == scan_mod.SCAN_REASON_INFECTED:
        code = status.HTTP_403_FORBIDDEN
        detail = f"Virus gefunden ({sig}) – Download gesperrt"
        logger.warning("Download gesperrt, Virus gefunden (account_id=%s, reason=%s): %s",
                       account_id, reason, sig)
    else:
        code = status.HTTP_503_SERVICE_UNAVAILABLE
        detail = _SCAN_GRUNDE.get(reason, _SCAN_GRUNDE[scan_mod.SCAN_REASON_SCANNER_ERROR])
        logger.info("Download gesperrt, nicht prüfbar (account_id=%s, reason=%s, status=%s)",
                    account_id, reason, befund)
    if meta is not None:
        # Eindeutige Mail-Identifikation fuer den Nutzer (mindestens Betreff+UID).
        teile = [
            f"Betreff: {meta.get('subject') or '(ohne Betreff)'}",
            f"UID: {meta.get('uid') or '?'}",
            f"Ordner: {meta.get('folder') or '?'}",
        ]
        if meta.get("from"):
            teile.append(f"Absender: {meta['from']}")
        detail = f"{detail} — {', '.join(teile)}"
        logger.info("Export-Sperre identifiert Mail (account_id=%s, uid=%s, folder=%s, reason=%s)",
                    account_id, meta.get("uid"), meta.get("folder"), reason)
    raise scan_mod.ScanBlocked(code, detail, reason, befund)


def _scan_message_or_raise(raw: bytes | str, account_id: int, meta: dict | None = None) -> None:
    """Gemeinsame Pruefung fuer Raw- und mbox-Downloads."""
    try:
        befund, sig = scan_mod.scan_message(raw)
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001 - auch unerwartete Scannerfehler als 503
        logger.info("Nachrichtenscan fehlgeschlagen (account_id=%s)", account_id, exc_info=True)
        befund, sig = "error", "ClamAV-Fehler"
    _raise_for_scan(befund, sig, account_id, meta=meta)


@timing.measured("cache_generation")
def _generation_args(session: Session, account_id: int, folder: str, expected: int | None, *, write: bool = False) -> dict:
    """Bindet UID-Aktionen an die Generation der angezeigten Nachricht.

    Clients ohne Generation müssen bei bereits gecachten Ordnern neu laden /
    aktualisiert werden. Keine stille Verwendung der neuesten Generation für
    eine möglicherweise alte Anzeige. Cachelose Legacy-Reads bleiben möglich.
    """
    stored = session.exec(select(FolderSync.uidvalidity).where(
        FolderSync.account_id == account_id, FolderSync.folder == folder,
    ).limit(1)).first() or 0
    if expected is not None and (expected <= 0 or (stored and expected != stored)):
        raise HTTPException(409, "Postfach hat sich geändert. Ordner neu laden.")
    if write and stored and expected is None:
        raise HTTPException(409, "Nachrichtenidentität fehlt. Ordner neu laden und Client aktualisieren.")
    generation = expected or stored
    return {"uidvalidity": generation} if generation else {}


@router.get("/pool-status")
def pool_status(user: User = Depends(require_admin)) -> dict:
    """Diagnose: Zustand der IMAP-Verbindungen (wer haelt was, seit wann).

    Gedacht fuer die Frage "warum ist dieses Konto dauernd beschaeftigt?" -
    ohne Zugriff auf die Container-Logs war die nicht zu beantworten.
    Liefert nur Metadaten, keine Zugangsdaten.
    """
    from ..mail import idle_watch  # lazy: Scheduler-Modul nicht beim API-Import laden

    return {"pool": imap_mod.pool_status(), "idle": idle_watch.status()}


@router.get("/jobs/{job_id}")
def job_status(
    job_id: str,
    user: User = Depends(get_current_user),
) -> dict:
    """Status eines Hintergrund-Jobs (``background=true`` bei Migration, Transfer,
    Regeln anwenden, Spam-/Papierkorb-Purge, Geburtstags-Sync).

    Liefert ``{id, kind, status, result, error}``; status ist
    ``pending`` → ``running`` → ``done`` | ``error``. Nur der Eigentümer sieht
    seinen Job (die Registry prüft die user_id); unbekannte/fremde IDs → 404.

    BEWUSST VOR den ``/{account_id}/…``-Routen registriert: FastAPI matcht in
    Registrierungs-Reihenfolge, so kann ``jobs`` nie als Konto-ID gelesen werden.
    Der Job lebt nur im Prozessspeicher — nach einem Neustart ist er weg (404)."""
    job = jobs.get_job(job_id, user.id)
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Job nicht gefunden")
    # user_id ist reine Registry-Interna (die Zugriffsprüfung ist oben schon
    # erfolgt) und gehört nicht in die Antwort.
    return {k: v for k, v in job.items() if k != "user_id"}


@router.get("/{account_id}/folders")
def folders(
    account_id: int,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> list[str]:
    acc = _account(account_id, user, session)
    return imap_mod.list_folders(acc, _account_secret(acc))


@router.get("/{account_id}/quota")
def quota(
    account_id: int,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    """Speicherbelegung des Kontos (IMAP QUOTA) — {used, limit} in Bytes oder
    {supported:false}, wenn der Server keine Quota meldet."""
    acc = _account(account_id, user, session)
    # Aus dem Cache bedienen, solange er frisch ist. Grund: jede Abfrage baut eine
    # eigene IMAP-Verbindung auf, und die kostet je nach Konto sehr unterschiedlich
    # viel - am 02.09.2026 gemessen: web.de 43 ms, ein Gmail-Konto 250 ms, ein
    # anderes 8,4 s. Fuer eine reine Anzeige (Speicherbalken), die sich im Laufe
    # von Minuten kaum aendert, ist das nicht zu rechtfertigen: beim Klick durch
    # acht Konten waren das allein hier ueber eine halbe Minute Wartezeit.
    cached = _QUOTA_CACHE.get(account_id)
    if cached and (time.monotonic() - cached[0]) < _QUOTA_TTL:
        return cached[1]
    q = imap_mod.quota(acc, _account_secret(acc))
    antwort = {"supported": False} if not q else {"supported": True, **q}
    _QUOTA_CACHE[account_id] = (time.monotonic(), antwort)
    return antwort


@router.get("/{account_id}/folders/counts")
def folder_counts(
    account_id: int,
    live: bool = False,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> list[dict]:
    """Ordner mit Ungelesen-/Gesamt-Zähler (für die Thunderbird-Ansicht).

    Cache-first: ohne ?live=1 kommt die Liste SOFORT aus dem DB-Cache (kein
    IMAP). Ist der Cache leer (erster Aufruf), wird einmal live geholt. Das
    Frontend zeigt erst den Cache und ruft dann ?live=1 im Hintergrund zum
    Auffrischen. Fällt der Live-Abruf aus, bleibt der Cache stehen.
    """
    acc = _account(account_id, user, session)
    cached = cache_mod.read_folder_counts(session, account_id)
    if not live and cached:
        return _override_unseen_from_cache(session, account_id, cached)
    if not counts_gate.claim(account_id):
        if cached:
            return _override_unseen_from_cache(session, account_id, cached)
        raise HTTPException(503, "Ordner werden gerade aktualisiert. Bitte kurz warten.", headers={"Retry-After": "30"})
    try:
        try:
            out = imap_mod.folder_counts(acc, _account_secret(acc))
        except Exception:  # noqa: BLE001 - Live-Abruf gescheitert: Cache bleibt stehen
            if cached:
                logger.info("Live-Ordnerzaehler fehlgeschlagen, Cache bleibt (account_id=%s)", account_id, exc_info=True)
                return _override_unseen_from_cache(session, account_id, cached)
            raise
        try:
            out = cache_mod.write_folder_counts(session, account_id, out)
        except Exception:  # noqa: BLE001 - Cache-Pflege darf den Abruf nie kippen
            pass
        return _override_unseen_from_cache(session, account_id, out)
    finally:
        counts_gate.finish(account_id)


def _override_unseen_from_cache(session: Session, account_id: int, folders: list[dict]) -> list[dict]:
    """Ungelesen-Zahl je Ordner auf den Cache-Wert setzen (nur für gecachte Ordner),
    damit die Badge immer zur tatsächlich angezeigten Liste passt — auch wenn der
    Server (web.de-Cluster) eine unvollständige/andere Sicht meldet."""
    try:
        cached_names = cache_mod.cached_folder_names(session, account_id)
        unseen_map = cache_mod.unseen_by_folder(session, account_id)
    except Exception:  # noqa: BLE001 - reine Anzeige-Korrektur, nie hart scheitern
        return folders
    for f in folders:
        name = f.get("name")
        if name in cached_names:
            f["unseen"] = unseen_map.get(name, 0)
        # Virtuelle Gmail-Label-Ordner (Alle Nachrichten/Wichtig/Markiert) NIE mit einem
        # Ungelesen-Badge zeigen — sie doppeln nur echte Ordner. Auch nach dem Cache-
        # Override zwingend 0 (der Cache könnte hier sonst wieder Kopien einrechnen).
        kind = (f.get("special") or "") or imap_mod._special_kind(
            (name or "").replace("/", ".").rsplit(".", 1)[-1]
        ) or ""
        if kind in imap_mod._VIRTUAL_GMAIL_KINDS:
            f["unseen"] = 0
    return folders


@router.post("/{account_id}/folders")
def create_folder(
    account_id: int,
    name: str,
    parent: str = "",
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    acc = _account(account_id, user, session)
    _reject_ctrl(name, parent)
    try:
        full = imap_mod.create_folder(acc, _account_secret(acc), name, parent=parent)
    except Exception:  # noqa: BLE001
        logger.warning("Ordner anlegen fehlgeschlagen (account_id=%s)", account_id, exc_info=True)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Ordner anlegen fehlgeschlagen")
    return {"ok": True, "folder": full}


@router.post("/{account_id}/folders/defaults")
def ensure_default_folders(
    account_id: int,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    acc = _account(account_id, user, session)
    try:
        imap_mod.ensure_default_folders(acc, _account_secret(acc))
    except Exception:  # noqa: BLE001
        logger.warning("Standard-Ordner anlegen fehlgeschlagen (account_id=%s)", account_id, exc_info=True)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Standard-Ordner anlegen fehlgeschlagen")
    return {"ok": True}


@router.post("/{account_id}/folders/rename")
def rename_folder(
    account_id: int,
    name: str,
    new_name: str,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    acc = _account(account_id, user, session)
    _reject_ctrl(name, new_name)
    try:
        new_path = imap_mod.rename_folder(acc, _account_secret(acc), name, new_name)
    except Exception:  # noqa: BLE001
        logger.warning("Ordner umbenennen fehlgeschlagen (account_id=%s)", account_id, exc_info=True)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Umbenennen fehlgeschlagen")
    return {"ok": True, "folder": new_path}


@router.post("/{account_id}/folders/move")
def move_folder(
    account_id: int,
    name: str,
    parent: str = "",
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    """Verschiebt einen Ordner unter einen anderen Eltern-Ordner (parent leer =
    oberste Ebene) — Reorganisation der Ordnerhierarchie im selben Konto."""
    acc = _account(account_id, user, session)
    _reject_ctrl(name, parent)
    try:
        new_path = imap_mod.move_folder(acc, _account_secret(acc), name, parent)
    except Exception:  # noqa: BLE001
        logger.warning("Ordner verschieben fehlgeschlagen (account_id=%s)", account_id, exc_info=True)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Ordner verschieben fehlgeschlagen")
    return {"ok": True, "folder": new_path}


@router.delete("/{account_id}/folders")
def delete_folder(
    account_id: int,
    name: str,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    acc = _account(account_id, user, session)
    _reject_ctrl(name)
    try:
        imap_mod.delete_folder(acc, _account_secret(acc), name)
    except Exception:  # noqa: BLE001
        logger.warning("Ordner löschen fehlgeschlagen (account_id=%s)", account_id, exc_info=True)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Ordner löschen fehlgeschlagen")
    return {"ok": True}


# Wie viele Mails der ERSTE Zugriff auf einen noch ungecachten Ordner synchron
# holt. Bewusst klein: der Nutzer soll eine Liste sehen, nicht auf ein ganzes
# Postfach warten. Der Rest kommt unmittelbar danach im Hintergrund.
_FIRST_SYNC_CAP = 20
# Wartezeit auf die Konto-Verbindung fuer INTERAKTIVE Aufrufe. Deutlich kuerzer
# als _LOCK_TIMEOUT (20 s): wer im Browser einen Ordner oeffnet, soll nicht eine
# halbe Minute auf einen Hintergrund-Sync warten, sondern sofort weiterarbeiten.
_UI_LOCK_TIMEOUT = float(os.getenv("SELFMAILER_UI_LOCK_TIMEOUT", "3") or 3)

# Speicherbelegung aendert sich langsam - ein paar Minuten alt ist voellig in
# Ordnung und spart je Abfrage einen kompletten Verbindungsaufbau.
_QUOTA_TTL = float(os.getenv("SELFMAILER_QUOTA_TTL", "600") or 600)
_QUOTA_CACHE: dict[int, tuple[float, dict]] = {}
_PREFETCH_ACTIVE: set[tuple[int, str]] = set()
_PREFETCH_GUARD = threading.Lock()


def _fill_folder_async(account_id: int, password: str, folder: str, cap: int, user_id: int) -> None:
    """Nach dem Erstzugriff den Rest der ersten Seite(n) im Hintergrund nachladen.

    Läuft auf einem eigenen Daemon-Thread mit EIGENER DB-Session (die Session des
    Requests ist danach zu) und lädt das Konto frisch — ein über Sessiongrenzen
    gereichtes Objekt wäre nicht verlässlich. Am Ende ein Live-Sync-Event, damit
    die offene Liste die nachgeladenen Mails sofort zeigt.

    Fire-and-forget: Fehler werden nur geloggt. Schlägt es fehl, holt der reguläre
    Hintergrund-Sync die Mails beim nächsten Lauf ohnehin nach.
    """
    def _run() -> None:
        try:
            with Session(engine) as s:
                acc = s.get(MailAccount, account_id)
                if acc is None:
                    return
                cache_mod.sync_folder(s, acc, password, folder, cap=cap)
            bus.publish(user_id, {"type": "mail", "account_id": account_id, "folder": folder})
        except Exception:  # noqa: BLE001 - Nachladen ist Komfort, nie kritisch
            logger.warning("Erst-Nachladen fehlgeschlagen (account_id=%s, folder=%s)", account_id, folder, exc_info=True)

    threading.Thread(target=_run, name=f"first-fill-{account_id}", daemon=True).start()


def _pin_flagged_first(msgs: list[dict], pin_flagged: bool) -> list[dict]:
    """Markierte Mails nach vorn — für die LIVE-Pfade, die der Cache-Sortierung
    (siehe cache.read_messages) sonst widersprechen würden. ``sorted`` ist stabil,
    die Datums-Reihenfolge innerhalb beider Gruppen bleibt also erhalten."""
    if not pin_flagged:
        return msgs
    return sorted(msgs, key=lambda m: not m.get("flagged"))


@router.get("/unified/messages", response_model=list[UnifiedHeader])
def unified_messages(
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> list[dict]:
    """Aggregierte INBOX aller Konten des Users (nur Cache), neueste zuerst.

    Bewusst cache-basiert: der Hintergrund-Sync hält die Konto-Postfächer aktuell.
    Ist eine INBOX noch nie gecacht (frisches Konto), wird sie einmalig live
    nachgeladen — best effort, ein fehlerhaftes Konto blockiert das Aggregat nicht."""
    accs = list(session.exec(select(MailAccount).where(MailAccount.user_id == user.id)).all())
    # Erst-Sync für noch nie gecachte INBOXen PARALLEL (eigene Session je Thread):
    # seriell würde ein einziges langsames Konto die Summe aller Roundtrips kosten.
    to_sync = [acc for acc in accs if not cache_mod.has_cache(session, acc.id, "INBOX")]
    if to_sync:
        def _first_sync(acc: MailAccount) -> None:
            try:
                with Session(engine) as s2:
                    cache_mod.sync_folder(s2, acc, _account_secret(acc), "INBOX", cap=max(limit, 50))
            except Exception:  # noqa: BLE001 - einzelnes Konto darf das Aggregat nicht kippen
                logger.warning("Unified: Erst-Sync fehlgeschlagen (account_id=%s)", acc.id, exc_info=True)
        with ThreadPoolExecutor(max_workers=min(4, len(to_sync))) as pool:
            list(pool.map(_first_sync, to_sync))
    labels = {acc.id: (acc.label or acc.email) for acc in accs}
    rows = cache_mod.read_unified(session, [acc.id for acc in accs], limit=limit, offset=offset)
    for r in rows:
        r["account_label"] = labels.get(r.get("account_id"), "")
    return rows


@router.get("/{account_id}/messages", response_model=list[MessageHeader])
def messages(
    account_id: int,
    folder: FolderParam = "INBOX",
    limit: int = Query(default=50, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    pin_flagged: bool = Query(default=False),
    label: str = Query(default="", max_length=64),
    unread: bool = Query(default=False),
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> list[dict]:
    acc = _account(account_id, user, session)
    kw = label.strip()
    if kw:
        _valid_keyword(kw)  # gegen Injektion/CRLF absichern
    # Cache-first: ist der Ordner schon gecacht, kommt die Liste SOFORT aus der DB.
    # Beim ersten Mal wird nur die erste Seite live nachgeladen (schnell), den Rest
    # holt der Hintergrund-Sync (/sync). Fällt der Cache aus → ganz normal live.
    # Label-Filter (kw): über den GANZEN Ordner-Cache (alle Seiten), damit der Filter
    # nicht nur die geladene Seite trifft. Ist der Ordner noch nicht gecacht, wird er
    # dafür einmalig live nachgeladen (cap = Anfrage-Limit, i. d. R. groß).
    try:
        pw = _account_secret(acc)
        if not cache_mod.has_cache(session, account_id, folder):
            # ERSTZUGRIFF: erste Kopfzeilen + MIME-Metadaten synchron, ohne Bodies.
            # Der Rest folgt im Hintergrund und wird per SSE angekündigt.
            cache_mod.sync_folder(session, acc, pw, folder, cap=_FIRST_SYNC_CAP, lock_timeout=_UI_LOCK_TIMEOUT)
            _fill_folder_async(account_id, pw, folder, max(limit, 50), user.id)
        msgs = cache_mod.read_messages(
            session, account_id, folder, limit=limit, offset=offset, pin_flagged=pin_flagged,
            keyword=kw, unread=unread,
        )
        timing.mark("source", "cache")
        # Self-heal: 1. Seite leer, obwohl der Ordner Mails hat (z. B. nach dem
        # Löschen der einzigen gecachten Seite) -> live nachsyncen und erneut lesen.
        # Nur OHNE Label-Filter — ein leeres Label-Ergebnis ist ein legitimer Zustand.
        # "unread" wie "kw" ausnehmen: ein leeres Ergebnis ist hier ein voellig
        # legitimer Zustand (nichts ungelesen). Ohne diese Ausnahme wuerde die
        # Selbstheilung live nachladen und am Ende die UNGEFILTERTE Liste liefern —
        # der Nutzer saehe beim Filter "ungelesen" also alle Mails.
        if not msgs and offset == 0 and not kw and not unread and not cache_mod.known_empty(session, account_id, folder):
            cache_mod.sync_folder(session, acc, pw, folder, cap=max(limit, 50), lock_timeout=_UI_LOCK_TIMEOUT)
            msgs = cache_mod.read_messages(session, account_id, folder, limit=limit, offset=offset, pin_flagged=pin_flagged)
            if not msgs and not cache_mod.known_empty(session, account_id, folder):
                msgs = _pin_flagged_first(imap_mod.list_messages(acc, pw, folder=folder, limit=limit, offset=offset), pin_flagged)
                timing.mark("source", "imap")
        return msgs
    except imap_mod.ImapBusyError:
        timing.mark("source", "cached_fallback")
        timing.mark("result", "busy")
        return cache_mod.read_messages(session, account_id, folder, limit=limit, offset=offset,
                                       pin_flagged=pin_flagged, keyword=kw, unread=unread)
    except Exception:  # noqa: BLE001 - Cache ist nur Beschleunigung
        # Live-Liste kann NICHT nach Label filtern → bei aktivem Label lieber leer als falsch.
        if kw:
            # NICHT still schlucken: sonst sieht ein echter Cache-Bug aus wie „kein Treffer".
            logger.warning("Label-Filter fehlgeschlagen (account_id=%s, folder=%s)", account_id, folder, exc_info=True)
            return []
        live = imap_mod.list_messages(acc, _account_secret(acc), folder=folder, limit=limit, offset=offset)
        if unread:
            # Auch der Notfall-Weg muss den Filter einhalten, sonst kippt er bei
            # einem Cache-Fehler unbemerkt in "alle Mails anzeigen".
            live = [m for m in live if not m.get("seen")]
        timing.mark("source", "imap")
        return _pin_flagged_first(live, pin_flagged)


@router.get("/{account_id}/counterparts")
def counterparts(
    account_id: int,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict[str, str]:
    """Je Thread (normalisierter Betreff) der Gesprächspartner (nicht-eigener Absender)
    über den GESAMTEN Konto-Cache — damit die Listen-Konversation den Partner auch
    kennt, wenn dessen Mails nicht auf der geladenen Seite stehen (kein „Ich"-Rückfall).
    Eigene Adressen = ALLE Konten des Users (wie die Frontend-„Ich"-Erkennung)."""
    _account(account_id, user, session)  # Zugriffsprüfung
    own = list(session.exec(select(MailAccount.email).where(MailAccount.user_id == user.id)).all())
    try:
        return cache_mod.thread_counterparts(session, account_id, own)
    except Exception:  # noqa: BLE001 - Komfortfunktion, nie hart scheitern
        return {}


@router.get("/{account_id}/search")
def search(
    account_id: int,
    q: str = Query(default="", max_length=200),
    folder: FolderParam = "INBOX",
    all_folders: bool = Query(default=False),
    limit: int = Query(default=200, ge=1, le=500),
    from_: str = Query(default="", max_length=200, alias="from"),
    to: str = Query(default="", max_length=200),
    subject: str = Query(default="", max_length=200),
    since: str = Query(default="", max_length=10),
    before: str = Query(default="", max_length=10),
    seen: bool | None = None,
    flagged: bool | None = None,
    keyword: str = Query(default="", max_length=100),
    offset: int = Query(default=0, ge=0, le=1000000),
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    """Volltextsuche über IMAP — Kopfzeilen UND Mailtext, optional alle Ordner.

    Bewusst LIVE statt über den Cache: der Cache kennt nur die neuesten ~1000
    Kopfzeilen je Ordner und 160 Zeichen Vorschau. Wer eine zwei Jahre alte Mail
    sucht, findet sie nur so. Der Preis ist Wartezeit — deshalb hat die Suche im
    Backend eine Zeitgrenze und meldet dem Client, wenn sie abbrechen musste.
    """
    acc = _account(account_id, user, session)
    # Rate-Limit: 30 Suchen pro Minute je Nutzer UND Konto. Die Strg+K-Suche
    # fragt jedes Konto einzeln ab; ein globales Limit wuerde die Suche ueber
    # alle Konten ausbremsen (Befund 1.100.0).
    check_rate_limit(f"mail-search:{user.id}:{account_id}", limit=30, window_s=60)
    _reject_ctrl(q, folder, from_, to, subject, keyword)
    if keyword:
        _valid_keyword(keyword)
    if all_folders and offset:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Seitenweise Suche benötigt einen einzelnen Ordner")
    for date_value in (since, before):
        if date_value:
            try:
                _dt.date.fromisoformat(date_value)
            except ValueError:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Ungültiges Suchdatum")
    query = q.strip()
    # Mindestens EIN Kriterium (Freitext ODER strukturiert) muss gesetzt sein.
    if not (
        query or from_.strip() or to.strip() or subject.strip() or since.strip() or before.strip()
        or keyword or seen is not None or flagged is not None
    ):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Suchbegriff fehlt")
    if query and len(query) < 2:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Suchbegriff zu kurz")
    pw = _account_secret(acc)
    if all_folders:
        try:
            folders = imap_mod.list_folders(acc, pw)
        except Exception:  # noqa: BLE001 - dann wenigstens im gewählten Ordner suchen
            logger.warning("Ordnerliste für Suche nicht abrufbar (account_id=%s)", account_id, exc_info=True)
            folders = [folder]
    else:
        folders = [folder]
    try:
        return imap_mod.search_messages(
            acc, pw, query, folders, total_limit=limit,
            from_addr=from_.strip(), to_addr=to.strip(), subject=subject.strip(),
            since=since.strip(), before=before.strip(),
            seen=seen, flagged=flagged, keyword=keyword, offset=offset, per_folder=50 if all_folders else limit,
        )
    except imap_mod.ImapBusyError:
        raise
    except Exception:  # noqa: BLE001
        logger.warning("Suche fehlgeschlagen (account_id=%s)", account_id, exc_info=True)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Suche fehlgeschlagen")


@router.get("/{account_id}/folder-uids", response_model=list[str])
def folder_uids(
    account_id: int,
    folder: FolderParam = "INBOX",
    uidvalidity: int | None = None,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> list[str]:
    """Alle UIDs eines Ordners (neueste zuerst) — für "Alle im Ordner auswählen"
    über Seitengrenzen hinweg.

    LIVE-first: hier zählt VOLLSTÄNDIGKEIT (wirklich ALLE Mails auswählen, z. B.
    um 614 Mails zu löschen). Der Cache ist oft nur teilweise gefüllt und würde
    zu wenige UIDs liefern. ``box.uids()`` ist billig (nur UIDs, keine Inhalte) und
    durch das IMAP-Timeout gebunden. Fällt der Live-Abruf aus -> Cache als Fallback."""
    acc = _account(account_id, user, session)
    try:
        return imap_mod.list_uids(acc, _account_secret(acc), folder,
                                  **_generation_args(session, account_id, folder, uidvalidity))
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001 - Live fehlgeschlagen -> wenigstens den Cache
        return cache_mod.folder_uids(session, account_id, folder)


@router.post("/{account_id}/sync")
def sync_messages(
    account_id: int,
    folder: FolderParam = "INBOX",
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    """Delta-Sync: holt neue Mails in den Cache, entfernt gelöschte, gleicht Flags
    ab. Das Frontend ruft das im Hintergrund auf, nachdem es den Cache gezeigt hat."""
    acc = _account(account_id, user, session)
    # Rate-Limit: 60 Syncs pro Minute je Nutzer und Konto (jeder Ordnerklick
    # löst einen Abgleich aus) (Befund 1.100.0).
    check_rate_limit(f"mail-sync:{user.id}:{acc.id}", limit=60, window_s=60)
    try:
        return cache_mod.sync_folder(
            session, acc, _account_secret(acc), folder, lock_timeout=_UI_LOCK_TIMEOUT, op="sync-ui"
        )
    except imap_mod.ImapBusyError:
        # Die Verbindung des Kontos ist gerade belegt - typisch, waehrend der
        # Hintergrund-Dienst dasselbe Konto synchronisiert. Frueher hing die
        # Anfrage dafuer _LOCK_TIMEOUT (20 s) und endete mit 502: die Oberflaeche
        # zeigte einen Fehler, obwohl gar nichts kaputt war. Jetzt kommt nach
        # wenigen Sekunden ein normales Ergebnis mit busy=True zurueck. Das
        # laufende Sync liefert sein Ergebnis ohnehin per Live-Ereignis nach.
        logger.info("Sync uebersprungen, Konto beschaeftigt (account_id=%s, folder=%s)", account_id, folder)
        timing.mark("result", "busy")
        return {"ok": True, "busy": True, "new": 0}
    except Exception:  # noqa: BLE001
        logger.warning("Sync fehlgeschlagen (account_id=%s)", account_id, exc_info=True)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Sync fehlgeschlagen")


@router.post("/{account_id}/migrate")
def migrate_account(
    account_id: int,
    data: MigrateRequest,
    background: bool = False,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    """Migriert Mails aus diesem Quellkonto (z. B. Synology) in die uebrigen
    Konten des Users — pro Mail anhand des Empfängers ins passende Postfach.
    dry_run=True (Default) zeigt nur die Vorschau, schreibt nichts.

    ``background=true`` führt die (u. U. minutenlange) Migration in einem
    Hintergrund-Job aus und liefert sofort ``{job_id}`` (fire-and-forget; der
    Job läuft serverseitig weiter). Ohne den Parameter bleibt es synchron (Alt-
    Verhalten, damit bestehende Clients unverändert weiterlaufen)."""
    source = _account(account_id, user, session)
    dest = _account(data.dest_account_id, user, session)  # prüft Eigentümer
    _reject_ctrl(data.target_prefix)  # CRLF-Schutz für den Ziel-Ordnerpräfix
    # Rate-Limit: 10 Migrationen pro 5 Minuten pro Nutzer (sehr teuer;
    # Vorschau und Lauf zählen beide) (Befund 1.100.0).
    check_rate_limit(f"mail-migrate:{user.id}", limit=10, window_s=300)
    if dest.id == source.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Quelle und Ziel sind identisch")
    src_pw = _account_secret(source)
    dst_pw = _account_secret(dest)

    def _run() -> dict:
        return migrate_mod.migrate_folders(
            source, src_pw, dest, dst_pw,
            target_prefix=data.target_prefix, dry_run=data.dry_run, limit_per_folder=data.limit,
        )

    if background:
        job_id = jobs.create_job(user.id, "migrate")
        jobs.start(job_id, _run)
        return {"job_id": job_id}
    try:
        return _run()
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001
        logger.warning("Migration fehlgeschlagen (account_id=%s)", account_id, exc_info=True)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Migration fehlgeschlagen")


@router.post("/{account_id}/transfer")
def transfer(
    account_id: int,
    data: TransferRequest,
    background: bool = False,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    """Kopiert/verschiebt einzelne Mails oder einen ganzen Ordner aus diesem Konto
    in den Ordner eines ANDEREN Kontos des Users.

    ``background=true`` führt einen ganzen Ordner-Transfer als Hintergrund-Job aus
    und liefert sofort ``{job_id}`` (fire-and-forget); ohne den Parameter bleibt es
    synchron (Alt-Verhalten)."""
    source = _account(account_id, user, session)
    dest = _account(data.dest_account_id, user, session)
    _reject_ctrl(data.source_folder, data.dest_folder)  # CRLF-Schutz für Quell-/Zielordner
    # Rate-Limit: 10 Transfers pro Minute pro Nutzer (Befund 1.100.0).
    check_rate_limit(f"mail-transfer:{user.id}", limit=10, window_s=60)
    src_pw = _account_secret(source)
    dst_pw = _account_secret(dest)
    generation = _generation_args(session, source.id, data.source_folder, data.uidvalidity, write=True) if data.uids else {}

    def _run() -> dict:
        return migrate_mod.transfer_messages(
            source, src_pw, data.source_folder, data.uids,
            dest, dst_pw, data.dest_folder,
            move=data.move, limit=data.limit,
            **generation,
        )

    if background:
        job_id = jobs.create_job(user.id, "transfer")
        jobs.start(job_id, _run)
        return {"job_id": job_id}
    try:
        return _run()
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001
        logger.warning("Übertragen fehlgeschlagen (account_id=%s)", account_id, exc_info=True)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Übertragen fehlgeschlagen")


def _mit_schutz(detail: dict, user: User, account_id: int) -> dict:
    """Spam-/Virenschutz-Angaben zur Mail ergaenzen (nur eingeschaltete Schalter).

    Arbeitet auf einer Kopie: das gecachte Detail bleibt unveraendert, die Angaben
    haengen von den AKTUELLEN Schaltern ab, nicht von denen beim Cachen."""
    try:
        flags = security_mod.user_flags(user.id)
    except Exception:  # noqa: BLE001 - Schutz-Angaben sind Zugabe
        return detail
    out = dict(detail)
    if flags.get("sec_unsubscribe"):
        out["unsubscribe"] = security_mod.unsubscribe_info(detail)
    if flags.get("sec_virus_scan"):
        try:
            out["virus"] = scan_mod.findings_for(account_id, detail)
        except Exception:  # noqa: BLE001
            logger.info("Virenbefund nicht gelesen (account_id=%s)", account_id, exc_info=True)
    return out


@router.get("/{account_id}/messages/{uid}", response_model=MessageDetail)
def message(
    account_id: int,
    uid: str,
    folder: FolderParam = "INBOX",
    uidvalidity: int | None = None,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    return _mit_schutz(_message_detail(account_id, uid, folder, uidvalidity, user, session), user, account_id)


def _message_detail(account_id: int, uid: str, folder: str, uidvalidity: int | None, user: User, session: Session) -> dict:
    acc = _account(account_id, user, session)
    generation = _generation_args(session, account_id, folder, uidvalidity)
    # Cache-first: schon einmal geöffnet → Body kommt SOFORT aus der DB (kein IMAP).
    try:
        cached = cache_mod.read_detail(session, account_id, folder, uid)
        # Alten Cache OHNE Echtheits-Analyse oder mit rohem Abmelde-Header
        # verwerfen -> live neu holen (und neu cachen).
        if cached is not None and cached.get("auth") and not cache_mod.detail_veraltet(cached):
            if generation and cached.get("uidvalidity") != generation["uidvalidity"]:
                raise HTTPException(409, "Ordner wurde neu aufgebaut. Bitte Nachrichtenliste neu laden.")
            timing.mark("source", "cache")
            return cached
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001 - Cache ist nur Beschleunigung
        pass
    msg = imap_mod.get_message(acc, _account_secret(acc), uid, folder=folder, **generation)
    if msg is None:
        # Die Mail ist serverseitig weg (verschoben/gelöscht). Statt hart 404 —
        # was im Thread als hässliches „Nachricht nicht gefunden" erscheint —
        # zeigen wir, was der Zwischenspeicher noch hat: zuerst den gecachten
        # Volltext, sonst wenigstens die Kopf-Vorschau. So bleibt der Verlauf
        # (z. B. alte Antworten einer Konversation) lesbar.
        try:
            cached_full = cache_mod.read_detail(session, account_id, folder, uid)
        except Exception:  # noqa: BLE001
            cached_full = None
        if cached_full is not None and (not generation or cached_full.get("uidvalidity") == generation["uidvalidity"]):
            timing.mark("source", "cached_fallback")
            return cached_full
        try:
            header = cache_mod.read_header(session, account_id, folder, uid)
        except Exception:  # noqa: BLE001
            header = None
        if header is not None and (not generation or header.get("uidvalidity") == generation["uidvalidity"]):
            timing.mark("source", "header_fallback")
            note = "Diese Nachricht ist auf dem Server nicht mehr verfügbar. Vorschau aus dem Zwischenspeicher:"
            snip = (header.get("snippet") or "").strip()
            return {
                **header,
                "to": [],
                "text": (note + "\n\n" + snip) if snip else note,
                "html": "",
                "attachments": [],
                "auth": None,
                "mdn_request": "",
            }
        # Wirklich nichts im Cache — stale Kopf entfernen, damit die Liste heilt.
        try:
            cache_mod.remove_uids(session, account_id, folder, [uid], **generation)
        except Exception:  # noqa: BLE001
            pass
        timing.mark("source", "miss")
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Nachricht nicht gefunden")
    try:
        cache_mod.write_detail(session, account_id, folder, uid, msg)
    except Exception:  # noqa: BLE001
        pass
    timing.mark("source", "imap")
    return msg


@router.post("/{account_id}/messages/{uid}/unsubscribe")
def unsubscribe(
    account_id: int,
    uid: str,
    folder: FolderParam = "INBOX",
    uidvalidity: int | None = None,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    """Newsletter per Ein-Klick-Abmeldung (RFC 8058) abbestellen.

    Nur mit eingeschaltetem Schalter "Abmelden-Knopf" (Einstellungen -> Sicherheit).
    Die Adresse stammt aus der fremden Mail: nur https, nur oeffentliche Ziele,
    IP-Pinning, keine Weiterleitungen (dav.client.post_pinned_form)."""
    if not security_mod.flag(user.id, "sec_unsubscribe"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Abmelden ist in den Einstellungen ausgeschaltet")
    detail = _message_detail(account_id, uid, folder, uidvalidity, user, session)
    if security_mod.unsubscribe_url(detail) is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Diese Mail bietet keine Ein-Klick-Abmeldung an")
    try:
        code = security_mod.do_unsubscribe(detail)
    except DavUrlError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Abmelde-Adresse nicht erlaubt: {exc}") from exc
    except httpx.HTTPError as exc:
        logger.info("Abmelden fehlgeschlagen (account_id=%s): %s", account_id, type(exc).__name__)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Abmelde-Server nicht erreichbar") from exc
    return {"ok": 200 <= code < 300, "status": code}


@router.get("/{account_id}/thread")
def thread(
    account_id: int,
    folder: FolderParam = "INBOX",
    uid: str = "",
    uidvalidity: int | None = None,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> list[dict]:
    """Alle Nachrichten einer Konversation über mehrere Ordner (inkl. „Gesendet").

    Wird beim Öffnen eines Threads aufgerufen, um die EIGENEN Antworten mit
    einzuweben. Fehler/keine Treffer → leere Liste (das Frontend zeigt dann nur
    die ohnehin geladenen Ordner-Mails).

    BEWUSST OHNE response_model: das ``folder`` je Treffer MUSS erhalten bleiben
    (MessageHeader kennt es nicht und würde es rausfiltern). Ohne den Ordner
    kollidieren im Frontend die Zeilen-Keys ordnerübergreifend (gleiche UID in
    INBOX und Gesendet) und gesendete Mails ließen sich nicht öffnen."""
    acc = _account(account_id, user, session)
    if not uid:
        return []
    try:
        return imap_mod.collect_thread(acc, _account_secret(acc), folder, uid,
                                       **_generation_args(session, account_id, folder, uidvalidity))
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001 - Thread-Zusammenführung ist Komfort, kein Muss
        return []


@router.get("/{account_id}/messages/{uid}/raw")
def message_raw(
    account_id: int,
    uid: str,
    folder: FolderParam = "INBOX",
    uidvalidity: int | None = None,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> Response:
    """Rohe RFC822-Quelle (Header + Body) — „Original anzeigen"."""
    acc = _account(account_id, user, session)
    raw = imap_mod.get_raw(acc, _account_secret(acc), uid, folder=folder,
                           **_generation_args(session, account_id, folder, uidvalidity))
    if raw is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Nachricht nicht gefunden")
    if _virus_scan_required(user):
        _scan_message_or_raise(raw, account_id)
    return Response(content=raw, media_type="text/plain; charset=utf-8")


@router.get("/{account_id}/messages/{uid}/attachments/{index}")
def attachment(
    account_id: int,
    uid: str,
    index: int,
    folder: FolderParam = "INBOX",
    uidvalidity: int | None = None,
    # Entfernt seit 1.103.0: gab alten Clients die Moeglichkeit, bei 503
    # "ungeprueft" nachzuladen. Nur ein tatsaechlich verlangter ungepruefter
    # Download (true) wird bei aktivem Schutz mit 400 abgelehnt; false und
    # fehlend laufen normal durch den Virenscan. Ungueltige oder leere Werte
    # werden wie bisher von der Validierung mit 422 abgelehnt.
    ungeprueft: bool | None = None,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> Response:
    acc = _account(account_id, user, session)
    if ungeprueft and _virus_scan_required(user):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Der Parameter 'ungeprueft' wurde entfernt – Downloads erfolgen nur noch nach Virenprüfung.",
        )
    result = imap_mod.get_attachment(acc, _account_secret(acc), uid, index, folder=folder,
                                     **_generation_args(session, account_id, folder, uidvalidity))
    if result is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Anhang nicht gefunden")
    filename, content_type, data = result
    headers = {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"}
    # Virenscan vor dem Download (Einstellungen -> Sicherheit, seit 1.97.3).
    # Jeder nicht saubere Befund sperrt; der konkrete Grund steht in detail
    # plus den maschinenlesbaren Feldern scan_reason/scan_status.
    if _virus_scan_required(user):
        try:
            befund, sig = scan_mod.scan_bytes(data)
        except HTTPException:
            raise
        except Exception:  # noqa: BLE001 - Scannerfehler nie als clean freigeben
            befund, sig = "error", "ClamAV-Fehler"
        try:
            kopf = cache_mod.read_header(session, account_id, folder, uid) or {}
            scan_mod.record_one(account_id, scan_mod.mail_key(kopf, folder, uid), index, filename, befund, sig)
        except Exception:  # noqa: BLE001 - Befund merken ist Zugabe
            pass
        _raise_for_scan(befund, sig, account_id)
        headers["X-SelfMailer-Scan"] = "clean"
    return Response(content=data, media_type=_safer_attachment_type(content_type), headers=headers)


def _streaming_mbox(
    acc: MailAccount,
    pw: str,
    account_id: int,
    folder: str,
    limit: int,
    response_headers: dict[str, str] | None = None,
):
    """Prueft den kompletten Export vor der Antwort und streamt danach.

    Der erste Durchlauf verwirft seine mbox-Chunks und speichert nur Hashes
    der sauberen Rohdaten und fertigen Blöcke sowie deren Reihenfolge und
    Gesamtlänge. Scan- und Lesefehler werden dadurch vor Response-Start als
    403/503 sichtbar. Der zweite Durchlauf prüft die Hashes erneut und gibt nur
    bereits geprüfte Bytes aus; der ganze Export wird nicht zwischengespeichert.
    Die Content-Length
    macht einen später abgebrochenen zweiten Durchlauf als unvollständig
    erkennbar, statt ihn als normales Exportende erscheinen zu lassen.
    """
    geprueft: list[bytes] = []
    gepruefte_bloecke: list[bytes] = []
    export_laenge = 0

    def export_nicht_pruefbar(exc: Exception) -> scan_mod.ScanBlocked:
        """Kontrollierter 503 fuer Exportfehler: unlesbare Nachricht oder sonstiger."""
        if isinstance(exc, imap_mod.MboxUnlesbar):
            return scan_mod.ScanBlocked(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Export nicht vollständig prüfbar (unlesbare Nachricht) – Download gesperrt",
                scan_mod.SCAN_REASON_NOT_READABLE, "error")
        return scan_mod.ScanBlocked(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            _SCAN_GRUNDE[scan_mod.SCAN_REASON_EXPORT_ERROR],
            scan_mod.SCAN_REASON_EXPORT_ERROR, "error")

    def scan_und_merken(raw: bytes, meta: dict) -> None:
        # meta benennt die Mail im Fehlerfall (Betreff, UID, Ordner, Absender).
        _scan_message_or_raise(raw, account_id, meta=meta)
        geprueft.append(hashlib.sha256(raw).digest())

    try:
        for chunk in imap_mod.iter_mbox(
            acc, pw, folder=folder, limit=limit, scan=scan_und_merken,
        ):
            export_laenge += len(chunk)
            gepruefte_bloecke.append(hashlib.sha256(chunk).digest())
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - Exportfehler vorher als 503
        logger.info("mbox-Export nicht prüfbar (account_id=%s)", account_id, exc_info=True)
        raise export_nicht_pruefbar(exc) from exc

    if response_headers is not None:
        # Nur Metadaten, keine Exportdaten: Ein späterer Fehler im zweiten
        # Durchlauf erzeugt dadurch einen nachweislich unvollständigen Body.
        response_headers["Content-Length"] = str(export_laenge)

    naechster = 0

    def export_geaendert(meta: dict | None = None) -> scan_mod.ScanBlocked:
        # Geänderte, neue, fehlende oder neu sortierte Daten sind nicht durch
        # den ersten Scan abgedeckt und duerfen nicht ungeprueft ausgegeben
        # werden. Bei bekannter Mail steht die Identifikation im Text.
        detail = _SCAN_GRUNDE[scan_mod.SCAN_REASON_EXPORT_CHANGED]
        if meta is not None:
            teile = [
                f"Betreff: {meta.get('subject') or '(ohne Betreff)'}",
                f"UID: {meta.get('uid') or '?'}",
                f"Ordner: {meta.get('folder') or '?'}",
            ]
            if meta.get("from"):
                teile.append(f"Absender: {meta['from']}")
            detail = f"{detail} — {', '.join(teile)}"
        return scan_mod.ScanBlocked(
            status.HTTP_503_SERVICE_UNAVAILABLE, detail,
            scan_mod.SCAN_REASON_EXPORT_CHANGED, "error",
        )

    def pruefe_erkannt(raw: bytes, meta: dict) -> None:
        nonlocal naechster
        if (naechster >= len(geprueft)
                or hashlib.sha256(raw).digest() != geprueft[naechster]):
            raise export_geaendert(meta)
        naechster += 1

    roh_chunks = iter(imap_mod.iter_mbox(
        acc, pw, folder=folder, limit=limit, scan=pruefe_erkannt,
    ))
    naechster_block = 0

    def gepruefte_chunks():
        nonlocal naechster_block
        for chunk in roh_chunks:
            if (naechster_block >= len(gepruefte_bloecke)
                    or hashlib.sha256(chunk).digest() != gepruefte_bloecke[naechster_block]):
                # Auch die fertige mbox-Zeile und Blockzusammensetzung muss
                # mit dem geprüften ersten Durchlauf übereinstimmen.
                raise export_geaendert()
            naechster_block += 1
            yield chunk

    chunks = iter(gepruefte_chunks())
    try:
        first = next(chunks)
    except StopIteration:
        if naechster != len(geprueft) or naechster_block != len(gepruefte_bloecke):
            raise export_geaendert()
        return iter(())
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - Exportfehler kontrolliert als 503
        logger.info("mbox-Export nicht prüfbar (account_id=%s)", account_id, exc_info=True)
        raise export_nicht_pruefbar(exc) from exc

    def generate():
        yield first
        try:
            yield from chunks
        except HTTPException:
            # Nicht schlucken: Der ungeprüfte Rest darf nicht als normales
            # Exportende behandelt werden. Scanfehler wurden bereits vorher
            # im kompletten Prüfdurchlauf erkannt.
            logger.info("mbox-Export nach gesendeten Bytes abgebrochen (account_id=%s)", account_id)
            raise
        except Exception as exc:  # noqa: BLE001 - auch nach Antwortstart kontrolliert abbrechen
            logger.info("mbox-Export nach gesendeten Bytes abgebrochen (account_id=%s)",
                        account_id, exc_info=True)
            raise export_nicht_pruefbar(exc) from exc
        if naechster != len(geprueft) or naechster_block != len(gepruefte_bloecke):
            # Auch ein still ausgelassener Datensatz am Ende ist kein
            # erfolgreiches Exportende. Content-Length macht diesen Fall an
            # einer echten HTTP-Verbindung zusätzlich als Abbruch sichtbar.
            raise export_geaendert()

    return generate()


@router.get("/{account_id}/export.mbox")
def export_mbox(
    account_id: int,
    folder: FolderParam = "INBOX",
    limit: int = Query(default=5000, ge=1, le=50000),
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> StreamingResponse:
    """Exportiert einen Ordner als mbox-Datei (Datenhoheit) — gestreamt, gedeckelt."""
    acc = _account(account_id, user, session)
    _reject_ctrl(folder)
    pw = _account_secret(acc)
    fname = quote(f"{folder.replace('/', '_')}.mbox")
    headers = {"Content-Disposition": f"attachment; filename*=UTF-8''{fname}"}
    if _virus_scan_required(user):
        body = _streaming_mbox(acc, pw, account_id, folder, limit, response_headers=headers)
    else:
        body = imap_mod.iter_mbox(acc, pw, folder=folder, limit=limit)
    return StreamingResponse(
        body,
        media_type="application/mbox",
        headers=headers,
    )


@router.post("/{account_id}/messages/{uid}/flags")
def set_flags(
    account_id: int,
    uid: str,
    folder: FolderParam = "INBOX",
    seen: bool | None = None,
    flagged: bool | None = None,
    uidvalidity: int | None = None,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    acc = _account(account_id, user, session)
    generation = _generation_args(session, account_id, folder, uidvalidity, write=True)
    try:
        imap_mod.set_flags(acc, _account_secret(acc), uid, folder=folder, seen=seen, flagged=flagged, **generation)
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001
        logger.warning("Flags setzen fehlgeschlagen (account_id=%s)", account_id, exc_info=True)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Aktion fehlgeschlagen")
    try:
        cache_mod.update_flags(session, account_id, folder, uid, seen=seen, flagged=flagged, **generation)
    except Exception:  # noqa: BLE001 - Cache-Pflege darf nie die Aktion kippen
        pass
    bus.publish(user.id, {"type": "mail", "account_id": account_id, "folder": folder})
    return {"ok": True}


@router.post("/{account_id}/messages/{uid}/label")
def set_label(
    account_id: int,
    uid: str,
    keyword: str,
    on: bool = True,
    folder: FolderParam = "INBOX",
    uidvalidity: int | None = None,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    """Ein Label (IMAP-Keyword) an einer Nachricht setzen/entfernen."""
    acc = _account(account_id, user, session)
    _valid_keyword(keyword)
    _reject_ctrl(folder)
    ok = imap_mod.set_keyword(acc, _account_secret(acc), uid, folder, keyword, on,
                             **_generation_args(session, account_id, folder, uidvalidity, write=True))
    if not ok:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Label konnte nicht gesetzt werden (Server erlaubt evtl. keine Keywords)")
    try:
        cache_mod.update_keyword(session, account_id, folder, uid, keyword, on,
                                 **_generation_args(session, account_id, folder, uidvalidity, write=True))
    except Exception:  # noqa: BLE001 - Cache-Pflege darf die Aktion nie kippen
        pass
    bus.publish(user.id, {"type": "mail", "account_id": account_id, "folder": folder})
    return {"ok": True}


@router.post("/{account_id}/messages/batch-label")
def set_label_batch(
    account_id: int,
    data: BatchLabelRequest,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    """Label (IMAP-Keyword) für mehrere Mails in EINER IMAP-Session setzen/entfernen."""
    acc = _account(account_id, user, session)
    _valid_keyword(data.keyword)
    _reject_ctrl(data.folder)
    generation = _generation_args(session, account_id, data.folder, data.uidvalidity, write=True) if data.uids else {}
    asked = [u for u in data.uids if u]
    try:
        done = imap_mod.set_keyword_many(
            acc, _account_secret(acc), data.uids, data.folder, data.keyword, data.on,
            **generation,
        )
    except imap_mod.BatchLabelTeilerfolg as exc:
        # Teil-Erfolg: die bestaetigten UIDs in den Cache schreiben (der Server
        # hat sie wirklich), dann melden, dass nicht alle geklappt haben.
        if exc.done:
            try:
                cache_mod.update_keyword_bulk(session, account_id, data.folder, exc.done, data.keyword, data.on, **generation)
            except Exception:  # noqa: BLE001 - Cache-Pflege darf die Aktion nie kippen
                pass
        logger.warning(
            "Batch-Label nur teilweise bestaetigt (account_id=%s, bestaetigt=%s/%s)",
            account_id, len(exc.done), len(asked),
        )
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            f"Label nur bei {len(exc.done)} von {len(asked)} Mails geändert (Server erlaubt evtl. keine Keywords)",
        )
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001
        logger.warning("Batch-Label fehlgeschlagen (account_id=%s)", account_id, exc_info=True)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Label konnte nicht gesetzt werden")
    # Kompletter Misserfolg (z. B. Verbindung weg): nichts cachens, melden.
    if len(done) < len(asked):
        logger.warning(
            "Batch-Label unvollstaendig (account_id=%s, bestaetigt=%s/%s)",
            account_id, len(done), len(asked),
        )
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            f"Label nur bei {len(done)} von {len(asked)} Mails geändert (Server erlaubt evtl. keine Keywords)",
        )
    if done:
        try:
            cache_mod.update_keyword_bulk(session, account_id, data.folder, done, data.keyword, data.on, **generation)
        except Exception:  # noqa: BLE001 - Cache-Pflege darf die Aktion nie kippen
            pass
    bus.publish(user.id, {"type": "mail", "account_id": account_id, "folder": data.folder})
    return {"ok": True, "count": len(done)}


@router.post("/{account_id}/messages/{uid}/move")
def move_message(
    account_id: int,
    uid: str,
    dest: str,
    folder: FolderParam = "INBOX",
    uidvalidity: int | None = None,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    acc = _account(account_id, user, session)
    generation = _generation_args(session, account_id, folder, uidvalidity, write=True)
    try:
        imap_mod.move_message(acc, _account_secret(acc), uid, dest, folder=folder, **generation)
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001
        logger.warning("Nachricht verschieben fehlgeschlagen (account_id=%s)", account_id, exc_info=True)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Verschieben fehlgeschlagen")
    _spam_lernen(acc, user, session, folder, [uid], dest)
    try:
        cache_mod.hide_uids(session, account_id, folder, [uid], **generation)
    except Exception:  # noqa: BLE001
        pass
    bus.publish(user.id, {"type": "mail", "account_id": account_id, "folder": folder})
    return {"ok": True}


def _spam_lernen(acc: MailAccount, user: User, session: Session, folder: str, uids: list[str], dest: str) -> None:
    """Verschieben in den / aus dem Spam-Ordner als Lernsignal fuer rspamd (1.97.3).

    Nur mit eingeschaltetem Spamfilter und eingerichtetem Lern-Zugang; laeuft im
    Hintergrund, die Verschiebe-Aktion wartet nicht darauf. Ob Ziel/Quelle der
    Spam-Ordner ist, entscheidet scan.learn_after_move selbst."""
    if not uids or not scan_mod.rspamd_learn_configured() or not security_mod.flag(user.id, "sec_spam_filter"):
        return
    try:
        mids = [m for m in session.exec(select(CachedMessage.message_id).where(
            CachedMessage.account_id == acc.id, CachedMessage.folder == folder, CachedMessage.uid.in_(uids[:50]),
        )).all() if m]
    except Exception:  # noqa: BLE001
        return
    if not mids:
        return
    pw = _account_secret(acc)
    # Das Request-Objekt ist nach dem Commit/Request-Ende abgelaufen und darf im
    # Thread nicht mehr benutzt werden (DetachedInstanceError, Befund 27.11.2026).
    acc_id = acc.id

    def _lauf() -> None:
        try:
            with Session(engine) as s:
                konto = s.get(MailAccount, acc_id)
                if konto is None:
                    return
                s.expunge(konto)
            scan_mod.learn_after_move(konto, pw, mids, folder, dest)
        except Exception:  # noqa: BLE001 - Lernen ist Zugabe
            logger.info("Spam-Lernen fehlgeschlagen (account_id=%s)", acc_id, exc_info=True)

    threading.Thread(target=_lauf, name="spam-lernen", daemon=True).start()


@router.post("/{account_id}/messages/prefetch")
def prefetch_bodies(
    account_id: int,
    data: BatchRequest,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    """Wärmt den Body-Cache für eine Liste von UIDs in EINER IMAP-Session vor.

    Holt nur die noch nicht gecachten Bodies (ein Login + ein Sammel-Fetch) und
    legt sie ab. Danach kommt jedes Öffnen dieser Mails sofort aus der DB.
    Best-effort: Fehler werden geschluckt (Cache ist reine Beschleunigung).
    """
    acc = _account(account_id, user, session)
    key = (account_id, data.folder)
    with _PREFETCH_GUARD:
        if key in _PREFETCH_ACTIVE or len(_PREFETCH_ACTIVE) >= 2:
            return {"ok": True, "cached": 0, "busy": True}
        _PREFETCH_ACTIVE.add(key)
    try:
        missing = cache_mod.uncached_detail_uids(session, account_id, data.folder, data.uids[:3])
        if not missing:
            return {"ok": True, "cached": 0}
        details = imap_mod.get_messages(acc, _account_secret(acc), missing, folder=data.folder,
                                       **_generation_args(session, account_id, data.folder, data.uidvalidity))
        for d in details:
            cache_mod.write_detail(session, account_id, data.folder, d.get("uid", ""), d)
        return {"ok": True, "cached": len(details)}
    except Exception:  # noqa: BLE001 - Vorwärmen darf nie eine Anfrage kippen
        return {"ok": False, "cached": 0}
    finally:
        with _PREFETCH_GUARD:
            _PREFETCH_ACTIVE.discard(key)


@router.post("/{account_id}/messages/batch-delete")
def delete_messages_batch(
    account_id: int,
    data: BatchRequest,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    """Löscht mehrere Mails in EINER IMAP-Session (statt N Einzel-Requests/Logins)."""
    acc = _account(account_id, user, session)
    generation = _generation_args(session, account_id, data.folder, data.uidvalidity, write=True) if data.uids else {}
    try:
        result = imap_mod.delete_messages(acc, _account_secret(acc), data.uids, folder=data.folder, **generation)
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001
        logger.warning("Batch-Löschen fehlgeschlagen (account_id=%s)", account_id, exc_info=True)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Löschen fehlgeschlagen")
    try:
        cache_mod.hide_uids(session, account_id, data.folder, data.uids, **generation)
    except Exception:  # noqa: BLE001
        pass
    bus.publish(user.id, {"type": "mail", "account_id": account_id, "folder": data.folder})
    return {"ok": True, "result": result}


@router.post("/{account_id}/messages/batch-flags")
def set_flags_batch(
    account_id: int,
    data: BatchRequest,
    seen: bool | None = None,
    flagged: bool | None = None,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    """Setzt Seen/Flagged für VIELE Mails in EINER IMAP-Session (z. B. "alles als
    gelesen" bei tausenden Mails) — statt N Einzel-Requests/Logins."""
    acc = _account(account_id, user, session)
    generation = _generation_args(session, account_id, data.folder, data.uidvalidity, write=True) if data.uids else {}
    try:
        n = imap_mod.set_flags_many(
            acc, _account_secret(acc), data.uids, folder=data.folder, seen=seen, flagged=flagged,
            **generation,
        )
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001
        logger.warning("Batch-Markieren fehlgeschlagen (account_id=%s)", account_id, exc_info=True)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Markieren fehlgeschlagen")
    try:
        cache_mod.set_flags_bulk(session, account_id, data.folder, data.uids, seen=seen, flagged=flagged, **generation)
    except Exception:  # noqa: BLE001 - Cache-Pflege darf die Aktion nie kippen
        pass
    bus.publish(user.id, {"type": "mail", "account_id": account_id, "folder": data.folder})
    return {"ok": True, "count": n}


@router.post("/{account_id}/messages/batch-move")
def move_messages_batch(
    account_id: int,
    data: BatchRequest,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    """Verschiebt mehrere Mails in EINER IMAP-Session (statt N Einzel-Requests/Logins)."""
    if not data.dest:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Zielordner fehlt")
    acc = _account(account_id, user, session)
    generation = _generation_args(session, account_id, data.folder, data.uidvalidity, write=True) if data.uids else {}
    try:
        result = imap_mod.move_messages(acc, _account_secret(acc), data.uids, data.dest, folder=data.folder, **generation)
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001
        logger.warning("Batch-Verschieben fehlgeschlagen (account_id=%s)", account_id, exc_info=True)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Verschieben fehlgeschlagen")
    _spam_lernen(acc, user, session, data.folder, data.uids, data.dest)
    try:
        cache_mod.hide_uids(session, account_id, data.folder, data.uids, **generation)
    except Exception:  # noqa: BLE001
        pass
    bus.publish(user.id, {"type": "mail", "account_id": account_id, "folder": data.folder})
    return {"ok": True, "result": result}


@router.delete("/{account_id}/messages/{uid}")
def delete_message(
    account_id: int,
    uid: str,
    folder: FolderParam = "INBOX",
    uidvalidity: int | None = None,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    acc = _account(account_id, user, session)
    generation = _generation_args(session, account_id, folder, uidvalidity, write=True)
    try:
        result = imap_mod.delete_message(acc, _account_secret(acc), uid, folder=folder, **generation)
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001
        logger.warning("Nachricht löschen fehlgeschlagen (account_id=%s)", account_id, exc_info=True)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Löschen fehlgeschlagen")
    timing.mark("result", result)
    try:
        cache_mod.hide_uids(session, account_id, folder, [uid], **generation)
    except Exception:  # noqa: BLE001
        pass
    with timing.phase("notify"):
        bus.publish(user.id, {"type": "mail", "account_id": account_id, "folder": folder})
    return {"ok": True, "result": result}


@router.post("/{account_id}/draft")
def save_draft(
    account_id: int,
    data: SendRequest,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    _reject_if_too_large(data)
    acc = _account(account_id, user, session)
    try:
        ok = imap_mod.save_draft(
            acc,
            _account_secret(acc),
            to=", ".join(str(x) for x in data.to),
            cc=", ".join(str(x) for x in data.cc),
            subject=data.subject,
            body=data.body,
            html=data.html,
        )
    except Exception:  # noqa: BLE001
        logger.warning("Entwurf speichern fehlgeschlagen (account_id=%s)", account_id, exc_info=True)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Entwurf speichern fehlgeschlagen")
    return {"ok": ok}


def _resolve_from(acc: MailAccount, data: SendRequest, user: User, session: Session) -> tuple[str, str]:
    """Prüft den gewünschten Absender-Alias gegen die konfigurierten Identitäten.

    Ohne Alias → ("", "") (smtp nutzt dann die Konto-Adresse). Ist ``from_addr``
    gesetzt, MUSS er entweder die Konto-Adresse selbst sein oder zu einer Identität
    dieses Kontos gehören — sonst 400 (verhindert beliebiges From-Spoofing)."""
    want = (data.from_addr or "").strip().lower()
    if not want:
        return "", ""
    if want == (acc.email or "").strip().lower():
        return acc.email, (data.from_name or "").strip()
    stmt = select(MailIdentity).where(
        MailIdentity.user_id == user.id,
        MailIdentity.account_id == acc.id,
    )
    for ident in session.exec(stmt).all():
        if (ident.email or "").strip().lower() == want:
            # Anzeigename: expliziter Wunsch, sonst der der Identität.
            return ident.email, (data.from_name or ident.name or "").strip()
    raise HTTPException(
        status.HTTP_400_BAD_REQUEST,
        "Absenderadresse gehört zu keiner konfigurierten Identität dieses Kontos.",
    )


@router.post("/{account_id}/send", status_code=status.HTTP_202_ACCEPTED)
async def send(
    account_id: int,
    data: SendRequest,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    _reject_if_too_large(data)
    # Sync-DB-Zugriff (session.get) in einer async-Route -> Threadpool, damit der
    # Event-Loop nicht blockiert.
    acc = await run_in_threadpool(_account, account_id, user, session)
    from_addr, from_name = await run_in_threadpool(_resolve_from, acc, data, user, session)
    pw = _account_secret(acc)
    try:
        raw = await smtp_mod.send_message(
            acc,
            pw,
            to=[str(x) for x in data.to],
            subject=data.subject,
            body=data.body,
            cc=[str(x) for x in data.cc],
            bcc=[str(x) for x in data.bcc],
            in_reply_to=data.in_reply_to,
            attachments=[a.model_dump() for a in data.attachments],
            html=data.html,
            read_receipt=data.read_receipt,
            delivery_receipt=data.delivery_receipt,
            from_addr=from_addr,
            from_name=from_name,
        )
    except SMTPRecipientsRefused as exc:
        # Zielserver hat Empfänger abgelehnt (z. B. Tippfehler / unbekannte Domain).
        try:
            addrs = ", ".join(str(a) for a in exc.recipients)
        except Exception:  # noqa: BLE001
            addrs = ""
        logger.warning("Versand: Empfänger abgelehnt (account_id=%s): %s", account_id, addrs)
        detail = "Empfänger abgelehnt" + (f": {addrs}" if addrs else "")
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail + " — Adresse prüfen (unbekannt oder ungültige Domain?).")
    except Exception:  # noqa: BLE001
        logger.warning("Versand fehlgeschlagen (account_id=%s)", account_id, exc_info=True)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Versand fehlgeschlagen")

    # Kopie in „Gesendet" ablegen (best-effort; IMAP ist blockierend → Threadpool).
    # Schlägt das fehl, gilt der Versand trotzdem als erfolgreich.
    try:
        await run_in_threadpool(imap_mod.save_to_sent, acc, pw, raw)
    except Exception:  # noqa: BLE001
        logger.warning("Gesendete Mail nicht in 'Gesendet' ablegbar (account_id=%s)", account_id, exc_info=True)
    return {"sent": True}


@router.post("/{account_id}/schedule", status_code=status.HTTP_201_CREATED)
async def schedule_send(
    account_id: int,
    data: ScheduleCreate,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    """Eine Mail zum SPÄTEREN Versand parken. Der Scheduler sendet sie zur Zeit
    ``send_at`` (Granularität ~1-2 Min). Body/Empfänger/Anhänge liegen bis dahin
    Fernet-verschlüsselt in der DB (seal_json) und werden nach dem Versuch gelöscht."""
    _reject_if_too_large(data)
    # Konto-Zugriff prüfen (wirft bei fremdem/fehlendem Konto).
    acc = await run_in_threadpool(_account, account_id, user, session)
    # Absender-Alias schon jetzt gegen die Identitäten prüfen, damit der Scheduler
    # später nur geprüfte Werte durchreicht (kein Spoofing über die geparkte Payload).
    from_addr, from_name = await run_in_threadpool(_resolve_from, acc, data, user, session)
    # Zeitpunkt auf naive UTC bringen (aware -> umrechnen; naiv -> als UTC deuten).
    sa = data.send_at
    send_at = sa.astimezone(_dt.timezone.utc).replace(tzinfo=None) if sa.tzinfo else sa
    now = _dt.datetime.now(_dt.timezone.utc).replace(tzinfo=None)
    if send_at <= now:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Zeitpunkt liegt in der Vergangenheit")
    payload = data.model_dump(mode="json", exclude={"send_at"})
    payload["from_addr"], payload["from_name"] = from_addr, from_name
    row = ScheduledMail(
        user_id=user.id, account_id=account_id,
        subject=data.subject, to_addrs=", ".join(str(x) for x in data.to),
        payload_json=seal_json(payload), send_at=send_at, status="pending",
    )
    session.add(row)
    session.commit()
    session.refresh(row)
    return {"id": row.id, "send_at": row.send_at.isoformat(), "status": row.status}


@router.post("/{account_id}/messages/{uid}/read-receipt", status_code=status.HTTP_202_ACCEPTED)
async def send_read_receipt(
    account_id: int,
    uid: str,
    folder: FolderParam = "INBOX",
    uidvalidity: int | None = None,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    """Sendet eine Lesebestätigung (MDN) an den Absender — nur wenn dieser sie
    per Header angefordert hat. Wird vom Bestätigungs-Hinweis im Reader ausgelöst."""
    # Sync-DB-Zugriff in einer async-Route -> Threadpool (Event-Loop nicht blocken).
    acc = await run_in_threadpool(_account, account_id, user, session)
    pw = _account_secret(acc)
    generation = await run_in_threadpool(_generation_args, session, account_id, folder, uidvalidity, write=True)
    msg = await run_in_threadpool(imap_mod.get_message, acc, pw, uid, folder, **generation)
    if msg is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Nachricht nicht gefunden")
    req = (msg.get("mdn_request") or "").strip()
    if not req:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Diese Nachricht fordert keine Lesebestätigung an")
    try:
        await smtp_mod.send_mdn(
            acc,
            pw,
            to=req,
            original_message_id=msg.get("message_id", ""),
            original_subject=msg.get("subject", ""),
            original_date=msg.get("date", ""),
        )
    except Exception:  # noqa: BLE001
        logger.warning("Lesebestätigung senden fehlgeschlagen (account_id=%s)", account_id, exc_info=True)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Lesebestätigung konnte nicht gesendet werden")
    return {"sent": True}
