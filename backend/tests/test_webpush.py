"""Web-Push ohne Firebase (Issue 64): Verschluesselung, Anmeldung, Versand, Fehler."""
import json
import struct

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlmodel import Session, delete, select

from app.core.db import engine
from app.dav.client import DavUrlError, post_pinned_bytes
from app.mail import fcm, push, webpush
from app.models import DeviceToken, MailAccount

ENDPOINT = "https://fcm.googleapis.com/fcm/send/geheime-adresse"
AUTH = "BTBZMqHH6r4Tts7J_aSIgg"


@pytest.fixture(autouse=True)
def _clean():
    yield
    with Session(engine) as s:
        s.execute(delete(DeviceToken))
        s.commit()


class _Resp:
    def __init__(self, status=201, text=""):
        self.status_code, self.text = status, text


def _device():
    key = ec.generate_private_key(ec.SECP256R1())
    return key, webpush._b64e(webpush._raw_public(key))


def _decrypt(key, body: bytes) -> dict:
    salt, (_, idlen) = body[:16], struct.unpack(">IB", body[16:21])
    server_raw = body[21:21 + idlen]
    server = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), server_raw)
    ikm = webpush._hkdf(32, webpush._b64d(AUTH),
                        b"WebPush: info\x00" + webpush._raw_public(key) + server_raw, key.exchange(ec.ECDH(), server))
    cek = webpush._hkdf(16, salt, b"Content-Encoding: aes128gcm\x00", ikm)
    nonce = webpush._hkdf(12, salt, b"Content-Encoding: nonce\x00", ikm)
    plain = AESGCM(cek).decrypt(nonce, body[21 + idlen:], None)
    assert plain.endswith(b"\x02")
    return json.loads(plain[:-1])


def _register(client, admin, pub, token=ENDPOINT, **extra):
    return client.post("/api/v1/push/device", headers=admin, json={
        "token": token, "platform": "webpush", "session_id": "s1", "p256dh": pub, "auth": AUTH, **extra})


def test_rfc8291_example():
    eph = ec.derive_private_key(
        int.from_bytes(webpush._b64d("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"), "big"), ec.SECP256R1())
    out = webpush.encrypt(
        b"When I grow up, I want to be a watermelon",
        "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4",
        AUTH, salt=webpush._b64d("DGv6ra1nlYgDCS1FRnbzlw"), ephemeral=eph)
    assert webpush._b64e(out) == (
        "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A"
        "_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN")


def test_vapid_header_is_valid_for_push_service():
    header = webpush.authorization(ENDPOINT)
    token = header.split("t=")[1].split(",")[0]
    claims = jwt.decode(token, webpush._vapid_key().public_key(), algorithms=["ES256"],
                        audience="https://fcm.googleapis.com")
    assert claims["sub"].startswith(("mailto:", "https://"))
    assert header.endswith(webpush.public_key()) and len(webpush.public_key()) == 87


def test_oversized_message_is_refused():
    _, pub = _device()
    with pytest.raises(ValueError):
        webpush.encrypt(b"x" * (webpush.MAX_PLAINTEXT + 1), pub, AUTH)
    assert len(webpush.encrypt(b"x" * webpush.MAX_PLAINTEXT, pub, AUTH)) == 4096


def test_info_needs_login(client, admin):
    # Das Session-Cookie des gemeinsamen TestClients wuerde sonst als Login zaehlen.
    client.cookies.clear()
    assert client.get("/api/v1/push/webpush").status_code == 401
    body = client.get("/api/v1/push/webpush", headers=admin).json()
    assert body == {"key": webpush.public_key(), "fcm_enabled": False}


def test_register_rejects_bad_input(client, admin):
    _, pub = _device()
    assert _register(client, admin, pub, token="http://fcm.googleapis.com/x").status_code == 400
    assert _register(client, admin, "AAAA").status_code == 400
    assert _register(client, admin, pub, auth="AAAA").status_code == 400
    assert _register(client, admin, pub).status_code == 204


def test_register_blocks_internal_targets(client, admin, monkeypatch):
    import app.api.push as api_push
    from app.dav.client import validate_external_url
    monkeypatch.setattr(api_push, "validate_external_url", validate_external_url)
    _, pub = _device()
    for host in ("127.0.0.1", "169.254.169.254"):
        assert _register(client, admin, pub, token=f"https://{host}/x").status_code == 400


def test_send_needs_https():
    with pytest.raises(DavUrlError):
        post_pinned_bytes("http://fcm.googleapis.com/x", b"", headers={})


def test_device_limit_drops_oldest(client, admin):
    _, pub = _device()
    for i in range(webpush.MAX_DEVICES_PER_USER + 2):
        assert _register(client, admin, pub, token=f"{ENDPOINT}-{i}").status_code == 204
    with Session(engine) as s:
        tokens = {r.token for r in s.exec(select(DeviceToken)).all()}
    assert len(tokens) == webpush.MAX_DEVICES_PER_USER and f"{ENDPOINT}-0" not in tokens


def test_new_mail_is_encrypted_and_not_sent_via_fcm(client, admin, account, monkeypatch, caplog):
    key, pub = _device()
    _register(client, admin, pub)
    sent = []
    monkeypatch.setattr(webpush, "post_pinned_bytes",
                        lambda url, body, **kw: sent.append((url, body, kw["headers"])) or _Resp())
    monkeypatch.setattr(fcm, "enabled", lambda: True)
    monkeypatch.setattr(fcm, "_load_sa", lambda: {"project_id": "p"})
    monkeypatch.setattr(fcm, "_access_token", lambda sa: pytest.fail("Web-Push-Geraet darf nicht an FCM gehen"))
    with Session(engine) as s:
        push.push_new_mail(s, s.get(MailAccount, account), "INBOX", 2)
    (url, body, headers), = sent
    assert url == ENDPOINT and headers["Urgency"] == "high" and headers["Content-Encoding"] == "aes128gcm"
    data = _decrypt(key, body)
    assert data["session_id"] == "s1" and data["account_id"] == str(account) and data["preview"]["n"] == 2
    assert "geheime-adresse" not in caplog.text


def test_gone_device_is_removed(client, admin, monkeypatch):
    _, pub = _device()
    _register(client, admin, pub)
    monkeypatch.setattr(webpush, "post_pinned_bytes", lambda *a, **k: _Resp(410))
    body = client.post("/api/v1/push/test", headers=admin).json()
    assert body["webpush_devices"] == 1 and len(body["errors"]) == 1
    with Session(engine) as s:
        assert s.exec(select(DeviceToken)).all() == []


def test_test_push_reports_real_reason(client, admin, monkeypatch, caplog):
    _, pub = _device()
    _register(client, admin, pub)
    monkeypatch.setattr(webpush, "post_pinned_bytes", lambda *a, **k: _Resp(403, "invalid vapid"))
    assert client.post("/api/v1/push/test", headers=admin).json()["errors"] == ["403: invalid vapid"]

    def boom(*_a, **_k):
        raise RuntimeError(ENDPOINT)
    monkeypatch.setattr(webpush, "post_pinned_bytes", boom)
    assert "geheime-adresse" not in client.post("/api/v1/push/test", headers=admin).text
    assert "geheime-adresse" not in caplog.text


def test_fcm_reason_reaches_the_app(client, admin, monkeypatch):
    client.post("/api/v1/push/device", headers=admin, json={"token": "fcm-tok", "session_id": "s1"})
    monkeypatch.setattr(fcm, "_load_sa", lambda: {
        "project_id": "p", "private_key": "x", "client_email": "x"})
    monkeypatch.setattr(fcm, "_access_token", lambda sa: "t")

    class Refused(_Resp):
        def json(self):
            return {"error": {"message": "SenderId mismatch"}}
    monkeypatch.setattr(fcm.httpx, "post", lambda *a, **k: Refused(403, "{}"))
    assert client.post("/api/v1/push/test", headers=admin).json()["errors"] == ["403: SenderId mismatch"]


def test_firebase_device_without_server_firebase_is_named(client, admin):
    """Issue 64: App auf Firebase, Server ohne Firebase - frueher blieb das still."""
    client.post("/api/v1/push/device", headers=admin, json={"token": "fcm-tok", "session_id": "s1"})
    error, = client.post("/api/v1/push/test", headers=admin).json()["errors"]
    assert error.startswith("Firebase ist auf diesem Server nicht eingerichtet")
