"""Wer darf Ziele im Heimnetz ansteuern? (seit 1.99.2)

Durchsicht 2026-12-05, Befund M2: Loopback, Link-Local und Cloud-Metadata waren
immer gesperrt, private Adressen (192.168.x, 10.x, VPN ...) aber fuer JEDEN
angemeldeten Nutzer erlaubt - fuer IMAP, SMTP, CalDAV/CardDAV und ntfy. Auf einer
Installation mit mehreren Nutzern konnte so jeder den Server Verbindungen zu
anderen Geraeten im LAN aufbauen lassen (Redis ohne Passwort, Router-Oberflaeche).

Jetzt entscheidet SELFMAILER_LAN_TARGETS (core/config.py):
  admin (Standard) - nur Konten des Admins duerfen LAN-Ziele,
  all              - alle (Verhalten bis 1.99.1),
  none             - niemand.

Entscheidend ist immer der EIGENTUEMER des Kontos, nicht wer gerade klickt: die
Pruefung laeuft auch beim Verbinden im Hintergrund (Scheduler, IDLE), damit ein
Hostname nicht nach dem Speichern per DNS auf eine LAN-Adresse umgebogen werden
kann.
"""
from __future__ import annotations

import threading
import time

from .config import get_settings

# Die Rolle eines Nutzers aendert sich praktisch nie; der Hintergrund-Abgleich
# verbindet aber staendig. Kurz merken spart je Verbindung eine DB-Abfrage.
_CACHE_TTL_S = 60.0
_cache: dict[int, tuple[float, bool]] = {}
_lock = threading.Lock()


def _owner_is_admin(user_id: int) -> bool:
    # Spaet importieren: core.db zieht die Modelle nach, und dav/client.py
    # (das hierher fragt) wird sehr frueh geladen.
    from sqlmodel import Session

    from ..models import Role, User
    from .db import engine

    with Session(engine) as session:
        user = session.get(User, user_id)
        return user is not None and user.is_active and user.role == Role.admin


def private_blocked_for(user_id: int | None) -> bool:
    """True = fuer Konten dieses Nutzers sind Heimnetz-Adressen gesperrt."""
    mode = get_settings().lan_targets
    if mode == "all":
        return False
    if mode == "none" or user_id is None:
        return True
    now = time.monotonic()
    with _lock:
        hit = _cache.get(user_id)
        if hit is not None and now - hit[0] < _CACHE_TTL_S:
            return hit[1]
    blocked = not _owner_is_admin(user_id)
    with _lock:
        _cache[user_id] = (now, blocked)
    return blocked


def forget(user_id: int | None = None) -> None:
    """Gemerkte Entscheidung verwerfen (Rollenwechsel, Nutzer geloescht, Tests)."""
    with _lock:
        if user_id is None:
            _cache.clear()
        else:
            _cache.pop(user_id, None)
