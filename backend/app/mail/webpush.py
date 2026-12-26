"""Web-Push (RFC 8030/8291/8292) an Handys - Google-Push OHNE Firebase-Projekt.

Anlass (Issue 64): FCM ueber Firebase klappt nur mit dem Firebase-Projekt, das
fest in der APK steckt. Mit der fertigen APK und einem eigenen Dienstkonto lehnt
Google ab ("SenderId mismatch"). Bei Web-Push weist sich stattdessen jeder
Server mit einem eigenen Schluesselpaar (VAPID) aus; die App meldet sich bei den
Google-Diensten mit genau diesem oeffentlichen Schluessel an.

Der Inhalt ist Ende-zu-Ende verschluesselt (aes128gcm): Google sieht nur
Chiffretext. Der VAPID-Schluessel wird aus SELFMAILER_SECRET abgeleitet - es
gibt keine zusaetzliche Datei, und nach einem Restore bleibt er gleich.

Best-effort wie FCM: Fehler werden geloggt, der Sync kippt nie. Zieladressen
stehen nie im Log, sie sind so vertraulich wie ein Token.
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import struct
import time
from functools import lru_cache
from urllib.parse import urlparse

import jwt
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlmodel import Session, select

from ..core.config import get_settings
from ..core.crypto import vapid_seed
from ..core.lan_policy import private_blocked_for
from ..dav.client import DavUrlError, lan_scope, post_pinned_bytes
from ..models import DeviceToken

logger = logging.getLogger(__name__)

PLATFORM = "webpush"
# Ein Handy, das laenger als einen Tag aus ist, braucht den alten Push nicht mehr.
TTL_SECONDS = 86400
VAPID_LIFETIME = 12 * 3600          # RFC 8292: hoechstens 24 h
RECORD_SIZE = 4096
# RFC 8291: ein Datensatz, abzueglich Kopf (86), Trennbyte (1) und GCM-Tag (16).
MAX_PLAINTEXT = RECORD_SIZE - 86 - 1 - 16
MAX_DEVICES_PER_USER = 20
# Ordnung der Gruppe P-256 (SEC 2, secp256r1).
_P256_ORDER = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _raw_public(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


@lru_cache(maxsize=1)
def _vapid_key() -> ec.EllipticCurvePrivateKey:
    # 48 Byte modulo Ordnung: gleichverteilt genug (FIPS 186-5, A.2.1).
    scalar = int.from_bytes(vapid_seed(), "big") % (_P256_ORDER - 1) + 1
    return ec.derive_private_key(scalar, ec.SECP256R1())


def public_key() -> str:
    """Oeffentlicher VAPID-Schluessel dieses Servers (87 Zeichen, base64url)."""
    return _b64e(_raw_public(_vapid_key()))


def _hkdf(length: int, salt: bytes, info: bytes, ikm: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(ikm)


def valid_keys(p256dh: str, auth: str) -> bool:
    """Geraete-Schluessel pruefen: Punkt auf P-256 und 16 Byte Auth-Secret."""
    try:
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), _b64d(p256dh))
        return len(_b64d(p256dh)) == 65 and len(_b64d(auth)) == 16
    except (ValueError, TypeError, binascii.Error):
        return False


def encrypt(plain: bytes, p256dh: str, auth: str, *, salt: bytes | None = None,
            ephemeral: ec.EllipticCurvePrivateKey | None = None) -> bytes:
    """Nachricht nach RFC 8291 fuer genau ein Geraet verschluesseln.

    ``salt``/``ephemeral`` nur fuer den Testvektor aus dem RFC vorgeben."""
    if len(plain) > MAX_PLAINTEXT:
        raise ValueError("Push-Nachricht zu lang")
    device_raw = _b64d(p256dh)
    device = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), device_raw)
    ephemeral = ephemeral or ec.generate_private_key(ec.SECP256R1())
    salt = salt or os.urandom(16)
    server_raw = _raw_public(ephemeral)
    ikm = _hkdf(32, _b64d(auth), b"WebPush: info\x00" + device_raw + server_raw,
                ephemeral.exchange(ec.ECDH(), device))
    key = _hkdf(16, salt, b"Content-Encoding: aes128gcm\x00", ikm)
    nonce = _hkdf(12, salt, b"Content-Encoding: nonce\x00", ikm)
    header = salt + struct.pack(">IB", RECORD_SIZE, len(server_raw)) + server_raw
    return header + AESGCM(key).encrypt(nonce, plain + b"\x02", None)


def _contact() -> str:
    base = get_settings().base_url.strip()
    return base if base.startswith("https://") else "mailto:selfmailer@example.com"


def authorization(endpoint: str) -> str:
    """VAPID-Header (RFC 8292), gueltig nur fuer den Push-Dienst dieser Adresse."""
    target = urlparse(endpoint)
    claims = {"aud": f"{target.scheme}://{target.netloc}", "exp": int(time.time()) + VAPID_LIFETIME,
              "sub": _contact()}
    token = jwt.encode(claims, _vapid_key(), algorithm="ES256")
    return f"vapid t={token}, k={public_key()}"


def _send(row: DeviceToken, payload: dict, urgency: str) -> tuple[int, str]:
    body = encrypt(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                   row.p256dh, row.auth_secret)
    resp = post_pinned_bytes(row.token, body, timeout=10.0, headers={
        "Authorization": authorization(row.token), "Content-Encoding": "aes128gcm",
        "Content-Type": "application/octet-stream", "TTL": str(TTL_SECONDS), "Urgency": urgency})
    return resp.status_code, resp.text[:200]


def devices(session: Session, user_id: int) -> list[DeviceToken]:
    return list(session.exec(select(DeviceToken).where(
        DeviceToken.user_id == user_id, DeviceToken.platform == PLATFORM, DeviceToken.session_id != ""
    ).order_by(DeviceToken.id)).all())


def _send_all(session: Session, user_id: int, data: dict, urgency: str) -> list[str]:
    """An alle Web-Push-Geraete des Nutzers. Rueckgabe: Fehlertexte (leer = alles gut)."""
    errors: list[str] = []
    dead: list[DeviceToken] = []
    for row in devices(session, user_id):
        try:
            with lan_scope(private_blocked_for(user_id)):
                status, text = _send(row, {**data, "session_id": row.session_id}, urgency)
        except DavUrlError:
            errors.append("Zieladresse nicht erlaubt oder nicht erreichbar")
            logger.warning("Web-Push: Zieladresse blockiert (user_id=%s)", user_id)
            continue
        except Exception as exc:  # noqa: BLE001 - Push ist best-effort
            errors.append(f"Push-Dienst nicht erreichbar ({type(exc).__name__})")
            # Nur der Fehlertyp: der Text koennte die Zieladresse enthalten.
            logger.warning("Web-Push fehlgeschlagen (user_id=%s): %s", user_id, type(exc).__name__)
            continue
        if status in (404, 410):
            dead.append(row)
            errors.append("Handy ist beim Push-Dienst abgemeldet - App einmal oeffnen")
        elif status >= 400:
            errors.append(f"{status}: {text}")
            logger.warning("Web-Push abgelehnt (user_id=%s): %s %s", user_id, status, text)
    for row in dead:
        session.delete(row)
    if dead:
        session.commit()
    return errors


def notify(session: Session, user_id: int, title: str, body: str, account_id: int | None = None,
           folder: str | None = None, uid: str | None = None, uidvalidity: int | None = None,
           preview: dict | None = None) -> list[str]:
    """Neue-Mail-Push. Felder wie bei FCM, die Vorschau liegt im ohnehin
    verschluesselten Inhalt."""
    data: dict = {"type": "mail", "title": title, "body": body}
    if account_id is not None:
        data["account_id"] = str(account_id)
    if folder:
        data["folder"] = folder
    if uid and uidvalidity:
        data["uid"] = uid
        data["uidvalidity"] = str(uidvalidity)
    if preview:
        data["preview"] = preview
    return _send_all(session, user_id, data, "high")


def push_refresh(session: Session, user_id: int) -> None:
    """Stiller Hinweis zum Aufraeumen. Bewusst nicht dringend: Google bremst Apps,
    die dringende Meldungen bekommen, ohne etwas anzuzeigen."""
    _send_all(session, user_id, {"type": "refresh"}, "normal")
