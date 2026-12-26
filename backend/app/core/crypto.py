"""At-Rest-Verschlüsselung für fremde Mailkonto-Zugangsdaten.

Der Fernet-Key wird aus SELFMAILER_SECRET abgeleitet, damit ein Neustart
dieselben Daten wieder entschlüsseln kann. Klartext existiert nur transient im
Speicher während einer IMAP/SMTP-Verbindung.

Schlüsseltrennung (wichtig): Fernet-Key und JWT-Signaturschlüssel werden per
HKDF mit unterschiedlichen ``info``-Tags aus demselben Master-Secret abgeleitet
und sind dadurch kryptografisch unabhängig. Ein geleakter JWT-Schlüssel gibt
damit NICHT automatisch die Fernet-verschlüsselten Passwörter frei (und
umgekehrt). Vor dieser Umstellung gespeicherte Tokens (nackter SHA-256-Key)
bleiben über MultiFernet als Legacy-Fallback entschlüsselbar.
"""
from __future__ import annotations

import base64
import hashlib
import json
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .config import get_settings

# HKDF-Domain-Trennung: gleiche Master-Quelle, unabhängige Unterschlüssel.
_FERNET_INFO = b"selfmailer-fernet-v1"
_JWT_INFO = b"selfmailer-jwt-v1"
_VAPID_INFO = b"selfmailer-vapid-v1"


def _hkdf(info: bytes, length: int = 32) -> bytes:
    secret = get_settings().secret.encode("utf-8")
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=None, info=info).derive(secret)


@lru_cache(maxsize=1)
def _fernet() -> MultiFernet:
    secret = get_settings().secret.encode("utf-8")
    # Primaer: HKDF-abgeleiteter, vom JWT-Schlüssel unabhängiger Key (neue Daten).
    primary = base64.urlsafe_b64encode(_hkdf(_FERNET_INFO))
    # Fallback: Legacy-Key (nackter SHA-256) — entschlüsselt Altbestände von vor
    # der HKDF-Umstellung. Wird nur für decrypt herangezogen, nie zum encrypt.
    legacy = base64.urlsafe_b64encode(hashlib.sha256(secret).digest())
    return MultiFernet([Fernet(primary), Fernet(legacy)])


@lru_cache(maxsize=1)
def jwt_key() -> bytes:
    """HMAC-Schlüssel für die JWT-Signatur — per HKDF unabhängig vom Fernet-Key."""
    return _hkdf(_JWT_INFO)


def vapid_seed() -> bytes:
    """Ausgangswert fuer den Web-Push-Schluessel (mail/webpush.py), unabhaengig von
    Fernet- und JWT-Schluessel."""
    return _hkdf(_VAPID_INFO, 48)


def encrypt(plaintext: str) -> str:
    """Verschlüsselt einen String -> speicherbarer Token (str)."""
    return _fernet().encrypt(plaintext.encode("utf-8")).decode("utf-8")


def decrypt(token: str) -> str:
    """Entschlüsselt einen Token zurück zum Klartext.

    Raises ValueError, wenn der Token mit keinem (aktuellen oder Legacy-)Key mehr
    entschlüsselbar ist, z. B. nach Secret-Wechsel.
    """
    try:
        return _fernet().decrypt(token.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:  # pragma: no cover - defensiv
        raise ValueError("Zugangsdaten nicht entschlüsselbar (Secret geändert?)") from exc


# Verschluesselte JSON-Felder (Durchsicht 2026-10-24): z. B. ScheduledMail.
# payload_json mit Body, BCC und Anhaengen lag im Klartext in DB und Backups.
# Das Praefix macht den Zustand an der Zeile selbst erkennbar - so bleiben
# Altzeilen (reines JSON) lesbar und die Migration ist idempotent.
SEALED_PREFIX = "enc:v1:"


def seal_json(obj: object) -> str:
    """JSON-serialisieren und verschluesseln -> 'enc:v1:<fernet-token>'."""
    return SEALED_PREFIX + encrypt(json.dumps(obj))


def is_sealed(raw: str | None) -> bool:
    return bool(raw) and raw.startswith(SEALED_PREFIX)


def open_json(raw: str | None) -> dict:
    """Gegenstueck zu seal_json. Leer -> {}; Altbestand (Klartext-JSON) wird
    ebenfalls gelesen. ValueError, wenn nicht entschluesselbar."""
    if not raw:
        return {}
    text = decrypt(raw[len(SEALED_PREFIX):]) if is_sealed(raw) else raw
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("Erwartet ein JSON-Objekt")
    return data
