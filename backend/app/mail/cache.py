"""Lokaler Mail-Cache (DB) für schnelle Listenanzeige + Delta-Sync.

Idee (Thunderbird-Stil): Die Liste eines Ordners kommt SOFORT aus der SQLite-DB.
Ein Sync holt vom IMAP-Server nur die NEUEN Mails (Köpfe), entfernt gelöschte
und gleicht Flags ab. Der Cache ist reine Beschleunigung — schlägt etwas fehl,
fällt der Aufrufer auf den Live-Abruf zurück.
"""
from __future__ import annotations

import logging
import os
import time
import datetime as dt
import json
import re
import threading
from email.utils import parsedate_to_datetime

from imap_tools import AND
from sqlalchemy import delete, func, literal, update
from sqlalchemy.orm import defer
from sqlmodel import Session, select

from ..models import CachedFolder, CachedMessage, FolderSync, MailAccount
from .imap import FLAGGED, SEEN, _detail_dict, _mailbox, _snippet, keywords_of, thread_headers

from . import imap as imap_mod
from . import timing

logger = logging.getLogger(__name__)

# Obergrenze für Kopfzeilen. Zusätzlich stoppt der Header-Abruf nach zwei Sekunden
# zwischen 50er-Paketen; ein laufendes IMAP-Kommando hat seinen Socket-Timeout.
# Bewusst nicht zu hoch: ein Lauf bleibt zeitlich beschaenkt; sehr große Ordner
# füllen sich über mehrere Syncs. Der Sync committet ATOMAR (nur einmal am Ende),
# damit die Liste während des Aufbaus nie einen inkonsistenten Zwischenstand zeigt.
_SYNC_CAP = 1000
# Erst nach so vielen Syncs IN FOLGE ohne Server-Treffer wird eine Mail entfernt.
# Härtung gegen flatternde Cluster-Server (z. B. web.de), die je Verbindung eine
# andere Ordnersicht liefern — sonst würden Mails ständig verschwinden/wiederkommen.
_MISS_LIMIT = 5
# Flag-Abgleich nur für die neuesten N UIDs (dort ändern sich Flags am ehesten).
_FLAG_WINDOW = 120
# Der Flag-Abgleich (Header-Fetch vieler Mails) ist der teuerste Teil eines Syncs
# und ändert sich selten. Darum höchstens alle N Sekunden — häufige Ordner-
# wechsel/Polls laufen dann nur noch billig (Status + UID-Diff).
_FLAG_REFRESH_SECS = 25
# ... aber NICHT stur alle 25 s: wie teuer der Abgleich ist, haengt komplett vom
# Konto ab. Gemessen am 02.09.2026:
#   web.de           43 ms Verbindung,  Abgleich vernachlaessigbar
#   Gmail (7 Mails)  250 ms Verbindung, Abgleich  0,4 s
#   Gmail (112 Mails) 8,4 s Verbindung, Abgleich 13,4 s   <-- 51 % des Syncs
# Bei diesem Konto lief der 13-Sekunden-Abgleich also alle 25 Sekunden und hat
# die Konto-Verbindung dauerhaft belegt: neue Mails kamen nicht durch, Loeschen
# meldete "fehlgeschlagen". Darum wartet der naechste Abgleich umso laenger, je
# teurer der letzte war (Faktor _FLAG_COST_FACTOR). Schnelle Konten bleiben bei
# den 25 s, teure regeln sich selbst herunter - ohne dass jemand etwas einstellt.
_FLAG_COST_FACTOR = 20
# Obergrenze, damit Flags auch bei sehr langsamen Konten nicht ewig veralten.
_FLAG_REFRESH_MAX = 600.0
# (account_id, folder) -> Dauer des letzten Flag-Abgleichs in Sekunden.
# Bewusst nur im Speicher: nach einem Neustart einmal messen ist billiger als
# ein DB-Feld samt Migration.
_flag_cost: dict[tuple[int, str], float] = {}


# Wie lange die Gelesen-Entscheidung des Nutzers einen Sync ueberstimmt.
# Der Zweck ist EIN Rennen: der Nutzer klickt "gelesen", gleichzeitig laeuft ein
# Sync, der den alten Serverstand mitbringt und den Klick wieder wegschreibt.
# Das ist in Sekunden vorbei - danach ist der Server die Wahrheit.
#
# Bis 1.85.0 galt die Sperre DAUERHAFT, und die Migration setzte sie beim Anlegen
# der Spalte fuer jede damals gelesene Mail. Wer eine solche Mail spaeter in der
# Gmail-App als ungelesen markierte, sah das in SelfMailer nie wieder (am
# 03.09.2026 an uid 2443 und 2439 nachgewiesen: Server ungelesen, Cache gelesen).
# Gegen flatternde Server (web.de) schuetzt das `reliable`-Gate weiter unten -
# dafuer war diese Sperre nie noetig.
_STICKY_SECS = 60.0


def _sticky_aktiv(row: CachedMessage, jetzt: dt.datetime | None = None) -> bool:
    """Ist die Nutzer-Entscheidung dieser Zeile noch juenger als _STICKY_SECS?

    Ohne Zeitstempel gilt sie als abgelaufen. Genau das heilt den Altbestand aus
    der alten Migration von selbst - ohne Daten-Reparatur.
    """
    if not row.seen_sticky:
        return False
    gesetzt = _as_utc(row.seen_sticky_at)
    if gesetzt is None:
        return False
    jetzt = jetzt or dt.datetime.now(dt.timezone.utc)
    return (jetzt - gesetzt).total_seconds() < _STICKY_SECS


# Wie lange ein Loesch-Tombstone eine Mail ausblendet, obwohl der Server sie
# noch listet.
#
# Zweck ist ein kurzes Nachwehen: ein flatternder Server (web.de) liefert eine
# gerade geloeschte Mail noch ein paar Syncs lang mit, und ohne den Tombstone
# taeuchte sie in der Liste wieder auf. Nach _MISS_LIMIT (5) Syncs ohne
# Server-Treffer fliegt die Zeile ohnehin ganz raus.
#
# Ohne Ablauf ist der Tombstone aber eine Falle: liefert der Server die Mail
# DAUERHAFT weiter (weil die Loeschung gar nicht durchging), raeumt miss_count
# nie auf - er zaehlt ja nur, wenn die UID fehlt. Genau so lag am 03.09.2026
# uid 2445 unsichtbar im Posteingang eines Gmail-Kontos: Server 104 Mails,
# Liste 103, die Mail selbst per /messages/<uid> problemlos abrufbar.
_HIDDEN_SECS = 600.0


def _tombstone_aktiv(row: CachedMessage, jetzt: dt.datetime | None = None) -> bool:
    """Blendet dieser Tombstone die Mail noch aus?

    Ohne Zeitstempel gilt er als abgelaufen - damit taucht der Altbestand beim
    naechsten Sync von selbst wieder auf, ohne Daten-Reparatur.
    """
    if not row.hidden:
        return False
    gesetzt = _as_utc(row.hidden_at)
    if gesetzt is None:
        return False
    jetzt = jetzt or dt.datetime.now(dt.timezone.utc)
    return (jetzt - gesetzt).total_seconds() < _HIDDEN_SECS


def _flag_intervall(account_id: int, folder: str) -> float:
    """Wie lange muss seit dem letzten Flag-Abgleich vergangen sein?"""
    letzte = _flag_cost.get((account_id, folder))
    if letzte is None:
        return _FLAG_REFRESH_SECS
    return min(_FLAG_REFRESH_MAX, max(_FLAG_REFRESH_SECS, letzte * _FLAG_COST_FACTOR))


# Wie oft trotz CONDSTORE einmal ALLE Flags neu gelesen werden.
#
# CONDSTORE meldet nur, was sich SEIT unserem gespeicherten MODSEQ geaendert
# hat. Was schon falsch im Cache stand, als dieser Stand gesetzt wurde, meldet
# es nie wieder - es gibt dann keinen Weg mehr, der das je korrigiert. Genau das
# ist am 03.09.2026 passiert: zwei Mails (uid 2443, 2439) waren auf dem Server
# ungelesen und im Cache "gelesen", und der Sync meldete stur
# flags_geprueft=0/flags_weg=condstore. Auch nachdem die eigentliche Ursache
# (dauerhafte seen_sticky-Sperre) in 1.86.0 behoben war, blieb es so - der
# reparierende Weg lief einfach nicht mehr.
#
# Deshalb: der schnelle Weg bleibt der Normalfall, aber alle 15 Minuten laeuft
# zusaetzlich der volle Abgleich. Auf dem langsamsten Konto kostet der ~1,4 s.
_FLAG_FULL_SECS = 900.0

# ROLLBACK am 03.09.2026 abends: der ordnerweite SEARCH-Abgleich ist per Default
# AUS. Er war fachlich richtig (er schloss den blinden Fleck bei alten Mails),
# hat aber im Betrieb eine Anzeige erzeugt, die der Nutzer zu Recht als kaputt
# empfand: der Zaehler meldete ungelesene Mails, die in der Liste nicht
# auftauchten. Vorrang hat, dass Zahl und Liste zueinander passen.
#
# Der Code bleibt samt Tests stehen, damit die Untersuchung morgen ohne
# Wiederaufbau weitergehen kann: SELFMAILER_FLAG_SEARCH=1 schaltet ihn an.
_FLAG_SEARCH_ENABLED = os.getenv("SELFMAILER_FLAG_SEARCH", "0").strip().lower() in {"1", "true", "yes"}
# (account_id, folder) -> monotonic-Zeit des letzten VOLLEN Abgleichs.
# Wie _flag_cost bewusst nur im Speicher: nach einem Neustart einmal voll zu
# lesen ist billiger als ein DB-Feld samt Migration - und heilt Drift sogar
# schneller.
_flag_full_at: dict[tuple[int, str], float] = {}


def _voller_abgleich_faellig(account_id: int, folder: str) -> bool:
    """Ist der periodische Voll-Abgleich dran?

    `None`-Pruefung, NICHT `.get(..., 0.0)`: time.monotonic() startet auf einem
    frisch gebooteten System nahe null, dann waere `jetzt - 0.0 < _FLAG_FULL_SECS`
    und der erste Voll-Abgleich liefe nie. Genau der Fehler ist am 02.09.2026
    schon einmal in der Sweep-Drosselung passiert und nur der CI aufgefallen.
    """
    letzter = _flag_full_at.get((account_id, folder))
    return letzter is None or (time.monotonic() - letzter) >= _FLAG_FULL_SECS
# Obergrenze für den Volltext, den der Sync gleich mit ablegt (JSON-Länge).
# Gilt beim Öffnen/Vorladen und bei explizitem store_bodies=True. Der normale
# Listen-Sync lädt seit 1.95.0 ausschließlich Kopfzeilen und MIME-Metadaten.
# Der Deckel hält Ausreißer (bildlastige Newsletter) aus der DB; solche Mails
# werden beim Öffnen wie bisher live geholt.
_DETAIL_CACHE_MAX = 100 * 1024


def _as_utc(value: dt.datetime | None) -> dt.datetime | None:
    """Naive (aus SQLite gelesene) Zeit als UTC interpretieren, sonst unverändert."""
    if value is None:
        return None
    return value.replace(tzinfo=dt.timezone.utc) if value.tzinfo is None else value


def _to_utc_naive(value: dt.datetime | None) -> dt.datetime | None:
    """Sortier-Datum auf NAIVE UTC normalisieren. Sonst mischen sich timezone-aware
    Header (z. B. +0200/GMT) und naive (z. B. '-0000' oder ohne Offset) — SQLite
    vergleicht dann die lokale Uhrzeit-Komponente statt des absoluten Zeitpunkts und
    sortiert falsch (Uhrzeit zerwürfelt). Aware -> nach UTC umrechnen + tz entfernen;
    naive bleibt (RFC '-0000' meint bereits UTC)."""
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return value


def backfill_sort_dates(session: Session) -> int:
    """Einmalige Reparatur: bestehende sort_date aus dem gespeicherten Header (date_str)
    NEU parsen + auf naive UTC normalisieren. Behebt falsch sortierte Altbestände
    (gemischte Zeitzonen). Idempotent; liefert die Anzahl korrigierter Zeilen."""
    fixed = 0
    rows = session.exec(select(CachedMessage).options(defer(CachedMessage.detail_json)).where(CachedMessage.date_str != "")).all()
    for r in rows:
        try:
            d = _to_utc_naive(parsedate_to_datetime(r.date_str))
        except (TypeError, ValueError):
            continue
        if d is not None and r.sort_date != d:
            r.sort_date = d
            session.add(r)
            fixed += 1
    if fixed:
        session.commit()
    return fixed


def _to_dict(r: CachedMessage) -> dict:
    return {
        "uid": r.uid, "subject": r.subject, "from": r.from_addr, "date": r.date_str,
        "uidvalidity": r.uidvalidity, "folder": r.folder,
        "seen": r.seen, "flagged": r.flagged, "snippet": r.snippet,
        "has_attachments": r.has_attachments,
        # Thread-Header für die Konversations-Gruppierung im Frontend.
        "message_id": r.message_id, "in_reply_to": r.in_reply_to, "references": r.refs,
        # Gesetzte Labels (IMAP-Keywords).
        "labels": r.keywords.split() if r.keywords else [],
    }


def has_cache(session: Session, account_id: int, folder: str) -> bool:
    return session.exec(
        select(FolderSync).where(FolderSync.account_id == account_id, FolderSync.folder == folder)
    ).first() is not None


def known_empty(session: Session, account_id: int, folder: str) -> bool:
    state = session.exec(select(FolderSync).where(
        FolderSync.account_id == account_id, FolderSync.folder == folder)).first()
    return state is not None and state.last_sync is not None and state.total == 0


@timing.measured("cache_list")
def read_messages(
    session: Session, account_id: int, folder: str, limit: int = 50, offset: int = 0,
    *, pin_flagged: bool = False, keyword: str = "", unread: bool = False,
) -> list[dict]:
    """Kopfzeilen eines Ordners, neueste zuerst.

    ``pin_flagged``: markierte Mails (Stern) zuerst. Bewusst SERVERSEITIG sortiert
    und nicht im Frontend — nur so stehen auch markierte Mails von Seite 12 oben
    auf Seite 1. Eine Frontend-Sortierung könnte immer nur die geladene Seite
    umsortieren.
    ``keyword``: nur Mails mit diesem Label (IMAP-Keyword) — über den GANZEN Ordner-
    Cache (alle Seiten), damit der Label-Filter nicht nur die geladene Seite trifft.
    ``unread``: nur ungelesene — aus demselben Grund SERVERSEITIG. Bis 1.90.0 hat das
    Frontend dafür die geladene Seite (50 Zeilen) durchsucht. Am 03.09.2026 fiel auf,
    was das anrichtet: web.de meldete 34 ungelesene Mails im Posteingang, der Filter
    "ungelesen" zeigte NICHTS — die 34 lagen unter 965 Mails weiter hinten, also
    außerhalb der geladenen Seite. Der Zähler war richtig, nur unerreichbar."""
    order = [CachedMessage.sort_date.desc(), CachedMessage.id.desc()]
    if pin_flagged:
        order.insert(0, CachedMessage.flagged.desc())
    stmt = (
        select(CachedMessage).options(defer(CachedMessage.detail_json))
        .where(
            CachedMessage.account_id == account_id, CachedMessage.folder == folder,
            CachedMessage.hidden == False,  # noqa: E712 - ausgeblendete (gelöschte) nicht zeigen
        )
    )
    if unread:
        stmt = stmt.where(CachedMessage.seen == False)  # noqa: E712
    if keyword:
        # Wort-genau gegen die leerzeichen-getrennten Keywords matchen (kein Teilstring:
        # "Shelly" darf nicht "ShellyPro" treffen) → mit Leerzeichen umrahmt vergleichen.
        # LIKE-Sonderzeichen im Keyword escapen (v. a. "_" = Einzelzeichen-Wildcard, sonst
        # würde "test_pro" auch "testXpro" matchen), mit expliziter ESCAPE-Klausel.
        esc = keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        stmt = stmt.where(
            (literal(" ") + CachedMessage.keywords + literal(" ")).like(f"% {esc} %", escape="\\")
        )
    rows = session.exec(stmt.order_by(*order).offset(offset).limit(limit)).all()
    return [_to_dict(r) for r in rows]


def read_unified(
    session: Session, account_ids: list[int], limit: int = 50, offset: int = 0,
) -> list[dict]:
    """Aggregierte INBOX-Kopfzeilen ÜBER MEHRERE Konten (nur Cache), neueste zuerst.

    Eine einzige Abfrage über alle Konten → korrekte globale Paginierung. Jede Zeile
    trägt zusätzlich ``account_id`` zur Zuordnung im Frontend (Öffnen/Antworten)."""
    if not account_ids:
        return []
    stmt = (
        select(CachedMessage).options(defer(CachedMessage.detail_json))
        .where(
            CachedMessage.account_id.in_(account_ids),
            CachedMessage.folder == "INBOX",
            CachedMessage.hidden == False,  # noqa: E712 - Ausgeblendete (gelöschte) nicht zeigen
        )
        .order_by(CachedMessage.sort_date.desc(), CachedMessage.id.desc())
        .offset(offset)
        .limit(limit)
    )
    out: list[dict] = []
    for r in session.exec(stmt).all():
        d = _to_dict(r)
        d["account_id"] = r.account_id
        out.append(d)
    return out


# Betreff-Normalisierung — MUSS 1:1 zum Frontend (lib/threads.ts normalizeSubject)
# passen, damit die Schlüssel der Counterpart-Map dort greifen: Re/AW/Fwd/…-Präfixe
# (auch CJK) wiederholt abschneiden, Whitespace glätten, kleinschreiben.
_CP_PREFIX_RE = re.compile(r"^\s*(re|aw|fwd?|wg|sv|antw?|antwort|回复|转发)\s*(\[\d+])?\s*:\s*", re.IGNORECASE)


def _norm_subject(subject: str) -> str:
    s = (subject or "").strip()
    for _ in range(10):
        n = _CP_PREFIX_RE.sub("", s)
        if n == s:
            break
        s = n
    return re.sub(r"\s+", " ", s).strip().lower()


def _addr_of(frm: str) -> str:
    m = re.search(r"<([^>]+)>", frm or "")
    return (m.group(1) if m else (frm or "")).strip().lower()


def thread_counterparts(session: Session, account_id: int, own_emails: list[str]) -> dict[str, str]:
    """Je Thread (normalisierter Betreff) den zuletzt gesehenen NICHT-eigenen Absender
    über den GESAMTEN Konto-Cache (alle Ordner).

    Zweck: Die Listen-Konversation kennt so ihren Gesprächspartner auch dann, wenn
    dessen Eingangsmails gerade nicht in der geladenen Seite stehen (Pagination/
    Stern-Sortierung) — dann steht in der Liste NIE fälschlich „Ich".
    Rückgabe: { normalisierter_Betreff: roher From-Header des Gegenübers }.
    """
    own = {_addr_of(e) for e in own_emails if e}
    rows = session.exec(
        select(CachedMessage.subject, CachedMessage.from_addr)
        .where(CachedMessage.account_id == account_id)
        .order_by(CachedMessage.sort_date.desc(), CachedMessage.id.desc())
        .limit(4000)
    ).all()
    out: dict[str, str] = {}
    for subject, from_addr in rows:
        key = _norm_subject(subject or "")
        if not key or key in out:                 # neueste zuerst → erster Treffer gewinnt
            continue
        if _addr_of(from_addr) in own:            # eigene Mail → nicht der Gegenüber
            continue
        out[key] = from_addr or ""
    return out


def recent_unseen(session: Session, account_id: int, folder: str = "INBOX", limit: int = 5) -> list[dict]:
    """Neueste UNGELESENE Köpfe eines Ordners (für eine Badge-Vorschau).

    Reiner Cache-Lesezugriff; enthält zusätzlich `ts` (ISO-Sortierdatum), damit
    der Aufrufer Mails mehrerer Konten zeitlich mischen kann.
    """
    rows = session.exec(
        select(CachedMessage).options(defer(CachedMessage.detail_json))
        .where(
            CachedMessage.account_id == account_id,
            CachedMessage.folder == folder,
            CachedMessage.seen == False,  # noqa: E712 - SQL-Vergleich, nicht `is False`
            CachedMessage.hidden == False,  # noqa: E712
        )
        .order_by(CachedMessage.sort_date.desc(), CachedMessage.id.desc())
        .limit(limit)
    ).all()
    return [
        {
            "uid": r.uid, "subject": r.subject, "from": r.from_addr,
            "date": r.date_str, "ts": r.sort_date.isoformat() if r.sort_date else "",
        }
        for r in rows
    ]


def folder_uids(session: Session, account_id: int, folder: str) -> list[str]:
    """Alle gecachten UIDs eines Ordners (neueste zuerst) — für "Alle auswählen".

    Bewusst nur die UIDs (kein Body/Snippet), damit das Selektieren über alle
    Seiten hinweg billig bleibt. Begrenzt durch die Cache-Tiefe (sync cap).
    """
    rows = session.exec(
        select(CachedMessage.uid)
        .where(
            CachedMessage.account_id == account_id, CachedMessage.folder == folder,
            CachedMessage.hidden == False,  # noqa: E712
        )
        .order_by(CachedMessage.sort_date.desc(), CachedMessage.id.desc())
    ).all()
    return [u for u in rows if u]


def unseen_by_folder(session: Session, account_id: int) -> dict[str, int]:
    """Ungelesen-Zahl je Ordner AUS DEM CACHE — konsistent mit der angezeigten Liste.

    Verhindert die verwirrende Situation „Badge zeigt 7 ungelesen, aber keine sichtbar":
    die Zahl kommt dann aus derselben Quelle wie die Liste (der Cache), nicht aus dem
    (bei web.de unzuverlässigen) Server-Status.
    """
    rows = session.exec(
        select(CachedMessage.folder, func.count())
        .where(
            CachedMessage.account_id == account_id,
            CachedMessage.seen == False,  # noqa: E712
            CachedMessage.hidden == False,  # noqa: E712 - ausgeblendete zählen nicht
        )
        .group_by(CachedMessage.folder)
    ).all()
    return {folder: int(cnt) for folder, cnt in rows}


def cached_folder_names(session: Session, account_id: int) -> set[str]:
    """Ordner, für die überhaupt Cache-Zeilen existieren (nur für die stimmt die
    Cache-Ungelesen-Zahl; sonst besser beim Server-Wert bleiben)."""
    rows = session.exec(
        select(CachedMessage.folder).where(CachedMessage.account_id == account_id).distinct()
    ).all()
    return {f for f in rows if f}


def read_folder_counts(session: Session, account_id: int) -> list[dict]:
    """Gecachte Ordnerliste + Zähler (für die SOFORTige Seitenleiste beim F5).

    Leer, wenn für das Konto noch nie ein Live-Abruf lief — dann fällt der
    Aufrufer auf Live-IMAP zurück.
    """
    rows = session.exec(
        select(CachedFolder)
        .where(CachedFolder.account_id == account_id)
        .order_by(CachedFolder.idx)
    ).all()
    return [{"name": r.folder, "unseen": r.unseen, "total": r.total, "special": r.special} for r in rows]


def write_folder_counts(session: Session, account_id: int, items: list[dict]) -> list[dict]:
    """Ersetzt den Ordner-Cache eines Kontos mit frisch live geholten Zählern.

    Ordner mit gescheitertem STATUS ("failed") behalten ihre alten Zähler (seit
    1.99.1) - sonst stuende dort 0. Liefert die tatsaechlich gespeicherte Liste."""
    old = session.exec(
        select(CachedFolder).where(CachedFolder.account_id == account_id)
    ).all()
    alt = {r.folder: (r.unseen, r.total) for r in old}
    for r in old:
        session.delete(r)
    out: list[dict] = []
    for idx, it in enumerate(items):
        name = it.get("name")
        if not name:
            continue
        unseen, total = int(it.get("unseen", 0) or 0), int(it.get("total", 0) or 0)
        if it.get("failed") and name in alt:
            unseen, total = alt[name]
        session.add(CachedFolder(
            account_id=account_id, folder=name, idx=idx, unseen=unseen, total=total,
            special=str(it.get("special", "") or ""),
        ))
        out.append({**it, "unseen": unseen, "total": total})
    session.commit()
    return out


@timing.measured("cache_read")
def read_detail(session: Session, account_id: int, folder: str, uid: str) -> dict | None:
    """Gecachten Mail-Volltext zurückgeben (oder None, wenn noch nie geöffnet).

    seen/flagged werden aus der aktuellen Cache-Zeile übernommen (frischer als
    der eingefrorene JSON-Stand), damit die Anzeige stimmt.
    """
    row = session.exec(
        select(CachedMessage).where(
            CachedMessage.account_id == account_id, CachedMessage.folder == folder, CachedMessage.uid == uid
        )
    ).first()
    if not row or not row.detail_json:
        return None
    try:
        detail = json.loads(row.detail_json)
    except (ValueError, TypeError):
        return None
    detail["seen"] = row.seen
    detail["flagged"] = row.flagged
    detail["uidvalidity"] = row.uidvalidity
    detail["folder"] = row.folder
    # Alte positive Analysen wurden ohne Trust-/Alignment-Prüfung erstellt.
    # Auch im Offline-Fallback niemals als verifiziert ausliefern.
    auth = detail.get("auth")
    if (not isinstance(auth, dict) or auth.get("analysis_version") != 2
            or auth.get("analysis_policy") != imap_mod.auth_policy_key()):
        detail["auth"] = None
    return detail


def detail_veraltet(detail: dict) -> bool:
    """Gecachter Volltext aus der Zeit vor der Header-Dekodierung?

    Bis 1.97.3 fehlte List-Unsubscribe ganz, wurde roh (RFC 2047 "=?...?=")
    gespeichert oder bei 2000 Zeichen abgeschnitten - dann fehlt der
    Abmelde-Knopf. Solche Eintraege einmal live neu holen."""
    lu = detail.get("list_unsubscribe")
    if lu is None or "=?" in lu or len(lu) == 2000:
        return True
    # Bis 1.97.9 standen eingebettete Bilder als rohes cid: im HTML (kaputte
    # Bildsymbole) und doppelt in der Anhangliste. Solche Eintraege neu holen.
    return detail.get("cid_inline") is None and "cid:" in (detail.get("html") or "").lower()


@timing.measured("cache_header")
def read_header(session: Session, account_id: int, folder: str, uid: str) -> dict | None:
    """Nur den gecachten Kopf (Betreff/Absender/Datum/Vorschau) einer Mail.

    Rückfall, wenn die Mail serverseitig weg ist und KEIN Volltext gecacht wurde:
    besser die Vorschau aus dem Zwischenspeicher zeigen als „nicht gefunden".
    """
    row = session.exec(
        select(CachedMessage).options(defer(CachedMessage.detail_json)).where(
            CachedMessage.account_id == account_id, CachedMessage.folder == folder, CachedMessage.uid == uid
        )
    ).first()
    return _to_dict(row) if row else None


def uncached_detail_uids(session: Session, account_id: int, folder: str, uids: list[str]) -> list[str]:
    """Von uids diejenigen, die noch KEINEN gecachten Volltext haben.

    Damit das Vorwärmen nur fehlende Bodies holt (kein erneuter Server-Abruf
    für schon gecachte Mails).
    """
    if not uids:
        return []
    rows = session.exec(
        select(CachedMessage.uid).where(
            CachedMessage.account_id == account_id,
            CachedMessage.folder == folder,
            CachedMessage.uid.in_(uids),
            CachedMessage.detail_json != "",
        )
    ).all()
    have = set(rows)
    return [u for u in uids if u not in have]


@timing.measured("cache_write")
def write_detail(session: Session, account_id: int, folder: str, uid: str, detail: dict) -> None:
    """Legt den live geholten Mail-Volltext im Cache ab (für schnelles Wieder-Öffnen)."""
    row = session.exec(
        select(CachedMessage).where(
            CachedMessage.account_id == account_id, CachedMessage.folder == folder, CachedMessage.uid == uid
        )
    ).first()
    if not row:
        return
    # Ein paralleler Sync könnte die Generation schon gewechselt haben.
    if detail.get("uidvalidity", 0) != row.uidvalidity:
        return
    try:
        encoded = json.dumps(detail, ensure_ascii=False)
        if len(encoded) > _DETAIL_CACHE_MAX:
            return
    except (TypeError, ValueError):
        return
    session.execute(update(CachedMessage).where(
        CachedMessage.account_id == account_id, CachedMessage.folder == folder,
        CachedMessage.uid == uid, CachedMessage.uidvalidity == detail.get("uidvalidity", 0)
    ).values(detail_json=encoded, snippet=_snippet(detail.get("text", ""), detail.get("html", "")),
             has_attachments=bool(detail.get("attachments"))).execution_options(synchronize_session=False))
    session.commit()


# Neue Mails gleich vollstaendig vorladen (seit 1.97.2). Am 24.10.2026 an einem
# Gmail-Konto gemessen: das erste Oeffnen einer neuen Mail brauchte 3,9 s (Live-
# Abruf), jedes weitere 15 ms (Cache). Der Hintergrund holt den Text deshalb
# direkt nach dem Abgleich - in EINEM Abruf, ohne Gelesen-Flag (BODY.PEEK).
# Grenzen: hoechstens N Mails je Lauf, je hoechstens _PREFETCH_MAX_BYTES Rohgroesse;
# was darueber liegt, wird wie bisher beim Oeffnen geladen. 0 schaltet ab.
_PREFETCH_NEW_MAX = max(0, int(os.getenv("SELFMAILER_PREFETCH_NEW", "20") or 0))
_PREFETCH_MAX_BYTES = 1024 * 1024
# Hintergrund darf kurz auf eine Verbindung warten, aber keine Nutzer-Reserve nehmen.
_PREFETCH_LOCK_TIMEOUT = 10.0


def max_cached_uid(session: Session, account_id: int, folder: str) -> int | None:
    """Hoechste gecachte UID eines Ordners (aktuelle Generation) oder None.

    Fuer den IDLE-Schnelldurchlauf: Regeln nur auf Mails DARUEBER anwenden. Bei
    leerem Cache None -> der Aufrufer prueft dann wie bisher den ganzen Ordner.
    """
    fs = session.exec(
        select(FolderSync).where(FolderSync.account_id == account_id, FolderSync.folder == folder)
    ).first()
    if fs is None or not fs.uidvalidity:
        return None
    uids = session.exec(
        select(CachedMessage.uid).where(
            CachedMessage.account_id == account_id, CachedMessage.folder == folder,
            CachedMessage.uidvalidity == fs.uidvalidity,
        )
    ).all()
    zahlen = [int(u) for u in uids if str(u).isdigit()]
    return max(zahlen) if zahlen else None


def prefetch_new(session: Session, account: MailAccount, password: str, folder: str, uids: list[str]) -> int:
    """Volltexte frisch eingetroffener Mails vorladen; liefert die Anzahl.

    Nie fatal: ein Fehler hier kostet nur das Vorladen, die Mail wird dann beim
    Oeffnen wie bisher live geholt.
    """
    if not _PREFETCH_NEW_MAX or not uids or account.id is None:
        return 0
    todo = uncached_detail_uids(session, account.id, folder, list(uids))[-_PREFETCH_NEW_MAX:]
    if not todo:
        return 0
    try:
        details = imap_mod.get_messages(
            account, password, todo, folder, limit=len(todo), max_size=_PREFETCH_MAX_BYTES,
            lock_timeout=_PREFETCH_LOCK_TIMEOUT, op="prefetch-neu",
        )
    except Exception:  # noqa: BLE001 - Vorladen ist reine Beschleunigung
        logger.info("Vorladen neuer Mails uebersprungen (account_id=%s, folder=%s)", account.id, folder, exc_info=True)
        return 0
    n = 0
    for detail in details:
        uid = str(detail.get("uid") or "")
        if uid:
            write_detail(session, account.id, folder, uid, detail)
            n += 1
    return n


def _adjust_cached_unseen(session: Session, account_id: int, folder: str, delta: int) -> None:
    """Passt den aggregierten Ungelesen-Zähler eines Ordners SOFORT an (clamped >=0),
    sodass summary()/die Postfach-Badges nicht erst auf den nächsten Scheduler-Sync
    warten. Baut auf dem echten (vom Scheduler per IMAP STATUS gepflegten) Wert auf und
    korrigiert nur um die Nutzer-Aktion. Hält FolderSync UND CachedFolder konsistent."""
    if delta == 0:
        return
    fs = session.exec(
        select(FolderSync).where(FolderSync.account_id == account_id, FolderSync.folder == folder)
    ).first()
    if fs is not None:
        fs.unseen = max(0, int(fs.unseen) + delta)
        session.add(fs)
    cf = session.exec(
        select(CachedFolder).where(CachedFolder.account_id == account_id, CachedFolder.folder == folder)
    ).first()
    if cf is not None:
        cf.unseen = max(0, int(cf.unseen) + delta)
        session.add(cf)


def _set_row_seen(session: Session, account_id: int, row: CachedMessage, seen: bool) -> None:
    """seen an EINER Cache-Zeile setzen: Ordner-Ungelesen-Zähler nur bei echtem
    Wechsel mitziehen und gegen Sync-Überschreibung sperren (seen_sticky)."""
    if bool(row.seen) != bool(seen):
        _adjust_cached_unseen(session, account_id, row.folder, -1 if seen else 1)
        row.seen = seen
    row.seen_sticky = True
    row.seen_sticky_at = dt.datetime.now(dt.timezone.utc)
    session.add(row)


def update_flags(session: Session, account_id: int, folder: str, uid: str, *,
                 seen: bool | None = None, flagged: bool | None = None, uidvalidity: int | None = None) -> None:
    """Einzelaktionen nutzen denselben generationsgebundenen SQL-Pfad wie Batches."""
    set_flags_bulk(session, account_id, folder, [uid], seen=seen, flagged=flagged, uidvalidity=uidvalidity)


def update_keyword(session: Session, account_id: int, folder: str, uid: str, keyword: str, on: bool, *, uidvalidity: int | None = None) -> None:
    """Cache-Keywords (Labels) einer Mail nachziehen, wenn der Nutzer ein Label
    setzt/entfernt — sonst zeigt die Liste bis zum nächsten Sync das Alte."""
    row = session.exec(
        select(CachedMessage).where(
            CachedMessage.account_id == account_id, CachedMessage.folder == folder, CachedMessage.uid == uid
        )
    ).first()
    if not row:
        return
    if uidvalidity is not None and row.uidvalidity != uidvalidity:
        return
    kws = [k for k in row.keywords.split() if k]
    if on and keyword not in kws:
        kws.append(keyword)
    elif not on and keyword in kws:
        kws = [k for k in kws if k != keyword]
    session.execute(update(CachedMessage).where(
        CachedMessage.account_id == account_id, CachedMessage.folder == folder,
        CachedMessage.uid == uid, CachedMessage.uidvalidity == row.uidvalidity,
    ).values(keywords=" ".join(kws)).execution_options(synchronize_session=False))
    session.commit()


def update_keyword_bulk(
    session: Session, account_id: int, folder: str, uids: list[str], keyword: str, on: bool,
    *, uidvalidity: int | None = None,
) -> None:
    """Cache-Keywords (Labels) für mehrere Mails nachziehen (Batch-Operation).

    Gechunkt wie set_flags_bulk (SQLite-Variablenlimit). Liest nur die nötigen
    Spalten - die ganze Zeile würde den verschlüsselten Volltext mit entschlüsseln."""
    uids = [u for u in uids if u]
    for i in range(0, len(uids), 500):
        rows = session.exec(
            select(CachedMessage.id, CachedMessage.keywords).where(
                CachedMessage.account_id == account_id,
                CachedMessage.folder == folder,
                CachedMessage.uid.in_(uids[i:i + 500]),
                CachedMessage.uidvalidity == uidvalidity if uidvalidity is not None else True,
            )
        ).all()
        for row_id, keywords in rows:
            kws = [k for k in keywords.split() if k != keyword]
            if on:
                kws.append(keyword)
            session.execute(
                update(CachedMessage).where(CachedMessage.id == row_id)
                .values(keywords=" ".join(kws)).execution_options(synchronize_session=False)
            )
    session.commit()


def set_flags_bulk(
    session: Session, account_id: int, folder: str, uids: list[str],
    *, seen: bool | None = None, flagged: bool | None = None, uidvalidity: int | None = None,
) -> None:
    """Setzt seen/flagged für viele Cache-Zeilen in EINEM UPDATE je Chunk.

    Gechunkt (<=500), weil SQLite die Anzahl Variablen je Query begrenzt (~999)."""
    vals: dict = {}
    if seen is not None:
        vals["seen"] = seen
        # Nutzer-Entscheidung → kurzzeitig gegen Sync-Überschreibung sperren.
        vals["seen_sticky"] = True
        vals["seen_sticky_at"] = dt.datetime.now(dt.timezone.utc)
    if flagged is not None:
        vals["flagged"] = flagged
    uids = [u for u in uids if u]
    if not vals or not uids:
        return
    # Ungelesen-Zähler-Delta bestimmen, BEVOR das UPDATE laeuft: nur Zeilen zählen,
    # die tatsächlich von/zu "ungelesen" wechseln (gechunkt wie das UPDATE).
    if seen is not None:
        changed = 0
        for i in range(0, len(uids), 500):
            chunk = uids[i:i + 500]
            states = session.exec(
                select(CachedMessage.seen).where(
                    CachedMessage.account_id == account_id,
                    CachedMessage.folder == folder,
                    CachedMessage.uid.in_(chunk),
                    CachedMessage.uidvalidity == uidvalidity if uidvalidity is not None else True,
                )
            ).all()
            changed += sum(1 for s in states if bool(s) != bool(seen))
        if changed:
            _adjust_cached_unseen(session, account_id, folder, -changed if seen else changed)
    for i in range(0, len(uids), 500):
        chunk = uids[i:i + 500]
        session.execute(
            update(CachedMessage)
            .where(
                CachedMessage.account_id == account_id,
                CachedMessage.folder == folder,
                CachedMessage.uid.in_(chunk),
                CachedMessage.uidvalidity == uidvalidity if uidvalidity is not None else True,
            )
            .values(**vals)
        )
    # Gmail & Co.: Kopien derselben Mails in weiteren Ordnern (Label-Ordner) über die
    # Message-ID mitziehen — sonst bleiben sie ungelesen und der Zähler stimmt nicht.
    if seen is not None:
        _propagate_seen_by_message(session, account_id, folder, uids, seen, uidvalidity=uidvalidity)
    session.commit()


def _propagate_seen_by_message(
    session: Session, account_id: int, src_folder: str, uids: list[str], seen: bool, *, uidvalidity: int | None = None,
) -> None:
    """Zieht den seen-Status auf alle KOPIEN (gleiche Message-ID) in ANDEREN Ordnern
    des Kontos mit — für Gmail-Label-Ordner ("Alle Nachrichten" usw.). Ohne Commit;
    der Aufrufer committet."""
    mids: set[str] = set()
    for i in range(0, len(uids), 500):
        chunk = uids[i:i + 500]
        rows = session.exec(
            select(CachedMessage.message_id).where(
                CachedMessage.account_id == account_id,
                CachedMessage.folder == src_folder,
                CachedMessage.uid.in_(chunk),
                CachedMessage.uidvalidity == uidvalidity if uidvalidity is not None else True,
            )
        ).all()
        mids.update(m for m in rows if m)
    if not mids:
        return
    mid_list = list(mids)
    for i in range(0, len(mid_list), 500):
        chunk = mid_list[i:i + 500]
        twins = session.exec(
            select(CachedMessage).where(
                CachedMessage.account_id == account_id,
                CachedMessage.message_id.in_(chunk),
                CachedMessage.folder != src_folder,
            )
        ).all()
        for t in twins:
            _set_row_seen(session, account_id, t, seen)


def remove_uids(session: Session, account_id: int, folder: str, uids: list[str], *, uidvalidity: int | None = None) -> None:
    """Entfernt ausschließlich Cache-Zeilen der angeforderten Generation."""
    for i in range(0, len(uids), 500):
        session.execute(delete(CachedMessage).where(
            CachedMessage.account_id == account_id, CachedMessage.folder == folder,
            CachedMessage.uid.in_(uids[i:i + 500]),
            CachedMessage.uidvalidity == uidvalidity if uidvalidity is not None else True,
        ).execution_options(synchronize_session=False))
    session.commit()


@timing.measured("cache_hide")
def hide_uids(session: Session, account_id: int, folder: str, uids: list[str], *, uidvalidity: int | None = None) -> None:
    """Generationsgebundene Tombstones: ein später Sync darf gelöschte Mails nicht wiederbeleben."""
    for i in range(0, len(uids), 500):
        session.execute(update(CachedMessage).where(
            CachedMessage.account_id == account_id, CachedMessage.folder == folder,
            CachedMessage.uid.in_(uids[i:i + 500]),
            CachedMessage.uidvalidity == uidvalidity if uidvalidity is not None else True,
        ).values(hidden=True, hidden_at=dt.datetime.now(dt.timezone.utc))
          .execution_options(synchronize_session=False))
    session.commit()


# Eine Sperre je (account_id, folder), damit NIE zwei Syncs denselben Ordner
# gleichzeitig abgleichen. Vorher konnten Scheduler und ein interaktiver
# messages()-Aufruf (oder Web-Tab + App) parallel laufen: beide lasen denselben
# Cache-Stand, bestimmten unabhaengig dieselben "neuen" UIDs und legten dieselbe
# Mail DOPPELT an (kein UNIQUE-Constraint, kein Upsert). Der IMAP-Verbindungspool
# (3+2 je Konto) macht diese Parallelitaet real. Verschiedene Ordner/Konten
# blockieren sich NICHT gegenseitig (eigener Lock je Schluessel). sync_folder ruft
# sich nicht selbst auf -> ein einfacher Lock genuegt (keine Reentranz noetig).
_FOLDER_LOCKS: dict[tuple[int, str], threading.Lock] = {}
_FOLDER_LOCKS_GUARD = threading.Lock()


def _folder_lock(account_id: int, folder: str) -> threading.Lock:
    key = (account_id, folder)
    with _FOLDER_LOCKS_GUARD:
        lock = _FOLDER_LOCKS.get(key)
        if lock is None:
            lock = _FOLDER_LOCKS[key] = threading.Lock()
        return lock


@timing.measured("sync_total")
def sync_folder(
    session: Session, account: MailAccount, password: str, folder: str,
    cap: int = _SYNC_CAP, *, store_bodies: bool = False, lock_timeout: float | None = None, op: str = "sync",
    flags: bool = True,
) -> dict:
    """Gleicht den Cache eines Ordners mit dem Server ab (Delta-Sync).

    ``flags=False`` (IDLE-Schnelldurchlauf): nur neue/verschwundene Mails, kein
    Flag-Abgleich. Dabei werden weder CONDSTORE-Stand noch ``last_sync``
    vorgerueckt - die normale Runde holt Statusaenderungen sonst nie nach.

    Serialisiert ueber eine Sperre je (Konto, Ordner) gegen parallele Doppel-Syncs
    desselben Ordners (sonst Duplikate im Cache, siehe _folder_lock). Die eigentliche
    Arbeit steckt in ``_sync_folder_unlocked``.

    Standard: nur Kopfzeilen/Flags/BODYSTRUCTURE, keine Anhang-Payloads.
    ``store_bodies=True`` ist ein expliziter Vollabruf für interne Werkzeuge;
    normale Listen, Erstbefüllung und Hintergrund-Sync verwenden ihn nicht."""
    if account.id is None:
        # Ohne Konto-id gibt es keinen sinnvollen Sperr-Schluessel (und keinen Cache
        # zum Schuetzen) -> direkt durchreichen.
        return _sync_folder_unlocked(
            session, account, password, folder, cap,
            store_bodies=store_bodies, lock_timeout=lock_timeout, op=op, flags=flags,
        )
    started = time.monotonic()
    budget = max(0.0, lock_timeout if lock_timeout is not None else imap_mod._LOCK_TIMEOUT)
    lock = _folder_lock(account.id, folder)
    with timing.phase("folder_lock_wait"):
        if not lock.acquire(timeout=0.0 if op == "sync-ui" else budget):
            raise imap_mod.ImapBusyError()
    try:
        waited = time.monotonic() - started
        result = _sync_folder_unlocked(
            session, account, password, folder, cap,
            store_bodies=store_bodies, lock_timeout=max(0.0, budget - waited), op=op, flags=flags,
        )
        if "ms" in result:
            result["ms"]["ordnersperre"] = int(waited * 1000)
            result["ms"]["gesamt"] += int(waited * 1000)
            result["ms"]["warten"] += int(waited * 1000)
        return result
    finally:
        lock.release()


def _sync_folder_unlocked(
    session: Session, account: MailAccount, password: str, folder: str,
    cap: int = _SYNC_CAP, *, store_bodies: bool = False, lock_timeout: float | None = None, op: str = "sync",
    flags: bool = True,
) -> dict:
    """Kernlogik von sync_folder. NUR unter der (Konto, Ordner)-Sperre aufrufen."""
    fetch_uids: list[str] = []
    generation_reset = False
    _t0 = time.monotonic()
    with _mailbox(account, password, folder=folder,
                  lock_timeout=lock_timeout, op=op) as box:
        _t_lock = time.monotonic()
        # SOFORT auslesen: imaplib verwirft die ungetaggte SELECT-Antwort, sobald
        # das naechste Kommando laeuft (gleich darunter das STATUS).
        _neuer_modseq = imap_mod.read_modseq(box)
        _t_status = time.monotonic()
        try:
            with timing.phase("folder_status"):
                st = box.folder.status(folder, ["UIDVALIDITY", "MESSAGES", "UNSEEN"])
        except Exception:  # noqa: BLE001
            st = None
        _status_s = time.monotonic() - _t_status

        fs = session.exec(
            select(FolderSync).where(FolderSync.account_id == account.id, FolderSync.folder == folder)
        ).first()
        # STATUS gescheitert (seit 1.99.1): NICHT als "Ordner leer" werten. Mit dem
        # letzten bekannten Stand weiterarbeiten, nichts davon ueberschreiben und
        # nicht prunen. Ohne bekannten Stand lieber diesen Lauf abbrechen.
        status_ok = st is not None
        if not status_ok:
            if fs is None or not fs.uidvalidity:
                raise RuntimeError("STATUS fehlgeschlagen, kein bekannter Ordnerstand")
            uidvalidity, total, unseen = fs.uidvalidity, fs.total, fs.unseen
        else:
            uidvalidity = int(st.get("UIDVALIDITY", 0) or 0)
            total = int(st.get("MESSAGES", 0) or 0)
            unseen = int(st.get("UNSEEN", 0) or 0)

        cached_rows = session.exec(
            select(CachedMessage).options(defer(CachedMessage.detail_json)).where(
                CachedMessage.account_id == account.id, CachedMessage.folder == folder)
        ).all()

        # UIDs gelten NUR innerhalb ihrer Generation. Auch Altbestand mit 0
        # muss einmal neu geladen werden: seine bisherige Zuordnung ist unbewiesen.
        if uidvalidity and any(r.uidvalidity != uidvalidity for r in cached_rows):
            generation_reset = True
            cached_rows = []
            if fs is not None:
                fs.highest_modseq = 0
                fs.last_sync = None
            _flag_full_at.pop((account.id or 0, folder), None)
            _flag_cost.pop((account.id or 0, folder), None)
        if fs is not None and uidvalidity and fs.uidvalidity != uidvalidity:
            fs.highest_modseq = 0
            fs.last_sync = None

        cached_by_uid = {r.uid: r for r in cached_rows}
        cached_mids = {r.message_id for r in cached_rows if r.message_id}
        _t_suche = time.monotonic()
        with timing.phase("uid_search"):
            server_uids = list(box.uids())            # aufsteigend (alt → neu)
        _suche_s = time.monotonic() - _t_suche
        server_set = set(server_uids)

        # Zuverlässigkeit der Server-Antwort prüfen: Liefert die UID-Suche DEUTLICH
        # weniger UIDs, als der Server selbst als MESSAGES meldet, ist diese Sicht
        # kaputt/partiell (web.de-Cluster liefert je Verbindung eine andere Teilmenge).
        # Dann NICHT prunen — sonst würden gültige Mails fälschlich als „verschwunden"
        # gewertet und die Liste flackerte. So wächst der Cache nur zur Vereinigung
        # aller je gesehenen Teilmengen und schrumpft nie durch einen schlechten Sync.
        reliable = status_ok and (total <= 0 or len(server_set) >= total * 0.5)

        # Verschwundene NICHT sofort löschen — erst nach _MISS_LIMIT Syncs in Folge
        # ohne Treffer (Härtung gegen flatternde Server). Wieder aufgetauchte Mails
        # setzen den Zähler zurück.
        _jetzt = dt.datetime.now(dt.timezone.utc)
        for uid, row in list(cached_by_uid.items()):
            if uid in server_set:
                if row.miss_count:
                    row.miss_count = 0
                    session.add(row)
                # Der Server listet die Mail weiterhin und der Tombstone ist
                # abgelaufen: die Loeschung ist offensichtlich nicht durchgegangen.
                # Dann gehoert die Mail zurueck in die Liste - sonst bliebe sie
                # fuer immer unsichtbar (uid 2445, 03.09.2026).
                if row.hidden and reliable and not _tombstone_aktiv(row, _jetzt):
                    row.hidden = False
                    row.hidden_at = None
                    session.add(row)
            elif reliable:
                row.miss_count = (row.miss_count or 0) + 1
                if row.miss_count >= _MISS_LIMIT:
                    session.delete(row)
                    del cached_by_uid[uid]
                    if row.message_id:
                        cached_mids.discard(row.message_id)
                else:
                    session.add(row)
            # unzuverlässige Sicht → Mail unangetastet lassen (kein miss_count-Hochzählen).

        # Neue Köpfe holen (neueste zuerst, gedeckelt).
        new_uids = [u for u in server_uids if u not in cached_by_uid]
        fetch_uids = new_uids[-cap:] if cap else new_uids
        _t_neu = time.monotonic()
        if fetch_uids:
            # WICHTIG: KEINE Zwischen-Commits. Alle neuen Köpfe werden nur in der
            # Session vorgemerkt und erst am Ende in EINEM Commit sichtbar → Leser
            # sehen nie einen halb aufgebauten Ordner.
            pending_uids = fetch_uids
            fetch_uids = []
            incoming = (box.fetch(AND(uid=",".join(pending_uids)), uid_list=pending_uids, mark_seen=False, bulk=50)
                        if store_bodies else imap_mod.fetch_headers(box, pending_uids, reverse=True, deadline_s=2.0))
            for msg in incoming:
                if not msg.uid:
                    continue
                fetch_uids.append(msg.uid)
                th = thread_headers(msg)
                # Dublette über UIDVALIDITY-/Knoten-Wechsel hinweg vermeiden: gleiche
                # Message-ID schon im Cache (unter anderer UID) → nicht doppelt anlegen.
                mid = th["message_id"]
                # Nicht über Message-ID deduplizieren: die IMAP-UID identifiziert
                # diese Kopie; verschiedene UIDs können gleiche Header haben.
                row = CachedMessage(
                    account_id=account.id, folder=folder, uid=msg.uid,
                    uidvalidity=uidvalidity,
                    subject=msg.subject or "", from_addr=msg.from_ or "", date_str=msg.date_str or "",
                    sort_date=_to_utc_naive(msg.date), seen=SEEN in msg.flags, flagged=FLAGGED in msg.flags,
                    snippet=_snippet(msg.text or "", msg.html or ""), has_attachments=imap_mod.has_attachments(msg),
                    message_id=mid, in_reply_to=th["in_reply_to"], refs=th["references"],
                    keywords=" ".join(keywords_of(msg)),
                )
                # Nur im expliziten Vollabruf-Modus einen vollständigen Body speichern.
                # Header-only darf niemals als vollständiges Detail im Cache landen.
                if store_bodies:
                    try:
                        detail = json.dumps({**_detail_dict(msg, account), "uidvalidity": uidvalidity, "folder": folder}, ensure_ascii=False)
                        if len(detail) <= _DETAIL_CACHE_MAX:
                            row.detail_json = detail
                    except (TypeError, ValueError):
                        pass  # nicht serialisierbar -> Body wird beim Öffnen live geholt
                session.add(row)
                if mid:
                    cached_mids.add(mid)

        _neu_s = time.monotonic() - _t_neu

        # Flags der neuesten gecachten Mails abgleichen — TEUERSTER Teil (Header-
        # Fetch vieler Mails). Gedrosselt: nur, wenn der letzte Sync länger als
        # _FLAG_REFRESH_SECS her ist. Neue/gelöschte Mails oben laufen immer.
        # flags=False (IDLE): ganz auslassen, siehe sync_folder.
        now = dt.datetime.now(dt.timezone.utc)
        prev_sync = _as_utc(fs.last_sync) if fs else None
        _intervall = _flag_intervall(account.id or 0, folder)
        do_flags = flags and (prev_sync is None or (now - prev_sync).total_seconds() >= _intervall)
        # Flags NUR von einer VERTRAUENSWÜRDIGEN Server-Sicht übernehmen. Bei einer
        # kaputten/partiellen Antwort (web.de-Cluster) NICHT anfassen — sonst würde
        # eine echte ungelesene Mail fälschlich als gelesen (oder umgekehrt) markiert
        # und wäre in der Liste nicht mehr als ungelesen erkennbar.
        _t_flags = time.monotonic()
        _flag_n = 0
        _flag_weg = "voll"

        # Der schnelle Weg (CONDSTORE, RFC 7162): der Server sagt uns, WAS sich seit
        # unserem letzten Stand geaendert hat, statt dass wir die Flags aller Mails
        # neu holen. Bei 112 Mails waren das 14,5 s pro Sync - fast immer fuer
        # nichts, weil sich Flags selten aendern. Genau so arbeitet Thunderbird.
        # Schlaegt irgendetwas fehl, faellt der Code auf den vollen Abgleich zurueck.
        if flags and reliable and _neuer_modseq and fs and fs.highest_modseq and _neuer_modseq >= fs.highest_modseq:
            geaendert = imap_mod.flags_changed_since(box, fs.highest_modseq)
            if geaendert is not None:
                _flag_weg = "condstore"
                _flag_n = len(geaendert)
                for uid, flags in geaendert.items():
                    row = cached_by_uid.get(uid)
                    if not row:
                        continue
                    if not _sticky_aktiv(row, now):
                        row.seen = SEEN in flags
                    row.flagged = FLAGGED in flags
                    session.add(row)
                # Erledigt - der teure Weg entfaellt. AUSSER er ist periodisch
                # faellig: CONDSTORE kann nur nach vorne schauen und wuerde
                # bestehende Abweichungen sonst fuer immer stehen lassen.
                do_flags = _voller_abgleich_faellig(account.id or 0, folder)
                if do_flags:
                    _flag_weg = "condstore+voll"

        # GANZER Ordner per SEARCH - zwei winzige Kommandos statt Kopfzeilen fuer
        # jede Mail. Der Kopfzeilen-Abgleich darunter deckt nur die neuesten
        # _FLAG_WINDOW (120) ab; bei einem Postfach mit 964 Mails wurden die
        # Flags aelterer Mails nach dem ersten Einlesen nie wieder aufgefrischt
        # (web.de, 03.09.2026: Server meldete 53 ungelesen, der Cache kannte 8).
        _flag_such_n = None
        if _FLAG_SEARCH_ENABLED and do_flags and reliable:
            mengen = imap_mod.flag_mengen(box)
            if mengen is not None:
                ungelesen_uids, markiert_uids = mengen
                _flag_such_n = len(ungelesen_uids)
                # Plausibilitaet gegen die STATUS-Zahl desselben Ordners. Ohne das
                # waere eine leere/abgeschnittene SEARCH-Antwort nicht von
                # "nichts ungelesen" zu unterscheiden - und wuerde den ganzen
                # Ordner still auf gelesen setzen. Lieber gar nichts anfassen.
                if _flag_such_n == unseen:
                    for uid, row in cached_by_uid.items():
                        if not _sticky_aktiv(row, now):
                            row.seen = uid not in ungelesen_uids
                        row.flagged = uid in markiert_uids
                        session.add(row)
                else:
                    logger.info(
                        "SEARCH-Flags verworfen, passen nicht zum Ordner-Status "
                        "(account_id=%s, folder=%s, search=%s, status=%s)",
                        account.id, folder, _flag_such_n, unseen,
                    )

        # Kopfzeilen der neuesten Mails: liefert zusaetzlich Schlagworte und traegt
        # bei Altbestand die Thread-Kopfzeilen nach - das kann SEARCH nicht.
        if do_flags and reliable:
            recent = [u for u in server_uids[-_FLAG_WINDOW:] if u in cached_by_uid]
            _flag_n = len(recent)
            if recent:
                for msg in box.fetch(AND(uid=",".join(recent)), uid_list=recent, mark_seen=False, headers_only=True, bulk=100):
                    row = cached_by_uid.get(msg.uid or "")
                    if row:
                        # Vom Nutzer selbst gesetzten Gelesen-Status NICHT überschreiben.
                        if not _sticky_aktiv(row, now):
                            row.seen = SEEN in msg.flags
                        row.flagged = FLAGGED in msg.flags
                        row.keywords = " ".join(keywords_of(msg))
                        # Altbestand ohne Thread-Header (vor dem Update gecacht) einmalig
                        # nachtragen — headers_only liefert Message-ID/References mit.
                        if not row.message_id:
                            th = thread_headers(msg)
                            row.message_id = th["message_id"]
                            row.in_reply_to = th["in_reply_to"]
                            row.refs = th["references"]
                        session.add(row)

        _t_flags_ende = time.monotonic()
        if do_flags and reliable:
            _flag_full_at[(account.id or 0, folder)] = _t_flags_ende
        if do_flags and reliable and _flag_n:
            _flag_cost[(account.id or 0, folder)] = _t_flags_ende - _t_flags
        if _flag_weg == "condstore":   # NUR der reine CONDSTORE-Lauf
            # Der billige Weg kostet fast nichts - die Drosselung darf ihn nicht
            # ausbremsen, sonst veralten Flags ohne Grund.
            _flag_cost.pop((account.id or 0, folder), None)
        if not fs:
            fs = FolderSync(account_id=account.id, folder=folder)
        # Ohne Flag-Abgleich (IDLE) den CONDSTORE-Stand NICHT vorruecken: sonst
        # fragt die naechste normale Runde erst ab dem neuen Stand und verpasst
        # Statusaenderungen dazwischen. last_sync ebenso nicht - er steuert, wann
        # der Flag-Abgleich wieder faellig ist; haeufige IDLE-Laeufe wuerden ihn
        # sonst endlos aufschieben. (Ein noch nie gesetzter Wert wird gesetzt:
        # has_cache/"leerer Ordner" haengen daran.)
        if _neuer_modseq and flags:
            fs.highest_modseq = _neuer_modseq
        if status_ok:
            if uidvalidity:
                fs.uidvalidity = uidvalidity
            fs.total = total
            fs.unseen = unseen
        if flags or fs.last_sync is None:
            fs.last_sync = now
        session.add(fs)

    _t_db = time.monotonic()
    if generation_reset:
        # SQLAlchemy flusht INSERTs vor ORM-DELETEs. Mit dem produktiven UNIQUE-
        # Index würde dieselbe UID der neuen Generation deshalb kollidieren.
        # Erst JETZT (nach IMAP) alte Generationen per SQL entfernen, ohne einen
        # vorzeitigen Autoflush neuer Zeilen. DELETE + INSERT bleiben eine Transaktion.
        with session.no_autoflush:
            session.execute(delete(CachedMessage).where(
                CachedMessage.account_id == account.id, CachedMessage.folder == folder,
                CachedMessage.uidvalidity != uidvalidity,
            ).execution_options(synchronize_session="fetch"))
    # Commit ERST NACH dem Verlassen des _mailbox-Blocks → der (kontospezifische) IMAP-
    # Lock wird nicht mehr während eines evtl. langsamen SQLite-Writes gehalten (kürzere
    # Sperre für parallele Nutzeraktionen auf demselben Konto).
    session.commit()
    # Eine Zeile je Sync im Log: ohne die war bei "Gmail laedt lange" nicht zu
    # unterscheiden, ob die Zeit im Warten auf die Verbindung, im IMAP-Abruf oder
    # in der Datenbank steckt. Sichtbar via `docker logs`.
    _ende = time.monotonic()
    logger.info(
        "Sync fertig (account_id=%s, folder=%s): %d Mails im Ordner, %d neu geholt, "
        "%d Flags geprueft | warten %.1fs, IMAP %.1fs (davon Flags %.1fs), gesamt %.1fs",
        account.id, folder, total, len(fetch_uids), _flag_n,
        _t_lock - _t0, _t_db - _t_lock, _t_flags_ende - _t_flags, _ende - _t0,
    )
    return {
        "total": total, "unseen": unseen, "new": len(fetch_uids), "ok": True,
        # Fuer das Vorladen der Volltexte (prefetch_new) - welche Mails neu sind.
        "new_uids": list(fetch_uids),
        # Zeiten in Millisekunden mitliefern: ohne Zugriff auf die Container-Logs
        # ist sonst nicht zu sehen, WO die Zeit steckt. Klein und harmlos.
        "ms": {
            "gesamt": int((_ende - _t0) * 1000),
            "warten": int((_t_lock - _t0) * 1000),
            "imap": int((_t_db - _t_lock) * 1000),
            "flags": int((_t_flags_ende - _t_flags) * 1000),
            "flags_geprueft": _flag_n, "flags_suche": _flag_such_n,
            "flags_intervall_s": int(_intervall),
            "flags_weg": _flag_weg if flags else "aus",
            # Einzelschritte (seit 1.97.2), damit "wo steckt die Zeit" ohne
            # Container-Logs beantwortbar ist.
            "status": int(_status_s * 1000),
            "uid_suche": int(_suche_s * 1000),
            "neue_koepfe": int(_neu_s * 1000),
        },
    }
