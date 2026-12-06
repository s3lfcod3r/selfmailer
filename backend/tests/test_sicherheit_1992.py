"""Sicherheits-Durchsicht 2026-12-05 (1.99.2).

M1  Warnhinweis bei HTTP-Zugriff von ausserhalb des eigenen Netzes.
M2  Heimnetz-Ziele (IMAP/SMTP/DAV/ntfy) standardmaessig nur fuer den Admin.
N1  Platzhalter-Secret aus der Beispiel-Datei wird abgelehnt.
N2  Wachsende Wartezeit nach falschen Passwoertern.
N3  Ersteinrichtung ohne Admin-Token nur aus dem eigenen Netz.
N4  Kein Entwickler-CORS mehr als Standard.
N6  ntfy-Push ohne Zustimmung ohne Absender/Betreff.
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlmodel import Session, select

from app.api import auth as auth_mod
from app.core import lan_policy, ratelimit
from app.core.config import Settings, get_settings
from app.core.db import engine
from app.dav import client as dav_client
from app.dav.client import DavUrlError, lan_scope, resolve_pinned_host, validate_external_url
from app.mail import push as push_mod
from app.models import MailAccount, PushConfig, User

_SECRET = "a" * 64


# ---- N1 / N4: Konfiguration ------------------------------------------------
def test_platzhalter_secret_wird_abgelehnt():
    with pytest.raises(ValidationError, match="Platzhalter"):
        Settings(secret="bitte-ein-langes-zufaelliges-secret-hier-einsetzen")


def test_echtes_secret_geht_und_cors_ist_leer():
    s = Settings(secret=_SECRET, cors_origins="")
    assert s.cors_list == []
    # Standardwert selbst (ohne Env-Uebersteuerung) ist leer.
    assert Settings.model_fields["cors_origins"].default == ""


def test_lan_targets_wird_geprueft():
    assert Settings(secret=_SECRET, lan_targets="ALL").lan_targets == "all"
    with pytest.raises(ValidationError, match="LAN_TARGETS"):
        Settings(secret=_SECRET, lan_targets="jeder")


# ---- M2: Heimnetz-Ziele ----------------------------------------------------
def test_heimnetz_ip_nur_ohne_sperre():
    assert resolve_pinned_host("192.168.1.5", 993, block_private=False) == "192.168.1.5"
    with pytest.raises(DavUrlError, match="nur fuer den Admin"):
        resolve_pinned_host("192.168.1.5", 993, block_private=True)
    # Oeffentliche Adressen bleiben erlaubt, Loopback bleibt immer gesperrt.
    assert resolve_pinned_host("8.8.8.8", 993, block_private=True) == "8.8.8.8"
    with pytest.raises(DavUrlError):
        resolve_pinned_host("127.0.0.1", 993, block_private=False)


def test_lan_scope_gilt_fuer_dav_und_ntfy():
    validate_external_url("http://192.168.1.5:8080/")  # ohne Scope: wie bisher erlaubt
    with lan_scope(True):
        with pytest.raises(DavUrlError):
            validate_external_url("http://192.168.1.5:8080/")
        with pytest.raises(DavUrlError):
            dav_client.fetch_ics("http://10.0.0.9/kalender.ics")
    validate_external_url("http://192.168.1.5:8080/")  # Scope wieder zu


def _user_id(username: str) -> int:
    with Session(engine) as s:
        return s.exec(select(User).where(User.username == username)).one().id


def test_policy_admin_darf_nutzer_nicht(admin, monkeypatch):
    monkeypatch.setattr(get_settings(), "lan_targets", "admin")
    admin_id = _user_id("admin@self")
    assert lan_policy.private_blocked_for(admin_id) is False
    assert lan_policy.private_blocked_for(None) is True
    assert lan_policy.private_blocked_for(999_999) is True  # unbekannter Nutzer
    monkeypatch.setattr(get_settings(), "lan_targets", "all")
    assert lan_policy.private_blocked_for(999_999) is False
    monkeypatch.setattr(get_settings(), "lan_targets", "none")
    assert lan_policy.private_blocked_for(admin_id) is True


def test_nutzer_kann_kein_heimnetz_konto_anlegen(client, admin, monkeypatch):
    from app.api import accounts as accounts_mod

    monkeypatch.setattr(get_settings(), "lan_targets", "admin")
    # conftest neutralisiert den Validator fuer die Endpunkt-Tests; hier echt.
    monkeypatch.setattr(accounts_mod, "validate_external_url", validate_external_url)
    client.post("/api/v1/admin/users", headers=admin, json={
        "username": "lan-nutzer@self", "password": "lan-supersecret-123",
        "display_name": "LAN", "role": "user",
    })
    r = client.post("/api/v1/auth/login", json={"username": "lan-nutzer@self", "password": "lan-supersecret-123"})
    assert r.status_code == 200, r.text
    nutzer = {"Authorization": f"Bearer {r.json()['access_token']}"}
    client.cookies.clear()

    konto = {"label": "LAN", "email": "x@lan.example", "imap_host": "192.168.1.5",
             "smtp_host": "192.168.1.5", "password": "pw"}
    r = client.post("/api/v1/accounts", headers=nutzer, json=konto)
    assert r.status_code == 400
    assert "nur fuer den Admin" in r.json()["detail"]

    # Der Admin darf es fuer sich selbst weiterhin.
    r = client.post("/api/v1/accounts", headers=admin, json=konto)
    assert r.status_code == 201, r.text
    client.delete(f"/api/v1/accounts/{r.json()['id']}", headers=admin)


# ---- N2: Login-Wartezeit ---------------------------------------------------
def test_wartezeit_nach_fehlversuchen():
    for _ in range(ratelimit._FREE_PER_USER_IP):
        ratelimit.check_login_backoff("opfer@self", "93.184.216.34")
        ratelimit.record_login_failure("opfer@self", "93.184.216.34")
    with pytest.raises(HTTPException) as exc:
        ratelimit.check_login_backoff("opfer@self", "93.184.216.34")
    assert exc.value.status_code == 429
    # Der echte Nutzer an einer anderen IP ist nicht betroffen.
    ratelimit.check_login_backoff("opfer@self", "198.51.100.1")


def test_login_endpunkt_bremst_nach_fehlversuchen(client, admin):
    falsch = {"username": "admin@self", "password": "falsch-falsch-falsch"}
    codes = [client.post("/api/v1/auth/login", json=falsch).status_code
             for _ in range(ratelimit._FREE_PER_USER_IP + 1)]
    assert codes[:-1] == [401] * ratelimit._FREE_PER_USER_IP
    assert codes[-1] == 429
    # Auch das RICHTIGE Passwort wartet - sonst verriete die Antwort es.
    r = client.post("/api/v1/auth/login", json={"username": "admin@self", "password": "supersecret-123"})
    assert r.status_code == 429
    client.cookies.clear()


# ---- N3 / M1: eigenes Netz -------------------------------------------------
@pytest.mark.parametrize("ip, lokal", [
    ("192.168.1.20", True), ("10.8.0.2", True), ("127.0.0.1", True), ("::1", True),
    ("::ffff:192.168.1.20", True), ("testclient", True),
    ("93.184.216.34", False), ("8.8.8.8", False), ("2001:4860:4860::8888", False),
])
def test_lokale_adresse(ip, lokal):
    assert auth_mod._local_client(ip) is lokal


class _Req:
    def __init__(self, scheme: str, host: str):
        self.url = type("U", (), {"scheme": scheme})()
        self.client = type("C", (), {"host": host})()


def test_http_von_aussen_wird_gemeldet():
    assert auth_mod._insecure_remote(_Req("http", "93.184.216.34")) is True
    assert auth_mod._insecure_remote(_Req("https", "93.184.216.34")) is False
    assert auth_mod._insecure_remote(_Req("http", "192.168.1.20")) is False


def test_status_liefert_hinweisfeld(client):
    body = client.get("/api/v1/auth/status").json()
    assert body["insecure_remote"] is False  # Testclient = lokal


def test_ersteinrichtung_von_aussen_ohne_token_abgelehnt(monkeypatch):
    monkeypatch.setattr(auth_mod, "client_ip", lambda request: "93.184.216.34")
    monkeypatch.setattr(auth_mod, "_user_count", lambda session: 0)
    monkeypatch.setattr(get_settings(), "admin_token", "")
    from app.schemas import SetupRequest

    with pytest.raises(HTTPException) as exc:
        auth_mod.setup(SetupRequest(username="x", password="x-supersecret-1"), _Req("http", "93.184.216.34"),
                       None, None)  # type: ignore[arg-type]
    assert exc.value.status_code == 403


# ---- N6: ntfy ohne Klartext-Details ----------------------------------------
def _ntfy(monkeypatch, details: bool) -> dict:
    gesendet: list[dict] = []
    monkeypatch.setattr(push_mod, "post_pinned", lambda url, *, json=None, timeout=10.0: gesendet.append(json))
    cfg = PushConfig(user_id=4242, ntfy_url="https://ntfy.example", topic="t", enabled=True, ntfy_details=details)
    konto = MailAccount(id=1, user_id=4242, email="a@b.c", label="A")

    class _S:
        def exec(self, _stmt):
            return type("R", (), {"first": lambda self: cfg})()

    push_mod._push_ntfy(_S(), konto, "Konto A", "Bank: Ihr Passwort")  # type: ignore[arg-type]
    assert len(gesendet) == 1
    return gesendet[0]


def test_ntfy_ohne_details(monkeypatch):
    monkeypatch.setattr(get_settings(), "lan_targets", "all")
    body = _ntfy(monkeypatch, details=False)
    assert body["message"] == "Neue E-Mail" and "Bank" not in body["title"] + body["message"]


def test_ntfy_mit_details(monkeypatch):
    monkeypatch.setattr(get_settings(), "lan_targets", "all")
    body = _ntfy(monkeypatch, details=True)
    assert body["message"] == "Bank: Ihr Passwort"


def test_ntfy_schalter_ueber_api(client, admin):
    r = client.put("/api/v1/push", headers=admin,
                   json={"ntfy_url": "https://ntfy.example", "topic": "x", "enabled": False, "ntfy_details": True})
    assert r.status_code == 200 and r.json()["ntfy_details"] is True
    # Alte Clients ohne das Feld aendern es nicht.
    r = client.put("/api/v1/push", headers=admin, json={"ntfy_url": "https://ntfy.example", "topic": "x", "enabled": False})
    assert r.json()["ntfy_details"] is True
