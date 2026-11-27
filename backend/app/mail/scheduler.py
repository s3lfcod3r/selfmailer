"""Hintergrund-Sync: hält den lokalen Cache dauerhaft WARM.

Idee: Ein Daemon-Thread synct in Intervallen je Konto den INBOX (neue Köpfe,
gelöschte raus, Flags) und die Ordnerzähler in die DB. Dadurch kommt die WebUI
immer SOFORT aus dem Cache und muss nie auf einen langsamen IMAP-Provider warten.

Bewusst SYNCHRON in einem eigenen Thread (passt zu imap_tools/SQLite). Je Konto
eine eigene kurze Session; ein defektes/langsames Konto kippt den Lauf nie. Per
Env steuerbar:
  SELFMAILER_SYNC_DISABLE=1        -> aus
  SELFMAILER_SYNC_INTERVAL=120     -> Sekunden zwischen den Mail-Laeufen (Default 120)
  SELFMAILER_DAV_SYNC_INTERVAL=120 -> Kalender/Adressbuch getrennt + häufiger (Default 120)

Kalender/Adressbücher (DAV) werden bewusst in einem EIGENEN, kürzeren Takt
abgeglichen als die IMAP-Postfächer: ein Termin aus Google soll schneller
auftauchen, ohne dafür jeden IMAP-Provider öfter pollen zu müssen.
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from .counts_control import counts_gate
from datetime import date, datetime, timezone

from sqlmodel import Session, select
from sqlalchemy import update

from ..core.crypto import decrypt, open_json
from ..core.db import engine
from ..events import bus
from ..models import DavAccount, FolderNotify, MailAccount, MailRule, ScheduledMail, User
from . import cache as cache_mod
from . import idle_watch
from . import imap as imap_mod
from . import push as push_mod
from . import scan as scan_mod
from . import security as security_mod
from . import smtp as smtp_mod
from . import vacation as vacation_mod

logger = logging.getLogger(__name__)

_INTERVAL = max(60, int(os.getenv("SELFMAILER_SYNC_INTERVAL", "120") or 120))
# DAV (Kalender/Kontakte) läuft getrennt + häufiger; min 30s als Schutz vor
# übermäßigen Google-API-Calls.
_DAV_INTERVAL = max(30, int(os.getenv("SELFMAILER_DAV_SYNC_INTERVAL", "120") or 120))
_TICK = min(_INTERVAL, _DAV_INTERVAL)   # Basis-Takt des Loops (kleinstes Intervall)
_WARM_FOLDERS = ["INBOX"]          # Ordner, deren NACHRICHTEN warmgehalten werden
# Der Block-Sweep ueber die ZUSATZordner laeuft nicht mehr bei jedem Durchlauf.
# Am 02.09.2026 an einem Gmail-Konto gemessen (ueber /mail/pool-status): dieses
# Konto war durchgehend belegt, und zwar nicht vom Sync, sondern von
# apply_rules und sweep_block_folders. Kein Wunder - der Sweep holt je Ordner
# bis zu 500 Kopfzeilen, und allein der Verbindungsaufbau kostet dort 8-10 s.
# Folge: 25 Sync-Versuche in Folge liefen in den Lock-Timeout, neue Mails kamen
# nicht an, Loeschen meldete "fehlgeschlagen".
#
# apply_rules (nur Posteingang) bleibt bei JEDEM Durchlauf - das ist der Teil,
# der geblockten Spam abfaengt, BEVOR er gepusht wird. Der Sweep raeumt dagegen
# Spam- und ueberwachte Ordner nach, was ein paar Minuten Zeit hat.
_SWEEP_MIN_SECS = max(60, int(os.getenv("SELFMAILER_SWEEP_INTERVAL", "900") or 900))
# Spam-/Papierkorb-Aufraeumen: "loesche, was aelter als N TAGE ist" muss nicht
# alle zwei Minuten laufen - einmal pro Stunde reicht voellig, und die Auswahl
# steht ohnehin nur in Tagen zur Verfuegung. Ueber /mail/pool-status gesehen:
# "_purge_folder seit 6.5s", waehrend der Sync des Nutzers davor wartete.
_PURGE_MIN_SECS = max(300, int(os.getenv("SELFMAILER_PURGE_INTERVAL", "3600") or 3600))
_last_sweep: dict[int, float] = {}
_last_purge: dict[int, float] = {}


def _purge_faellig(account_id: int) -> bool:
    """Aufraeumen nach Tagen - stuendlich genuegt (siehe _PURGE_MIN_SECS)."""
    letzter = _last_purge.get(account_id)
    if letzter is not None and (time.monotonic() - letzter) < _PURGE_MIN_SECS:
        return False
    _last_purge[account_id] = time.monotonic()
    return True


def _sweep_faellig(account_id: int) -> bool:
    # KEIN 0.0 als Startwert: time.monotonic() zaehlt je nach System ab dem Start
    # und ist auf einem frisch gebooteten Host klein - "jetzt minus 0" waere dann
    # kleiner als das Intervall, und der erste Sweep liefe nie. Genau das hat die
    # CI aufgedeckt (dort laeuft der Container seit Sekunden), waehrend es lokal
    # auf einem seit Tagen laufenden Rechner unauffaellig blieb.
    letzter = _last_sweep.get(account_id)
    if letzter is not None and (time.monotonic() - letzter) < _SWEEP_MIN_SECS:
        return False
    _last_sweep[account_id] = time.monotonic()
    return True
_STARTUP_DELAY = 15.0              # nicht direkt beim Boot loslegen
_BACKUP_HOUR = 3                   # nächtliches DB-Backup ab 03:00 UTC (Befund 21)

# Konten pro Tick PARALLEL warmhalten (statt seriell) — ein langsames/hängendes Konto
# (z. B. gedrosseltes Gmail, das mehrere 15s-Timeouts kassiert) blockierte sonst Push +
# Cache-Frische für ALLE anderen Konten. Jedes _sync_account nutzt eigene DB-Session +
# eigenen (kontospezifischen) IMAP-Lock → keine geteilten Ressourcen zwischen den Threads.
_SYNC_WORKERS = max(1, int(os.getenv("SELFMAILER_SYNC_WORKERS", "4") or 4))
_SYNC_POOL = ThreadPoolExecutor(max_workers=_SYNC_WORKERS, thread_name_prefix="mail-sync")

_started = False
_thread: threading.Thread | None = None
_stop = threading.Event()
_last_backup_date: date | None = None   # an welchem Tag zuletzt gesichert wurde


# Eine Sperre je Konto fuer "Regeln + Posteingang" und fuer die Push-Pruefung.
# Seit 1.97.2 gibt es zwei Ausloeser: die normale Runde und den IDLE-Waechter
# (idle_watch). Ohne Sperre koennten beide gleichzeitig Regeln anwenden (doppeltes
# Verschieben) oder denselben Ungelesen-Sprung zweimal pushen.
_KONTO_SPERREN: dict[int, threading.Lock] = {}
_KONTO_SPERREN_LOCK = threading.Lock()


def _konto_sperre(account_id: int) -> threading.Lock:
    with _KONTO_SPERREN_LOCK:
        sperre = _KONTO_SPERREN.get(account_id)
        if sperre is None:
            sperre = _KONTO_SPERREN[account_id] = threading.Lock()
        return sperre


def _regeln_und_benachrichtigung(acc: MailAccount) -> tuple[list[MailRule], list[str]]:
    """Aktive Filterregeln und die fuer Push ausgewaehlten Ordner des Kontos."""
    with Session(engine) as s:
        rules = list(
            s.exec(
                select(MailRule)
                .where(MailRule.account_id == acc.id, MailRule.enabled == True)  # noqa: E712
                .order_by(MailRule.position, MailRule.id)
            ).all()
        )
        # Für Push ausgewählte Ordner: genau diese lösen sonst eine
        # Benachrichtigung aus, wenn dort eine geblockte Mail liegt.
        notify_folders = [
            r.folder for r in s.exec(
                select(FolderNotify).where(FolderNotify.account_id == acc.id)
            ).all()
        ]
    # Einstellungen -> Sicherheit: Sperren der anderen Konten mit anwenden (1.97.3).
    try:
        rules = rules + security_mod.global_block_rules(acc, rules)
    except Exception:  # noqa: BLE001 - ohne globale Sperren weiter wie bisher
        logger.info("Globale Sperren nicht geladen (account_id=%s)", acc.id, exc_info=True)
    return rules, notify_folders


def _warm_sync(acc: MailAccount, pw: str, op: str, *, flags: bool = True) -> dict | None:
    """Posteingang abgleichen; bei neuen Mails offene Clients auffrischen lassen.

    Liefert das Ergebnis des INBOX-Syncs (oder None bei Fehler)."""
    inbox: dict | None = None
    for folder in _WARM_FOLDERS:
        if _stop.is_set():
            return inbox
        try:
            with Session(engine) as s:
                res = cache_mod.sync_folder(s, acc, pw, folder, op=op, flags=flags)
            if folder == "INBOX":
                res = _neue_pruefen(acc, pw, res)
                inbox = res
            if int(res.get("new", 0) or 0) > 0:
                bus.publish(acc.user_id, {"type": "mail", "account_id": acc.id, "folder": folder})
        except Exception:  # noqa: BLE001 - ein Ordner/Konto darf den Lauf nie kippen
            logger.warning(
                "Hintergrund-Sync fehlgeschlagen (account_id=%s, folder=%s)", acc.id, folder, exc_info=True
            )
    return inbox


def _neue_pruefen(acc: MailAccount, pw: str, res: dict) -> dict:
    """Spam- & Virenschutz (1.97.3): neue Posteingangs-Mails pruefen, BEVOR Liste
    und Push sie sehen. Verdaechtiges wandert in den Spam-Ordner und aus dem Cache;
    das Ergebnis wird so angepasst, als waere die Mail nie angekommen."""
    uids = list(res.get("new_uids") or [])
    if not uids or acc.user_id is None:
        return res
    try:
        flags = security_mod.user_flags(acc.user_id)
        streng = getattr(acc, "strict_mode", "off") or "off"
        if not (flags.get("sec_virus_scan") or flags.get("sec_spam_filter") or streng != "off"):
            return res
        erg = scan_mod.inspect_new(acc, pw, "INBOX", uids,
                                   virus=bool(flags.get("sec_virus_scan")), spam=bool(flags.get("sec_spam_filter")),
                                   strict_mode=streng)
    except Exception:  # noqa: BLE001 - Pruefung darf Sync/Push nie aufhalten
        logger.warning("Spam-/Virenpruefung fehlgeschlagen (account_id=%s)", acc.id, exc_info=True)
        return res
    weg = set(erg.get("moved") or [])
    if not weg:
        return res
    logger.info("Spam-/Virenschutz: %d Mail(s) aussortiert (account_id=%s, Virus=%s, Spam=%s, Unbekannt=%s)",
                len(weg), acc.id, erg.get("virus"), erg.get("spam"), erg.get("unknown", 0))
    try:
        with Session(engine) as s:
            cache_mod.remove_uids(s, acc.id or 0, "INBOX", sorted(weg))
    except Exception:  # noqa: BLE001 - der naechste Abgleich raeumt notfalls auf
        logger.info("Cache-Bereinigung nach Pruefung fehlgeschlagen (account_id=%s)", acc.id, exc_info=True)
    rest = [u for u in uids if u not in weg]
    return {**res, "new_uids": rest, "new": len(rest),
            "unseen": max(0, int(res.get("unseen", 0) or 0) - int(erg.get("moved_unseen", 0) or 0))}


def _vorladen(acc: MailAccount, pw: str, res: dict | None) -> None:
    """Volltexte der eben entdeckten Posteingangs-Mails vorladen (nie fatal)."""
    uids = (res or {}).get("new_uids") or []
    if not uids or _stop.is_set():
        return
    try:
        with Session(engine) as s:
            cache_mod.prefetch_new(s, acc, pw, "INBOX", uids)
    except Exception:  # noqa: BLE001 - Vorladen ist reine Beschleunigung
        logger.info("Vorladen fehlgeschlagen (account_id=%s)", acc.id, exc_info=True)


def _push_check(acc: MailAccount, counts: list[dict]) -> None:
    """Push bei neuer Mail: je ausgewähltem Ordner die Ungelesen-Zahl mit der
    zuletzt gemeldeten vergleichen. Erster Lauf (Basis -1) setzt nur die Basis.
    Ordner, die in ``counts`` fehlen, bleiben unangetastet."""
    try:
        with _konto_sperre(acc.id or 0), Session(engine) as s:
            rows = list(s.exec(select(FolderNotify).where(FolderNotify.account_id == acc.id)).all())
            if not rows:
                return
            # Ordner mit gescheitertem STATUS zaehlen nicht (unbekannt != 0).
            by_name = {str(c.get("name", "")): int(c.get("unseen", 0) or 0) for c in counts if not c.get("failed")}
            changed = False
            decreased = False
            for row in rows:
                unseen = by_name.get(row.folder)
                if unseen is None:
                    continue
                base = row.last_unseen
                if base >= 0 and unseen > base:
                    push_mod.push_new_mail(s, acc, row.folder, unseen - base)
                if base >= 0 and unseen < base:
                    decreased = True   # woanders gelesen → Geräte aufräumen lassen
                if unseen != base:
                    row.last_unseen = unseen
                    s.add(row)
                    changed = True
                    # Live-Sync: offene Clients dieses Users auffrischen lassen.
                    bus.publish(acc.user_id, {"type": "mail", "account_id": acc.id, "folder": row.folder})
            if changed:
                s.commit()
            if decreased:
                # Stiller FCM-Refresh → Handy entfernt erledigte Benachrichtigungen.
                push_mod.push_refresh(s, acc.user_id)
    except Exception:  # noqa: BLE001 - Push darf den Sync nie kippen
        logger.warning("Push-Check fehlgeschlagen (account_id=%s)", acc.id, exc_info=True)


def sync_inbox_now(account_id: int) -> None:
    """Schnelldurchlauf fuer EIN Konto, ausgeloest vom IDLE-Waechter.

    Der Server hat gemeldet, dass sich im Posteingang etwas getan hat. Statt bis
    zur naechsten Runde (bis zu ~2,5 min) zu warten: Regeln, Posteingang, Push
    fuer den Posteingang, dann die neuen Volltexte vorladen. Ordnerzaehler,
    Aufraeumen und Abwesenheitsnotiz bleiben bei der normalen Runde.
    """
    if _stop.is_set():
        return
    with Session(engine) as s:
        acc = s.exec(
            select(MailAccount).join(User, MailAccount.user_id == User.id)
            .where(MailAccount.id == account_id, User.is_active == True)  # noqa: E712
        ).first()
        if acc is not None:
            s.expunge(acc)
    if acc is None:
        return
    try:
        pw = decrypt(acc.secret_enc)
    except Exception:  # noqa: BLE001
        logger.warning("IDLE-Sync uebersprungen: Entschlüsselung fehlgeschlagen (account_id=%s)", acc.id)
        return
    with _konto_sperre(acc.id or 0):
        try:
            rules, _notify = _regeln_und_benachrichtigung(acc)
            if rules and not _stop.is_set():
                # Nur Mails oberhalb der hoechsten gecachten UID pruefen: alles
                # darunter hat schon eine Runde mit Regeln gesehen (Regeln laufen
                # dort immer VOR dem Abgleich). Ohne Cache: wie bisher alles.
                # Am 24.10.2026 gemessen: voller Lauf 4,3 s je neuer Gmail-Mail.
                with Session(engine) as s:
                    hoechste = cache_mod.max_cached_uid(s, acc.id or 0, "INBOX")
                erg = imap_mod.apply_rules(acc, pw, rules, min_uid=None if hoechste is None else hoechste + 1)
                security_mod.record_rule_hits((erg or {}).get("hits"))
        except Exception:  # noqa: BLE001 - Regeln dürfen den Sync nie kippen
            logger.warning("Auto-Regeln (IDLE) fehlgeschlagen (account_id=%s)", acc.id, exc_info=True)
        # Kein Flag-Abgleich: IDLE meldet neue/geloeschte Mails, die Flags der neuen
        # kommen mit ihrer Kopfzeile. Gemessen 1,7 s gespart je Gmail-Durchlauf.
        res = _warm_sync(acc, pw, op="sync-idle", flags=False)
    if res is not None and not _stop.is_set():
        _push_check(acc, [{"name": "INBOX", "unseen": res.get("unseen", 0)}])
    _vorladen(acc, pw, res)


def _sync_account(acc: MailAccount) -> None:
    """Einen Account warmhalten: INBOX-Nachrichten + alle Ordnerzähler."""
    try:
        pw = decrypt(acc.secret_enc)
    except Exception:  # noqa: BLE001 - z. B. Schlüssel-Mismatch -> Konto überspringen
        logger.warning("Sync uebersprungen: Entschlüsselung fehlgeschlagen (account_id=%s)", acc.id, exc_info=True)
        return

    # 0 + 1 unter der Konto-Sperre (siehe _KONTO_SPERREN): Regeln und Posteingang.
    with _konto_sperre(acc.id or 0):
        # 0) Filterregeln automatisch anwenden (löschen/verschieben/markieren), BEVOR
        #    der Cache gefüllt und gepusht wird — so taucht geblockter Spam gar nicht
        #    erst als „neue Mail" auf.
        try:
            rules, notify_folders = _regeln_und_benachrichtigung(acc)
            if rules and not _stop.is_set():
                erg = imap_mod.apply_rules(acc, pw, rules)          # Posteingang: alle Regeltypen
                security_mod.record_rule_hits((erg or {}).get("hits"))
                # Geblockte Absender auch aus Spam + überwachten Ordnern entfernen,
                # BEVOR unten der Push-Check läuft — sonst pingt eine geblockte Mail,
                # die serverseitig in einen anderen Ordner sortiert wurde.
                if not _stop.is_set() and _sweep_faellig(acc.id or 0):
                    erg = imap_mod.sweep_block_folders(acc, pw, rules, notify_folders)
                    security_mod.record_rule_hits((erg or {}).get("hits"))
        except Exception:  # noqa: BLE001 - Regeln dürfen den Sync nie kippen
            logger.warning("Auto-Regeln fehlgeschlagen (account_id=%s)", acc.id, exc_info=True)

        # 1) Nachrichten der wichtigen Ordner (Delta-Sync füllt CachedMessage + Counts).
        #    Kamen NEUE Mails an, sofort ein Live-Sync-Event senden, damit offene
        #    Clients (Web/App) auffrischen — UNABHÄNGIG von Benachrichtigungs-Ordnern.
        #    (Die eigentliche Push-Notification weiter unten bleibt an FolderNotify
        #    gebunden; das hier ist nur das „bitte neu laden" für offene Ansichten.)
        res = _warm_sync(acc, pw, op="sync-hintergrund")
    if _stop.is_set():
        return
    _vorladen(acc, pw, res)

    # Spam/Papierkorb nach Tagen leeren - stuendlich, ausserhalb der Konto-Sperre,
    # damit ein IDLE-Schnelldurchlauf nicht darauf warten muss.
    _purge_dran = _purge_faellig(acc.id or 0)
    if acc.spam_purge_days >= 0 and _purge_dran and not _stop.is_set():
        try:
            imap_mod.purge_spam(acc, pw, acc.spam_purge_days)
        except Exception:  # noqa: BLE001 - Spam-Purge darf den Sync nie kippen
            logger.warning("Spam-Auto-Purge fehlgeschlagen (account_id=%s)", acc.id, exc_info=True)

    if acc.trash_purge_days >= 0 and _purge_dran and not _stop.is_set():
        try:
            imap_mod.purge_trash(acc, pw, acc.trash_purge_days)
        except Exception:  # noqa: BLE001 - Papierkorb-Purge darf den Sync nie kippen
            logger.warning("Papierkorb-Auto-Purge fehlgeschlagen (account_id=%s)", acc.id, exc_info=True)

    # 1b) Abwesenheitsnotiz: neue INBOX-Mails prüfen und ggf. automatisch antworten.
    #     Defensiv (Standard AUS, Schleifenschutz in vacation.py); Fehler kippen nie den Sync.
    if not _stop.is_set():
        try:
            vacation_mod.process_account(acc, pw)
        except Exception:  # noqa: BLE001
            logger.warning("Abwesenheits-Check fehlgeschlagen (account_id=%s)", acc.id, exc_info=True)

    # 2) Ordnerliste + Zähler für die Seitenleiste (CachedFolder)
    if _stop.is_set():
        return
    counts: list[dict] | None = None
    if counts_gate.claim(acc.id):
        try:
            counts = imap_mod.folder_counts(acc, pw)
            with Session(engine) as s:
                gespeichert = cache_mod.write_folder_counts(s, acc.id, counts)
            # Mit alten Werten aufgefuellte Liste (gescheiterte STATUS) weiterreichen.
            if isinstance(gespeichert, list):
                counts = gespeichert
        except Exception:  # noqa: BLE001
            logger.warning("Ordnerzähler-Sync fehlgeschlagen (account_id=%s)", acc.id, exc_info=True)
        finally:
            counts_gate.finish(acc.id)

    # 3) Push bei neuer Mail (alle ausgewählten Ordner, siehe _push_check).
    if counts is not None and not _stop.is_set():
        _push_check(acc, counts)


def _sync_once() -> None:
    try:
        with Session(engine) as s:
            # Nur Konten AKTIVER User warmhalten — gesperrte User nicht weiter cachen.
            accounts = list(
                s.exec(
                    select(MailAccount).join(User, MailAccount.user_id == User.id).where(User.is_active == True)  # noqa: E712
                ).all()
            )
    except Exception:  # noqa: BLE001
        logger.warning("Konten für Hintergrund-Sync laden fehlgeschlagen", exc_info=True)
        return
    if _stop.is_set():
        return
    # IDLE-Waechter an die aktuelle Kontenliste anpassen (neu/geloescht/geaendert).
    try:
        idle_watch.abgleichen(accounts)
    except Exception:  # noqa: BLE001 - IDLE ist Zugabe, die Runde laeuft trotzdem
        logger.warning("IDLE-Waechter abgleichen fehlgeschlagen", exc_info=True)
    if not accounts:
        return
    # Parallel absetzen; jedes _sync_account isoliert sich selbst (eigene Session +
    # try/except). Ergebnisse einsammeln, damit ein Fehler geloggt wird statt still zu
    # verschwinden. Der Pool ist auf _SYNC_WORKERS begrenzt → kein Thread-Sturm.
    futures = [_SYNC_POOL.submit(_sync_account, acc) for acc in accounts]
    for fut in futures:
        try:
            fut.result()
        except Exception:  # noqa: BLE001 - ein Konto darf den Lauf nie kippen
            logger.warning("Hintergrund-Sync eines Kontos fehlgeschlagen", exc_info=True)


def _sync_dav() -> None:
    """Externe Kalender/Adressbücher (CalDAV/Google/iCal) periodisch abgleichen,
    damit neue Termine ohne manuelles Synchronisieren in WebUI/APK erscheinen."""
    try:
        from ..api.dav import run_dav_sync  # lazy: vermeidet Import-Zyklen beim Boot
    except Exception:  # noqa: BLE001
        logger.warning("DAV-Sync-Import fehlgeschlagen", exc_info=True)
        return
    try:
        with Session(engine) as s:
            accs = list(
                s.exec(
                    select(DavAccount).join(User, DavAccount.user_id == User.id).where(User.is_active == True)  # noqa: E712
                ).all()
            )
    except Exception:  # noqa: BLE001
        logger.warning("DAV-Konten für Hintergrund-Sync laden fehlgeschlagen", exc_info=True)
        return
    for acc in accs:
        if _stop.is_set():
            return
        try:
            with Session(engine) as s:
                fresh = s.get(DavAccount, acc.id)
                if fresh is not None:
                    run_dav_sync(fresh, s)
        except Exception:  # noqa: BLE001 - ein Konto darf den Lauf nie kippen
            logger.warning("DAV-Hintergrund-Sync fehlgeschlagen (id=%s)", acc.id, exc_info=True)


def _maybe_backup() -> None:
    """Einmal pro Tag (ab 03:00 UTC) ein konsistentes DB-Backup ziehen.

    Der Loop tickt im Sync-Intervall; dieser Wachposten löst höchstens einmal
    je Kalendertag aus, sobald die Backup-Stunde erreicht ist. Ein Fehler im
    Backup darf den Scheduler/Container NIE kippen (try/except + Logging, wie
    überall hier). Lazy-Import vermeidet Import-Zyklen beim Boot.

    Durchsicht 2026-09-27, Befund 21: hier stand datetime.now(), also die naive
    Ortszeit des Containers. Ohne gesetzte TZ ist das UTC, mit gesetzter TZ
    wanderte die Backup-Zeit. Jetzt ausdrücklich UTC - dieselbe Zeitbasis wie
    alle DB-Zeitstempel (models._now()), und der Tageswechsel von
    _last_backup_date passt zur Stunde.
    """
    global _last_backup_date
    now = datetime.now(timezone.utc)
    if now.hour < _BACKUP_HOUR:
        return
    if _last_backup_date == now.date():
        return
    try:
        from ..core.backup import create_backup
        from ..core.sessions import prune_expired
        with Session(engine) as session:
            prune_expired(session)
            session.commit()
        create_backup()
        _last_backup_date = now.date()
    except Exception:  # noqa: BLE001 - Backup darf den Scheduler nie kippen
        logger.warning("Nächtliches DB-Backup fehlgeschlagen", exc_info=True)
        # Tag trotzdem markieren, damit ein dauerhaft kaputtes Backup nicht jeden
        # Loop-Durchlauf erneut feuert (Log-Flut). Nächster Versuch morgen.
        _last_backup_date = now.date()


def _send_due_scheduled() -> None:
    """Vor dem SMTP-Aufruf persistent beanspruchen; nach einem Crash nicht erneut senden."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    try:
        with Session(engine) as s:
            due = list(s.exec(
                select(ScheduledMail.id)
                .where(ScheduledMail.status == "pending", ScheduledMail.send_at <= now)
                .limit(50)
            ).all())
            if not due:
                return
        for row_id in due:
            with Session(engine) as s:
                row = s.get(ScheduledMail, row_id)
                if row is None or row.status != "pending":
                    continue
                acc = s.exec(select(MailAccount).join(User, MailAccount.user_id == User.id).where(
                    MailAccount.id == row.account_id, MailAccount.user_id == row.user_id,
                    User.is_active == True,  # noqa: E712
                )).first()
                if acc is None:
                    continue
                attempted = False
                try:
                    pw = decrypt(acc.secret_enc)
                    p = open_json(row.payload_json)
                    claimed = s.execute(update(ScheduledMail).where(
                        ScheduledMail.id == row_id, ScheduledMail.status == "pending",
                    ).values(status="sending"))
                    s.commit()
                    if claimed.rowcount != 1:
                        continue
                    # Frische Lookup nach dem Claim: Löschung/Sperre nicht aus
                    # dem alten Session-Snapshot übersehen.
                    s.expire_all()
                    owner = s.get(User, row.user_id)
                    if owner is None or not owner.is_active or s.get(MailAccount, row.account_id) is None:
                        raise ValueError("Konto nicht mehr aktiv")
                    attempted = True
                    raw = asyncio.run(smtp_mod.send_message(
                        acc, pw,
                        to=[str(x) for x in p.get("to", [])],
                        subject=p.get("subject", ""),
                        body=p.get("body", ""),
                        cc=[str(x) for x in p.get("cc", [])],
                        bcc=[str(x) for x in p.get("bcc", [])],
                        in_reply_to=p.get("in_reply_to", ""),
                        attachments=p.get("attachments", []),
                        html=p.get("html", ""),
                        read_receipt=p.get("read_receipt", False),
                        delivery_receipt=p.get("delivery_receipt", False),
                        from_addr=p.get("from_addr", ""),
                        from_name=p.get("from_name", ""),
                    ))
                    try:
                        imap_mod.save_to_sent(acc, pw, raw)
                    except Exception:  # noqa: BLE001
                        pass
                    s.execute(update(ScheduledMail).where(ScheduledMail.id == row_id, ScheduledMail.status == "sending").values(
                        status="sent", sent_at=now, payload_json="", error="",
                    ))
                    s.commit()
                    bus.publish(row.user_id, {"type": "mail", "account_id": row.account_id, "folder": "INBOX"})
                except Exception:  # noqa: BLE001
                    logger.warning("Geplanter Versand fehlgeschlagen (id=%s)", row_id, exc_info=True)
                    s.rollback()
                    # Sobald SMTP lief, kann der Server die Mail schon angenommen
                    # haben. Kein automatischer Retry bei unklarem Ergebnis.
                    # Inhalt leeren: einen erneuten Versand aus failed/uncertain
                    # gibt es nicht - Body und Anhaenge lagen sonst fuer immer
                    # in DB und Backups. Betreff/Empfaenger bleiben fuer die Liste.
                    s.execute(update(ScheduledMail).where(ScheduledMail.id == row_id).values(
                        status="uncertain" if attempted else "failed",
                        error="Versandergebnis unklar; Gesendet-Ordner prüfen" if attempted else "Versand nicht gestartet",
                        payload_json="",
                    ))
                    s.commit()
    except Exception:  # noqa: BLE001 - der Scheduler darf nie sterben
        logger.warning("Scheduled-Send-Lauf fehlgeschlagen", exc_info=True)


def recover_interrupted_sends() -> None:
    """Nur beim Prozessstart: frühere Claims nicht blind noch einmal versenden."""
    with Session(engine) as session:
        session.execute(update(ScheduledMail).where(ScheduledMail.status == "sending").values(
            status="uncertain", error="Serverneustart während Versand; Gesendet-Ordner prüfen",
            payload_json="",
        ))
        session.commit()


def _loop() -> None:
    # kleiner Anlauf, damit der Sync nicht mit dem App-Boot kollidiert
    if _stop.wait(_STARTUP_DELAY):
        return
    # Getrennte Fälligkeits-Timer: der Loop tickt im kleinsten Intervall (_TICK),
    # Mail und DAV feuern unabhängig nach ihrem eigenen Intervall. Start bei 0.0
    # => beide laufen direkt im ersten Tick (initialer Sync).
    last_mail = 0.0
    last_dav = 0.0
    while not _stop.is_set():
        now = time.monotonic()
        if now - last_mail >= _INTERVAL:
            _sync_once()
            last_mail = time.monotonic()
        if now - last_dav >= _DAV_INTERVAL:
            _sync_dav()
            last_dav = time.monotonic()
        # Geplante Mails JEDEN Tick prüfen (nicht ans Sync-Intervall gekoppelt) →
        # zeitnaher Versand (Granularität = _TICK, i. d. R. 60-120 s).
        _send_due_scheduled()
        _maybe_backup()
        _stop.wait(_TICK)


def start_scheduler() -> None:
    """Startet den Hintergrund-Sync (idempotent)."""
    global _started, _thread
    if _started:
        return
    if os.getenv("SELFMAILER_SYNC_DISABLE", "").strip().lower() in {"1", "true", "yes"}:
        return
    _started = True
    _stop.clear()
    idle_watch.set_handler(sync_inbox_now)
    _thread = threading.Thread(target=_loop, name="selfmailer-sync", daemon=True)
    _thread.start()


def stop_scheduler() -> None:
    _stop.set()
    idle_watch.set_handler(None)
    idle_watch.stop_all()
    # Laufende Konto-Syncs nicht mehr abwarten (daemon-Threads), aber keine neuen annehmen.
    _SYNC_POOL.shutdown(wait=False, cancel_futures=True)
