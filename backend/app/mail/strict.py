"""Strenger Modus (seit 1.99.0): Mails unbekannter Absender in den Ordner "Unbekannt".

Pro Konto einstellbar (MailAccount.strict_mode), Standard AUS:
- "off":     nichts zusaetzlich.
- "suspect": Mittelweg. Unbekannter Absender UND rspamd-Grenzbereich -> "Unbekannt".
             Unbekannte, aber eindeutig saubere Mails (Shop, Paketdienst) kommen durch.
- "strict":  jeder unbekannte Absender -> "Unbekannt".

"Bekannt" heisst: steht in den Kontakten, du hast ihm geschrieben, oder er hat dir
schon einmal geschrieben und die Mail liegt nicht in Spam/Papierkorb/Unbekannt.
Zulassen = die Mail aus "Unbekannt" in den Posteingang ziehen; ab dann ist der
Absender bekannt. Blockieren = wie bisher ("Absender blockieren").
Geloescht wird nie etwas.
"""
from __future__ import annotations

import json
import logging
import re
from email.utils import parseaddr

from sqlmodel import Session, select

from ..core.db import engine
from ..models import CachedMessage, Contact, MailAccount
from . import imap as imap_mod

logger = logging.getLogger(__name__)

MODES = ("off", "suspect", "strict")
UNKNOWN_FOLDER = "Unbekannt"
# Diese Ordner zaehlen nicht als "schon einmal geschrieben".
_NICHT_BEKANNT = {"spam", "trash"}


def normalize_mode(value: str | None) -> str:
    return value if value in MODES else "off"


def sender_address(raw_from: str) -> str:
    addr = parseaddr(raw_from or "")[1].strip().lower()
    return addr if "@" in addr and len(addr) <= 320 else ""


def _ordner_art(name: str) -> str | None:
    letzter = (name or "").replace("/", ".").rsplit(".", 1)[-1]
    if letzter.lower() == UNKNOWN_FOLDER.lower():
        return "unknown"
    return imap_mod._special_kind(letzter)


_ADDR_RE = re.compile(r"[\w.+'\-]+@[\w\-]+(?:\.[\w\-]+)+", re.UNICODE)
# Gesendete Mails, deren Empfaenger mitzaehlen (die neuesten; detail_json ist gross).
_SENT_MAX = 300


def known_senders(user_id: int, *, account_id: int, folder: str, new_uids: list[str]) -> set[str]:
    """Alle Adressen, die der Nutzer schon kennt (klein geschrieben).

    Kontakte, Absender frueherer Mails ausserhalb von Spam/Papierkorb/Unbekannt
    (alle Konten, ohne die gerade eingetroffenen) und Empfaenger gesendeter Mails.
    Absender und Inhalte liegen VERSCHLUESSELT in der DB - ein SQL-Vergleich geht
    nicht, deshalb einmal je Pruefung laden und in Python vergleichen."""
    bekannt: set[str] = set()
    neu = set(new_uids)
    with Session(engine) as s:
        konten = [a for a in s.exec(select(MailAccount.id).where(MailAccount.user_id == user_id)).all() if a]
        for c in s.exec(select(Contact).where(Contact.user_id == user_id)).all():
            for e in [c.email, *(c.extra_emails or [])]:
                if e and "@" in e:
                    bekannt.add(e.strip().lower())
        if not konten:
            return bekannt
        gesendet_ids: list[int] = []
        for mid, acc_id, ordner, uid, absender in s.exec(select(
            CachedMessage.id, CachedMessage.account_id, CachedMessage.folder, CachedMessage.uid,
            CachedMessage.from_addr,
        ).where(CachedMessage.account_id.in_(konten), CachedMessage.hidden == False)).all():  # noqa: E712
            art = _ordner_art(ordner)
            if art == "sent":
                gesendet_ids.append(mid)
                continue
            if art in _NICHT_BEKANNT or art == "unknown":
                continue
            if acc_id == account_id and ordner == folder and uid in neu:
                continue
            a = sender_address(absender or "")
            if a:
                bekannt.add(a)
        for detail in s.exec(select(CachedMessage.detail_json).where(
            CachedMessage.id.in_(sorted(gesendet_ids)[-_SENT_MAX:]))).all():
            if not detail:
                continue
            try:
                empf = json.loads(detail).get("to") or []
            except (ValueError, AttributeError):
                continue
            for e in _ADDR_RE.findall(" ".join(map(str, empf if isinstance(empf, list) else [empf]))):
                bekannt.add(e.lower())
    return bekannt


def known_sender(user_id: int, addr: str, *, account_id: int, folder: str, new_uids: list[str]) -> bool:
    """Einzelabfrage (fuer Tests/Einzelfaelle); inspect_new nutzt known_senders einmal je Lauf."""
    return bool(addr) and addr in known_senders(user_id, account_id=account_id, folder=folder, new_uids=new_uids)


def unknown_folder_name(box, spam_folder: str | None) -> str:
    """Name des Ordners "Unbekannt" passend zur Ordnerstruktur des Servers.

    Server mit "INBOX."-Namensraum (z. B. Strato: INBOX.Spam) bekommen
    INBOX.Unbekannt, alle anderen einen Ordner auf oberster Ebene."""
    delim = imap_mod._delimiter(box)
    if spam_folder and spam_folder.upper().startswith("INBOX" + delim):
        return f"{spam_folder[:5]}{delim}{UNKNOWN_FOLDER}"
    return UNKNOWN_FOLDER


def ensure_unknown_folder(box, spam_folder: str | None) -> str | None:
    """Ordner "Unbekannt" anlegen, falls noch nicht da. None = ging nicht."""
    name = unknown_folder_name(box, spam_folder)
    try:
        vorhanden = {f.name for f in box.folder.list()}
        if name not in vorhanden:
            box.folder.create(name)
        return name
    except Exception:  # noqa: BLE001 - dann bleiben die Mails im Posteingang
        logger.info("Ordner %s konnte nicht angelegt werden", name, exc_info=True)
        return None
