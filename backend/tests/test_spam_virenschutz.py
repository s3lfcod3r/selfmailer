"""Spam- & Virenschutz (1.97.3): Schalter, Sperrliste, Abmelden, ClamAV, rspamd.

Alles ist pro Nutzer abschaltbar und standardmaessig AUS - jeder Test, der einen
Schalter einschaltet, schaltet ihn ueber die Fixture wieder aus.
"""
from __future__ import annotations

import socket
import struct
import threading
from contextlib import nullcontext
from email import message_from_bytes
from email.message import EmailMessage
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlmodel import Session, select

from app.api import mail as mail_api
from app.core.config import get_settings
from app.core.db import engine
from app.dav import client as dav_client
from app.dav.client import DavUrlError
from app.mail import imap as imap_mod
from app.mail import scan as scan_mod
from app.mail import scheduler
from app.mail import security as security_mod
from app.main import app as asgi_app
from app.models import AttachmentScan, MailAccount, MailRule

FLAGS = ("sec_block_all_accounts", "sec_unsubscribe", "sec_virus_scan", "sec_spam_filter")
EICAR = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"


@pytest.fixture()
def schalter(client, admin):
    """Schalter setzen; am Ende alles wieder AUS."""
    def setzen(**werte):
        r = client.put("/api/v1/settings/ui", headers=admin, json=werte)
        assert r.status_code == 200, r.text
        return r.json()
    yield setzen
    client.put("/api/v1/settings/ui", headers=admin, json={k: False for k in FLAGS})


def _admin_id() -> int:
    with Session(engine) as s:
        return s.exec(text("SELECT user_id FROM mailaccount ORDER BY id LIMIT 1")).scalar_one()


def _zweites_konto(client, admin) -> int:
    r = client.post("/api/v1/accounts", headers=admin, json={
        "label": "Zweit", "email": "zweit@example.com", "imap_host": "imap.example.com",
        "smtp_host": "smtp.example.com", "password": "pw",
    })
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _konto(account_id: int) -> MailAccount:
    with Session(engine) as s:
        acc = s.get(MailAccount, account_id)
        s.expunge(acc)
        return acc


# --- Schalter ----------------------------------------------------------------------

def test_schalter_sind_standardmaessig_aus_und_umschaltbar(client, admin, schalter):
    s = client.get("/api/v1/settings/ui", headers=admin).json()
    assert all(s[k] is False for k in FLAGS)
    assert schalter(sec_virus_scan=True)["sec_virus_scan"] is True
    assert schalter(sec_virus_scan=False)["sec_virus_scan"] is False
    assert client.put("/api/v1/settings/ui", headers=admin, json={"sec_virus_scan": "ja"}).status_code == 422


def test_sicherheitsstatus_ohne_dienste(client, admin, monkeypatch):
    monkeypatch.setattr(get_settings(), "clamav", "")
    monkeypatch.setattr(get_settings(), "rspamd_url", "")
    s = client.get("/api/v1/security/status", headers=admin).json()
    assert s["clamav"] == {"configured": False, "reachable": False, "version": ""}
    assert s["rspamd"]["configured"] is False


# --- Sperrliste --------------------------------------------------------------------

def test_sperren_fuer_alle_konten(client, admin, account, schalter):
    zweit = _zweites_konto(client, admin)
    r = client.post(f"/api/v1/mail/{zweit}/block-sender", headers=admin,
                    json={"sender": "spam@werbung.example", "delete_existing": False})
    assert r.status_code == 200, r.text
    acc = _konto(account)
    eigene = [MailRule(id=None, account_id=account, field="from", value="freund@example.com", delete_msg=True)]
    assert security_mod.global_block_rules(acc, eigene) == []          # Schalter aus
    schalter(sec_block_all_accounts=True)
    fremd = security_mod.global_block_rules(acc, eigene)
    # (Andere Tests legen ebenfalls Sperren an - hier zaehlt nur die eigene.)
    assert ("from", "spam@werbung.example") in [(r.field, r.value) for r in fremd]
    assert all(r.delete_msg and r.account_id != account for r in fremd)
    # Gleiche Bedingung schon im eigenen Konto -> nicht doppelt.
    eigene.append(MailRule(account_id=account, field="from", value="SPAM@werbung.example", delete_msg=True))
    assert ("from", "spam@werbung.example") not in [(r.field, r.value) for r in security_mod.global_block_rules(acc, eigene)]


def test_neue_merkmale_reply_to_und_list_id():
    msg = SimpleNamespace(uid="1", from_="a@x.de", from_values=None, to=(), subject="",
                          reply_to=("antwort@spam.example",), headers={"list-id": ("Angebote <news.spam.example>",)})
    regeln = [SimpleNamespace(enabled=True, field="list_id", value="news.spam.example"),
              SimpleNamespace(enabled=True, field="reply_to", value="antwort@spam")]
    assert imap_mod._first_match(msg, regeln[:1]) is regeln[0]
    assert imap_mod._first_match(msg, regeln[1:]) is regeln[1]
    assert imap_mod._first_match(SimpleNamespace(uid="2", headers={}, reply_to=()), regeln) is None


def test_regel_mit_neuem_merkmal_anlegen(client, admin, account):
    r = client.post(f"/api/v1/mail/{account}/rules", headers=admin, json={"field": "list_id", "value": "news.x", "delete_msg": True})
    assert r.status_code == 201, r.text
    assert r.json()["hits"] == 0 and r.json()["last_hit_at"] is None


def test_treffer_werden_gezaehlt(client, admin, account, monkeypatch):
    regel = client.post(f"/api/v1/mail/{account}/rules", headers=admin,
                        json={"field": "subject", "value": "werbung", "delete_msg": True}).json()

    class _Box:
        def fetch(self, *a, **k):
            return [SimpleNamespace(uid=u, subject="Werbung!", from_="a@x.de", from_values=None, to=(), headers={}, reply_to=())
                    for u in ("5", "6")]

        def flag(self, *a, **k):
            pass

        def move(self, *a, **k):
            pass

    monkeypatch.setattr(imap_mod, "_mailbox", lambda *a, **kw: nullcontext(_Box()))
    monkeypatch.setattr(imap_mod, "_soft_delete", lambda *a, **k: None)
    r = client.post(f"/api/v1/mail/{account}/rules/apply", headers=admin)
    assert r.status_code == 200, r.text
    assert r.json()["hits"] == {str(regel["id"]): 2} or r.json()["hits"] == {regel["id"]: 2}
    gespeichert = next(x for x in client.get(f"/api/v1/mail/{account}/rules", headers=admin).json() if x["id"] == regel["id"])
    assert gespeichert["hits"] == 2 and gespeichert["last_hit_at"]


# --- Ein-Klick-Abmeldung -------------------------------------------------------------

DETAIL_NEWSLETTER = {
    "uid": "9", "folder": "INBOX", "message_id": "<n1@shop.example>",
    "list_unsubscribe": "<mailto:off@shop.example>, <https://shop.example/u/abc123>",
    "list_unsubscribe_post": "List-Unsubscribe=One-Click",
    "auth": {"verdict": "pass"},
}


def test_abmelde_adresse_nur_mit_rfc8058():
    assert security_mod.unsubscribe_url(DETAIL_NEWSLETTER) == "https://shop.example/u/abc123"
    ohne_post = {**DETAIL_NEWSLETTER, "list_unsubscribe_post": ""}
    assert security_mod.unsubscribe_url(ohne_post) is None                       # nur Webseite, kein Ein-Klick
    nur_http = {**DETAIL_NEWSLETTER, "list_unsubscribe": "<http://shop.example/u>"}
    assert security_mod.unsubscribe_url(nur_http) is None                        # nie unverschluesselt
    info = security_mod.unsubscribe_info(DETAIL_NEWSLETTER)
    assert info == {"available": True, "verified": True, "host": "shop.example"}
    assert security_mod.unsubscribe_info({**DETAIL_NEWSLETTER, "auth": {"verdict": "unknown"}})["verified"] is False


def _rfc2047_header(link: str) -> bytes:
    """List-Unsubscribe so, wie SendGrid (OpenAI) es schickt: Q-kodiert, gefaltet."""
    q = "".join(c if c.isalnum() or c in "-." else "=%02X" % ord(c) for c in f"<{link}>")
    teile = [q[i:i + 60] for i in range(0, len(q), 60)]
    return ("List-Unsubscribe: " + "\r\n ".join(f"=?us-ascii?Q?{t}?=" for t in teile)).encode()


def test_abmelde_header_rfc2047_und_lang():
    from email import message_from_bytes
    link = "https://r.openai.example/lu/unsubscribe?oc=" + "u001.8q2sHFrPFFdQx9IO_" * 120   # > 2700 Zeichen
    raw = (b"From: noreply@email.openai.example\r\n" + _rfc2047_header(link)
           + b"\r\nList-Unsubscribe-Post: List-Unsubscribe=One-Click\r\n\r\nHallo\r\n")
    obj = message_from_bytes(raw)
    wert = imap_mod.header_text(obj.get("List-Unsubscribe"))
    assert wert == f"<{link}>"
    detail = {"list_unsubscribe": wert[:imap_mod.UNSUB_MAX],
              "list_unsubscribe_post": imap_mod.header_text(obj.get("List-Unsubscribe-Post"))}
    assert security_mod.unsubscribe_url(detail) == link
    # Kaputte Kodierung: Rohwert statt Ausnahme.
    assert imap_mod.header_text("=?x-kaputt?Q?abc?=") == "=?x-kaputt?Q?abc?="
    assert imap_mod.header_text(None) == ""


def test_alter_cache_mit_rohem_abmelde_header_wird_neu_geholt(client, admin, account, schalter, monkeypatch):
    from app.mail import cache as cache_mod
    assert cache_mod.detail_veraltet({}) is True                                    # vor 1.97.3 gecacht
    assert cache_mod.detail_veraltet({"list_unsubscribe": "=?us-ascii?Q?=3Chttps...?="}) is True
    assert cache_mod.detail_veraltet({"list_unsubscribe": "x" * 2000}) is True      # alte Kappung
    assert cache_mod.detail_veraltet({"list_unsubscribe": ""}) is False
    assert cache_mod.detail_veraltet(DETAIL_NEWSLETTER) is False

    basis = {"subject": "N", "from": "s@shop.example", "date": "", "seen": False, "flagged": False,
             "to": [], "text": "", "html": "", "attachments": [], "uidvalidity": 1}
    alt = {**DETAIL_NEWSLETTER, **basis, "list_unsubscribe": "=?us-ascii?Q?=3Chttps=3A=2F=2Fshop?="}
    live = {**DETAIL_NEWSLETTER, **basis}
    geholt, gecacht = [], []
    monkeypatch.setattr(cache_mod, "read_detail", lambda *a, **k: dict(alt))
    monkeypatch.setattr(cache_mod, "write_detail", lambda s, a, f, u, d: gecacht.append(u))
    monkeypatch.setattr(imap_mod, "get_message", lambda *a, **k: geholt.append(1) or dict(live))
    schalter(sec_unsubscribe=True)
    r = client.get(f"/api/v1/mail/{account}/messages/9?folder=INBOX", headers=admin)
    assert r.status_code == 200, r.text
    assert geholt == [1] and gecacht == ["9"]                                       # live geholt und neu gecacht
    assert r.json()["unsubscribe"]["host"] == "shop.example"


def test_abmelden_nur_mit_schalter(client, admin, account, schalter, monkeypatch):
    monkeypatch.setattr(mail_api, "_message_detail", lambda *a, **k: dict(DETAIL_NEWSLETTER))
    gesendet = []
    monkeypatch.setattr(dav_client, "post_pinned_form", lambda url, data, **kw: gesendet.append((url, data)) or httpx.Response(200))
    url = f"/api/v1/mail/{account}/messages/9/unsubscribe?folder=INBOX"
    assert client.post(url, headers=admin).status_code == 403                     # Schalter aus
    schalter(sec_unsubscribe=True)
    r = client.post(url, headers=admin)
    assert r.status_code == 200 and r.json() == {"ok": True, "status": 200}
    assert gesendet == [("https://shop.example/u/abc123", {"List-Unsubscribe": "One-Click"})]


def test_mail_ansicht_zeigt_abmelden_nur_mit_schalter(client, admin, account, schalter, monkeypatch):
    monkeypatch.setattr(mail_api, "_message_detail", lambda *a, **k: {**DETAIL_NEWSLETTER, "subject": "N", "from": "s@shop.example",
                                                                      "date": "", "seen": False, "flagged": False,
                                                                      "to": [], "text": "", "html": "", "attachments": []})
    url = f"/api/v1/mail/{account}/messages/9?folder=INBOX"
    assert client.get(url, headers=admin).json()["unsubscribe"] is None
    schalter(sec_unsubscribe=True)
    assert client.get(url, headers=admin).json()["unsubscribe"]["host"] == "shop.example"


def test_abmelden_nie_ins_heimnetz(monkeypatch):
    monkeypatch.setattr(dav_client, "_resolve_validated", lambda url, **k: ("192.168.1.20", "router.example", 443))
    with pytest.raises(DavUrlError):
        dav_client.post_pinned_form("https://router.example/u", {"List-Unsubscribe": "One-Click"})


# --- ClamAV ------------------------------------------------------------------------

class _FakeClamd:
    """Echter TCP-Server mit dem clamd-INSTREAM-Protokoll (EICAR = Virus)."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._lauf, daemon=True).start()

    def _lauf(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                cmd = b""
                while not cmd.endswith(b"\0"):
                    cmd += conn.recv(1)
                if cmd == b"zVERSION\0":
                    conn.sendall(b"ClamAV 1.5.4/1/test\0")
                    continue
                daten = b""
                while True:
                    laenge = struct.unpack("!L", self._genau(conn, 4))[0]
                    if laenge == 0:
                        break
                    daten += self._genau(conn, laenge)
                conn.sendall(b"stream: Eicar-Test-Signature FOUND\0" if b"EICAR" in daten else b"stream: OK\0")

    @staticmethod
    def _genau(conn, n):
        buf = b""
        while len(buf) < n:
            buf += conn.recv(n - len(buf))
        return buf


@pytest.fixture()
def clamd(monkeypatch):
    srv = _FakeClamd()
    monkeypatch.setattr(get_settings(), "clamav", f"127.0.0.1:{srv.port}")
    yield srv
    srv.sock.close()


def test_clamav_erkennt_eicar_und_sauberes(clamd):
    assert scan_mod.scan_bytes(EICAR) == ("infected", "Eicar-Test-Signature")
    assert scan_mod.scan_bytes(b"ganz normal" * 50000) == ("clean", "")      # mehrere 64-KiB-Pakete
    assert scan_mod.clamav_version() == "ClamAV 1.5.4/1/test"


def test_clamav_sagt_nie_sauber_ohne_pruefung(monkeypatch):
    monkeypatch.setattr(get_settings(), "clamav", "127.0.0.1:1")              # niemand hoert zu
    assert scan_mod.scan_bytes(b"x")[0] == "error"
    monkeypatch.setattr(get_settings(), "clamav", "")
    assert scan_mod.scan_bytes(b"x")[0] == "error"
    monkeypatch.setattr(get_settings(), "clamav", "127.0.0.1:1")
    monkeypatch.setattr(scan_mod, "_CLAM_MAX", 3)
    assert scan_mod.scan_bytes(b"zu gross")[0] == "skipped"
    assert scan_mod.scan_message(b"zu gross")[0] == "skipped"


def _anhang(monkeypatch, daten: bytes):
    monkeypatch.setattr(imap_mod, "get_attachment", lambda *a, **k: ("rechnung.exe", "application/octet-stream", daten))


def _rfc822_with_attachment(payload: bytes) -> bytes:
    """Synthetische MIME-Mail; Anhänge werden wie im echten Verkehr base64 kodiert."""
    msg = EmailMessage()
    msg["From"] = "sender@example.com"
    msg["To"] = "recipient@example.com"
    msg["Subject"] = "Synthetischer Test"
    msg.set_content("Hallo")
    msg.add_attachment(payload, maintype="application", subtype="octet-stream", filename="test.bin")
    return msg.as_bytes()


class _ExportBox:
    """Kleiner IMAP-Ersatz fuer den realen iter_mbox-Generator."""

    def __init__(self, raws: list[bytes]):
        self.raws = raws

    def uids(self):
        return [str(i + 1) for i in range(len(self.raws))]

    def fetch(self, *args, **kwargs):
        return [SimpleNamespace(uid=str(i + 1), obj=message_from_bytes(raw), date=None)
                for i, raw in enumerate(self.raws)]


class _BlockExportBox:
    """Liefert bei jedem fetch den naechsten vorbereiteten Exportblock."""

    def __init__(self, blocks: list[list[bytes]]):
        self.blocks = blocks
        self.fetch_index = 0

    def uids(self):
        return [str(i + 1) for i in range(sum(len(block) for block in self.blocks))]

    def fetch(self, *args, **kwargs):
        block = self.blocks[self.fetch_index % len(self.blocks)]
        self.fetch_index += 1
        return [SimpleNamespace(uid=str(i + 1), obj=message_from_bytes(raw), date=None)
                for i, raw in enumerate(block)]


class _MessageExportBox:
    """IMAP-Ersatz fuer bereits vorbereitete Nachrichtenobjekte."""

    def __init__(self, messages):
        self.messages = messages

    def uids(self):
        return [str(i + 1) for i in range(len(self.messages))]

    def fetch(self, *args, **kwargs):
        return self.messages


class _MessageBlockExportBox:
    """Wie _BlockExportBox, aber mit bereits vorbereiteten Nachrichten."""

    def __init__(self, blocks):
        self.blocks = blocks
        self.fetch_index = 0

    def uids(self):
        return [str(i + 1) for i in range(sum(len(block) for block in self.blocks))]

    def fetch(self, *args, **kwargs):
        block = self.blocks[self.fetch_index % len(self.blocks)]
        self.fetch_index += 1
        return block


def _unlesbare_nachricht():
    def kaputt():
        raise RuntimeError("synthetisch unlesbar")
    return SimpleNamespace(obj=SimpleNamespace(as_bytes=kaputt), date=None)


def _mbox_test_raws(count: int = 51) -> list[bytes]:
    return [f"Subject: block-{i}\r\n\r\ninhalt-{i}".encode() for i in range(count)]


def test_download_mit_virenscan(client, admin, account, schalter, clamd, monkeypatch):
    url = f"/api/v1/mail/{account}/messages/7/attachments/0?folder=INBOX"
    _anhang(monkeypatch, EICAR)
    assert client.get(url, headers=admin).status_code == 200                   # Schalter aus: kein Scan
    schalter(sec_virus_scan=True)
    r = client.get(url, headers=admin)
    assert r.status_code == 403 and "Eicar-Test-Signature" in r.json()["detail"]
    _anhang(monkeypatch, b"harmlos")
    r = client.get(url, headers=admin)
    assert r.status_code == 200 and r.headers["x-selfmailer-scan"] == "clean"


@pytest.mark.parametrize("befund,erwartet", [("infected", 403), ("error", 503), ("skipped", 503)])
def test_download_ungeprueft_bei_jedem_nicht_sauberen_befund_gesperrt(
        client, admin, account, schalter, monkeypatch, befund, erwartet):
    schalter(sec_virus_scan=True)
    monkeypatch.setattr(get_settings(), "clamav", "127.0.0.1:1")
    monkeypatch.setattr(scan_mod, "scan_bytes", lambda data: (befund, "synthetisch"))
    _anhang(monkeypatch, b"harmlos")
    url = f"/api/v1/mail/{account}/messages/7/attachments/0?folder=INBOX"
    # Ohne den entfernten Parameter: gesperrt mit maschinenlesbarem Grund.
    r = client.get(url, headers=admin)
    assert r.status_code == erwartet
    assert "x-selfmailer-scan" not in r.headers
    body = r.json()
    assert body["scan_reason"] == scan_mod.reason_for(befund, "synthetisch")
    assert body["scan_status"] == befund
    assert body["detail"]
    # Der alte "ungeprueft"-Parameter wird bei aktivem Schutz mit 400 abgelehnt.
    r = client.get(url + "&ungeprueft=true", headers=admin)
    assert r.status_code == 400
    assert "ungeprueft" in r.json()["detail"] and "entfernt" in r.json()["detail"]
    assert "x-selfmailer-scan" not in r.headers


def test_ungeprueft_parameter_ohne_schutz_wirkungslos(client, admin, account, schalter, monkeypatch):
    # Ohne aktiven Schutz ist der entfernte Parameter wirkungslos: normaler Download.
    schalter(sec_virus_scan=False)
    monkeypatch.setattr(get_settings(), "clamav", "")
    _anhang(monkeypatch, b"harmlos")
    url = f"/api/v1/mail/{account}/messages/7/attachments/0?folder=INBOX"
    assert client.get(url, headers=admin).status_code == 200
    assert client.get(url + "&ungeprueft=true", headers=admin).status_code == 200
    assert client.get(url + "&ungeprueft=false", headers=admin).status_code == 200
    # Ungueltige/leere Werte werden unabhaengig vom Schutz mit 422 abgelehnt.
    assert client.get(url + "&ungeprueft=abc", headers=admin).status_code == 422
    assert client.get(url + "&ungeprueft=", headers=admin).status_code == 422


def test_ungeprueft_nur_true_wird_abgelehnt_rest_laeuft_durch_den_scan(
        client, admin, account, schalter, monkeypatch):
    # Mit aktivem Schutz: nur ein tatsaechlich verlangter ungepruefter
    # Download (true) wird mit 400 abgelehnt. false und fehlend laufen wie
    # der Normalfall durch den Scan; leere/ungueltige Werte erhalten wie
    # bisher 422 von der Validierung.
    schalter(sec_virus_scan=True)
    monkeypatch.setattr(get_settings(), "clamav", "127.0.0.1:1")
    _anhang(monkeypatch, b"harmlos")
    url = f"/api/v1/mail/{account}/messages/7/attachments/0?folder=INBOX"
    monkeypatch.setattr(scan_mod, "scan_bytes", lambda data: ("clean", ""))
    for suffix in ("", "&ungeprueft=false"):
        r = client.get(url + suffix, headers=admin)
        assert r.status_code == 200, suffix
        assert r.headers["x-selfmailer-scan"] == "clean", suffix
    for suffix in ("&ungeprueft=", "&ungeprueft=abc"):
        assert client.get(url + suffix, headers=admin).status_code == 422, suffix
    for suffix in ("&ungeprueft=true", "&ungeprueft=True", "&ungeprueft=1"):
        r = client.get(url + suffix, headers=admin)
        assert r.status_code == 400, suffix
        assert "ungeprueft" in r.json()["detail"] and "entfernt" in r.json()["detail"]
        assert "x-selfmailer-scan" not in r.headers
    # false darf die Sperre nicht umgehen; ungueltige Werte bleiben 422.
    monkeypatch.setattr(scan_mod, "scan_bytes", lambda data: ("infected", "synthetisch"))
    for suffix in ("", "&ungeprueft=false"):
        r = client.get(url + suffix, headers=admin)
        assert r.status_code == 403, suffix
        assert r.json()["scan_reason"] == "infected"
        assert r.json()["scan_status"] == "infected"
    for suffix in ("&ungeprueft=", "&ungeprueft=abc"):
        assert client.get(url + suffix, headers=admin).status_code == 422, suffix
    assert client.get(url + "&ungeprueft=true", headers=admin).status_code == 400


@pytest.mark.parametrize("befund,sig,reason,code,text", [
    ("infected", "Eicar-Test-Signature", "infected", 403, "Virus gefunden"),
    ("error", "ClamAV nicht erreichbar (ConnectError)", "scanner_unreachable", 503, "Virenscanner nicht erreichbar"),
    ("error", "ClamAV nicht eingerichtet", "scanner_unreachable", 503, "Virenscanner nicht erreichbar"),
    ("error", "stream: ERROR", "scanner_error", 503, "Virenscanner-Fehler"),
    ("error", "unbekannter Scanner-Zustand", "scanner_error", 503, "Virenscanner-Fehler"),
    ("skipped", "zu gross fuer den Virenscan", "too_large", 503, "Datei zu groß zum Virenscan"),
    ("error", "MIME-Struktur nicht prüfbar", "not_readable", 503, "Datei nicht lesbar"),
    ("error", "Nachricht nicht prüfbar", "not_readable", 503, "Datei nicht lesbar"),
])
def test_download_gruende_sind_maschinenlesbar(
        client, admin, account, schalter, monkeypatch, befund, sig, reason, code, text):
    schalter(sec_virus_scan=True)
    monkeypatch.setattr(get_settings(), "clamav", "127.0.0.1:1")
    monkeypatch.setattr(scan_mod, "scan_bytes", lambda data: (befund, sig))
    _anhang(monkeypatch, b"harmlos")
    url = f"/api/v1/mail/{account}/messages/7/attachments/0?folder=INBOX"
    r = client.get(url, headers=admin)
    assert r.status_code == code
    body = r.json()
    assert body["scan_reason"] == reason
    assert body["scan_status"] == befund
    assert text in body["detail"]


def test_reason_for_unbekanntes_ist_nie_clean():
    # unknown/other werden als error behandelt, niemals als clean freigegeben.
    assert scan_mod.reason_for("clean", "") == "clean"
    assert scan_mod.reason_for("infected", "x") == "infected"
    assert scan_mod.reason_for("skipped", "x") == "too_large"
    assert scan_mod.reason_for("unbekannt", "") == "scanner_error"
    assert scan_mod.reason_for("other", "irgendwas") == "scanner_error"
    assert scan_mod.reason_for("error", "") == "scanner_error"


def test_nachrichtenscan_erkennt_base64_anhang_und_saubere_mail(clamd):
    # Der Rohtext enthaelt EICAR hier nur base64-kodiert; der dekodierte Teil
    # muss deshalb den Fund trotzdem ausloesen.
    assert scan_mod.scan_message(_rfc822_with_attachment(EICAR)) == (
        "infected", "Eicar-Test-Signature")
    assert scan_mod.scan_message(_rfc822_with_attachment(b"harmlos")) == ("clean", "")


@pytest.mark.parametrize("roh_status", ["error", "skipped"])
def test_nachrichtenscan_teilpruefung_nach_rohtext_fehler_erkennt_eicar(monkeypatch, roh_status):
    roh = _rfc822_with_attachment(EICAR)
    gescannt = []

    def fake_scan(data):
        gescannt.append(data)
        if data == roh:
            return roh_status, "Rohtext"
        if data == EICAR:
            return "infected", "Eicar-Test-Signature"
        return "clean", ""

    monkeypatch.setattr(scan_mod, "scan_bytes", fake_scan)
    assert scan_mod.scan_message(roh) == ("infected", "Eicar-Test-Signature")
    assert EICAR in gescannt


@pytest.mark.parametrize("roh_status", ["error", "skipped"])
def test_nachrichtenscan_rohtext_fehler_bleibt_bei_sauberen_teilen(monkeypatch, roh_status):
    payload = b"harmlos"
    roh = _rfc822_with_attachment(payload)
    gescannt = []

    def fake_scan(data):
        gescannt.append(data)
        if data == roh:
            return roh_status, "Rohtext"
        return "clean", ""

    monkeypatch.setattr(scan_mod, "scan_bytes", fake_scan)
    assert scan_mod.scan_message(roh) == (roh_status, "Rohtext")
    assert payload in gescannt


@pytest.mark.parametrize("zeichen,fehlerbehandlung", [
    ("\x80\udc80", "surrogateescape"),
    ("\ud800", "surrogatepass"),
    ("\x80\udc80\ud800", "surrogatepass"),
])
def test_nachrichtenscan_string_umwandlung_ist_verlustfrei(monkeypatch, zeichen, fehlerbehandlung):
    roh = "Subject: synthetisch\r\n\r\n8bit=" + zeichen
    gescannt = []

    def fake_scan(data):
        gescannt.append(data)
        return "clean", ""

    monkeypatch.setattr(scan_mod, "scan_bytes", fake_scan)
    assert scan_mod.scan_message(roh) == ("clean", "")
    erwartet = roh.encode("utf-8", fehlerbehandlung)
    assert gescannt[0] == erwartet
    assert erwartet.decode("utf-8", fehlerbehandlung) == roh


@pytest.mark.parametrize("roh", [
    "Subject: synthetisch\r\n\r\nHallo",
    b"Subject: synthetisch\r\n\r\nHallo",
])
def test_nachrichtenscan_normale_string_und_bytes_unveraendert(monkeypatch, roh):
    gescannt = []
    monkeypatch.setattr(scan_mod, "scan_bytes", lambda data: gescannt.append(data) or ("clean", ""))
    assert scan_mod.scan_message(roh) == ("clean", "")
    assert gescannt[0] == (roh.encode("utf-8") if isinstance(roh, str) else roh)


def test_nachrichtenscan_infizierter_string_mit_surrogate_bleibt_gesperrt(monkeypatch):
    roh = "Subject: synthetisch\r\n\r\n" + EICAR.decode("ascii") + "\udc80"
    monkeypatch.setattr(
        scan_mod, "scan_bytes",
        lambda data: ("infected", "synthetisch") if b"EICAR" in data else ("clean", ""),
    )
    assert scan_mod.scan_message(roh) == ("infected", "synthetisch")


def test_nachrichtenscan_nicht_lesbare_struktur_ist_fehler(monkeypatch):
    monkeypatch.setattr(scan_mod, "scan_bytes", lambda data: ("clean", ""))

    def kaputt(raw):
        raise ValueError("synthetischer Parserfehler")

    monkeypatch.setattr(scan_mod, "message_from_bytes", kaputt)
    assert scan_mod.scan_message(b"Subject: synthetisch\r\n\r\nHallo")[0] == "error"


@pytest.mark.parametrize("roh", [
    b"From: a@example.com\r\nContent-Type: application/octet-stream\r\n"
    b"Content-Transfer-Encoding: base64\r\nContent-Disposition: attachment; filename=\"x\"\r\n\r\nYQ",
    b"From: a@example.com\r\nContent-Type: text/plain\r\nContent-Transfer-Encoding: x-unbekannt\r\n\r\nHallo",
    b"From: a@example.com\r\nContent-Type: multipart/mixed; boundary=\"x\"\r\n\r\n--x\r\nContent-Type: text/plain\r\n\r\nHallo",
])
def test_nachrichtenscan_kaputte_mime_ist_fehler(monkeypatch, roh):
    monkeypatch.setattr(scan_mod, "scan_bytes", lambda data: ("clean", ""))
    assert scan_mod.scan_message(roh)[0] == "error"


def test_raw_download_mit_virenscan_nur_nach_pruefung(client, admin, account, schalter, clamd, monkeypatch):
    schalter(sec_virus_scan=True)
    url = f"/api/v1/mail/{account}/messages/7/raw?folder=INBOX"
    monkeypatch.setattr(imap_mod, "get_raw",
                        lambda *a, **k: _rfc822_with_attachment(EICAR).decode("ascii"))
    assert client.get(url, headers=admin).status_code == 403

    sauber = _rfc822_with_attachment(b"harmlos").decode("ascii")
    monkeypatch.setattr(imap_mod, "get_raw", lambda *a, **k: sauber)
    r = client.get(url, headers=admin)
    assert r.status_code == 200
    assert "Synthetischer Test" in r.text


@pytest.mark.parametrize("befund,erwartet", [("infected", 403), ("error", 503), ("skipped", 503)])
def test_raw_download_scanstatus_und_ungeprueft_bleibt_gesperrt(
        client, admin, account, schalter, monkeypatch, befund, erwartet):
    schalter(sec_virus_scan=True)
    monkeypatch.setattr(get_settings(), "clamav", "127.0.0.1:1")
    monkeypatch.setattr(imap_mod, "get_raw", lambda *a, **k: "Subject: synthetisch\r\n\r\nHallo")
    monkeypatch.setattr(scan_mod, "scan_message", lambda raw: (befund, "synthetisch"))
    url = f"/api/v1/mail/{account}/messages/7/raw?folder=INBOX"
    # Der Raw-Endpunkt kannte den Parameter nie: Er wird ignoriert, der Scan
    # greift in beiden Faellen; der Grund ist maschinenlesbar.
    for suffix in ("", "&ungeprueft=true"):
        r = client.get(url + suffix, headers=admin)
        assert r.status_code == erwartet
        assert r.json()["scan_reason"] == scan_mod.reason_for(befund, "synthetisch")
        assert r.json()["scan_status"] == befund


def test_raw_ohne_aktiven_schutz_kein_scan(client, admin, account, schalter, monkeypatch):
    schalter(sec_virus_scan=False)
    monkeypatch.setattr(get_settings(), "clamav", "")
    monkeypatch.setattr(imap_mod, "get_raw", lambda *a, **k: "Subject: synthetisch\r\n\r\nHallo")
    monkeypatch.setattr(scan_mod, "scan_message", lambda raw: pytest.fail("ohne Schutz nicht scannen"))
    url = f"/api/v1/mail/{account}/messages/7/raw?folder=INBOX"
    assert client.get(url, headers=admin).status_code == 200
    schalter(sec_virus_scan=True)  # Schalter an, aber ClamAV nicht konfiguriert
    assert client.get(url, headers=admin).status_code == 200


def test_mbox_export_mit_virenscan_erkennt_base64_anhang(
        client, admin, account, schalter, clamd, monkeypatch):
    schalter(sec_virus_scan=True)
    box = _ExportBox([_rfc822_with_attachment(EICAR)])
    monkeypatch.setattr(imap_mod, "_mailbox", lambda *a, **kw: nullcontext(box))
    r = client.get(f"/api/v1/mail/{account}/export.mbox?folder=INBOX", headers=admin)
    assert r.status_code == 403
    assert b"From MAILER-DAEMON" not in r.content


def test_mbox_export_mit_sauberer_mail(
        client, admin, account, schalter, clamd, monkeypatch):
    schalter(sec_virus_scan=True)
    box = _ExportBox([_rfc822_with_attachment(b"harmlos")])
    monkeypatch.setattr(imap_mod, "_mailbox", lambda *a, **kw: nullcontext(box))
    r = client.get(f"/api/v1/mail/{account}/export.mbox?folder=INBOX", headers=admin)
    assert r.status_code == 200
    assert r.headers["content-length"] == str(len(r.content))
    assert b"From MAILER-DAEMON@selfmailer" in r.content
    assert b"Synthetischer Test" in r.content


@pytest.mark.parametrize("befund,erwartet", [("infected", 403), ("error", 503), ("skipped", 503)])
def test_mbox_export_scanstatus_und_ungeprueft_bleibt_gesperrt(
        client, admin, account, schalter, monkeypatch, befund, erwartet):
    schalter(sec_virus_scan=True)
    monkeypatch.setattr(get_settings(), "clamav", "127.0.0.1:1")
    monkeypatch.setattr(scan_mod, "scan_message", lambda raw: (befund, "synthetisch"))
    box = _ExportBox([b"Subject: synthetisch\r\n\r\nHallo"])
    monkeypatch.setattr(imap_mod, "_mailbox", lambda *a, **kw: nullcontext(box))
    url = f"/api/v1/mail/{account}/export.mbox?folder=INBOX"
    # Auch der Export-Endpunkt kannte den Parameter nie: Scan greift in beiden
    # Faellen; die Fehlermeldung benennt die betroffene Mail eindeutig.
    for suffix in ("", "&ungeprueft=true"):
        r = client.get(url + suffix, headers=admin)
        assert r.status_code == erwartet
        assert b"From MAILER-DAEMON" not in r.content
        body = r.json()
        assert body["scan_reason"] == scan_mod.reason_for(befund, "synthetisch")
        assert body["scan_status"] == befund
        assert "Betreff: synthetisch" in body["detail"]
        assert "UID: 1" in body["detail"]
        assert "Ordner: INBOX" in body["detail"]


def test_mbox_export_nennt_betreff_uid_ordner_absender_und_logs_bleiben_sauber(
        client, admin, account, schalter, clamd, monkeypatch, caplog):
    schalter(sec_virus_scan=True)
    box = _ExportBox([_rfc822_with_attachment(EICAR)])
    monkeypatch.setattr(imap_mod, "_mailbox", lambda *a, **kw: nullcontext(box))
    with caplog.at_level("INFO"):
        r = client.get(f"/api/v1/mail/{account}/export.mbox?folder=INBOX", headers=admin)
    assert r.status_code == 403
    body = r.json()
    assert body["scan_reason"] == "infected" and body["scan_status"] == "infected"
    # Eindeutige Identifikation: mindestens Betreff+UID, zusaetzlich Ordner+Absender.
    detail = body["detail"]
    assert "Betreff: Synthetischer Test" in detail
    assert "UID: 1" in detail
    assert "Ordner: INBOX" in detail
    assert "Absender: sender@example.com" in detail
    assert "Eicar-Test-Signature" in detail
    # Keine privaten Inhalte in den Logs: Betreff und Absender dürfen nicht auftauchen.
    assert "Synthetischer Test" not in caplog.text
    assert "sender@example.com" not in caplog.text


@pytest.mark.parametrize(
    "raw,erwarteter_betreff,erwarteter_absender",
    [
        (
            b"Subject: =?UTF-8?Q?Gr=C3=BC=C3=9Fe_aus_M=C3=BCnchen?=\r\n"
            b"From: =?UTF-8?Q?J=C3=BCrgen_M=C3=BCller?= <juergen@example.de>\r\n\r\nHallo",
            "Grüße aus München",
            "Jürgen Müller <juergen@example.de>",
        ),
        (
            b"Subject: Plain report\r\nFrom: sender@example.com\r\n\r\nHallo",
            "Plain report",
            "sender@example.com",
        ),
        (
            b"Subject: =?x-kaputt?Q?abc?=\r\n"
            b"From: =?x-kaputt?Q?defekt?= <juergen@example.de>\r\n\r\nHallo",
            "=?x-kaputt?Q?abc?=",
            "=?x-kaputt?Q?defekt?= <juergen@example.de>",
        ),
    ],
    ids=["mime-utf8", "ascii", "kaputter-header"],
)
def test_mbox_export_fehlermeldung_dekodiert_header(
        client, admin, account, schalter, monkeypatch,
        raw, erwarteter_betreff, erwarteter_absender):
    schalter(sec_virus_scan=True)
    monkeypatch.setattr(get_settings(), "clamav", "127.0.0.1:1")
    monkeypatch.setattr(scan_mod, "scan_message", lambda raw: ("error", "synthetisch"))
    box = _ExportBox([raw])
    monkeypatch.setattr(imap_mod, "_mailbox", lambda *a, **kw: nullcontext(box))

    r = client.get(f"/api/v1/mail/{account}/export.mbox?folder=INBOX", headers=admin)

    assert r.status_code == 503
    detail = r.json()["detail"]
    assert f"Betreff: {erwarteter_betreff}" in detail
    assert f"Absender: {erwarteter_absender}" in detail
    assert "UID: 1" in detail
    assert "Ordner: INBOX" in detail
    if raw.startswith(b"Subject: =?UTF-8?"):
        assert "=?UTF-8?" not in detail


def test_mbox_export_unlesbare_nachricht_maschinenlesbar(monkeypatch):
    raws = _mbox_test_raws(3)
    messages = [SimpleNamespace(uid=str(i + 1), obj=message_from_bytes(raw), date=None)
                for i, raw in enumerate(raws)]
    messages[1] = _unlesbare_nachricht()
    box = _MessageExportBox(messages)
    monkeypatch.setattr(imap_mod, "_mailbox", lambda *a, **kw: nullcontext(box))
    monkeypatch.setattr(scan_mod, "scan_message", lambda raw: ("clean", ""))
    with pytest.raises(scan_mod.ScanBlocked) as exc:
        b"".join(mail_api._streaming_mbox(None, "pw", 1, "INBOX", 5000))
    assert exc.value.status_code == 503
    assert exc.value.scan_reason == "not_readable"
    assert exc.value.scan_status == "error"
    assert "unlesbare Nachricht" in exc.value.detail


def test_mbox_export_geaenderter_zweitdurchlauf_maschinenlesbar(monkeypatch):
    raws = _mbox_test_raws(3)

    class GeaendertBox(_ExportBox):
        def __init__(self, raws):
            super().__init__(raws)
            self.fetch_index = 0

        def fetch(self, *args, **kwargs):
            index = self.fetch_index
            self.fetch_index += 1
            if index >= 1:
                # Nur im zweiten Durchlauf: Eine neue, nicht gescannte Mail.
                return [SimpleNamespace(uid="9", obj=message_from_bytes(
                    b"Subject: geaendert\r\n\r\nungeprueft"), date=None)]
            return super().fetch(*args, **kwargs)

    box = GeaendertBox(raws)
    monkeypatch.setattr(imap_mod, "_mailbox", lambda *a, **kw: nullcontext(box))
    monkeypatch.setattr(scan_mod, "scan_message", lambda raw: ("clean", ""))
    with pytest.raises(scan_mod.ScanBlocked) as exc:
        b"".join(mail_api._streaming_mbox(None, "pw", 1, "INBOX", 5000))
    assert exc.value.status_code == 503
    assert exc.value.scan_reason == "export_changed"
    assert "Betreff: geaendert" in exc.value.detail and "UID: 9" in exc.value.detail


def test_mbox_ohne_aktiven_schutz_bleibt_unveraendert(client, admin, account, schalter, monkeypatch):
    schalter(sec_virus_scan=False)
    monkeypatch.setattr(get_settings(), "clamav", "")
    aufrufe = []

    def fake_iter(*args, **kwargs):
        aufrufe.append(kwargs)
        return iter([b"normal-export"])

    monkeypatch.setattr(imap_mod, "iter_mbox", fake_iter)
    monkeypatch.setattr(scan_mod, "scan_message", lambda raw: pytest.fail("ohne Schutz nicht scannen"))
    url = f"/api/v1/mail/{account}/export.mbox?folder=INBOX"
    r = client.get(url, headers=admin)
    assert r.status_code == 200 and r.content == b"normal-export"
    schalter(sec_virus_scan=True)  # Schalter an, aber ClamAV nicht konfiguriert
    r = client.get(url, headers=admin)
    assert r.status_code == 200 and r.content == b"normal-export"
    assert all("scan" not in kwargs for kwargs in aufrufe)


def test_iter_mbox_scan_prueft_jeden_block_vor_seinem_chunk(monkeypatch):
    raws = _mbox_test_raws()
    box = _BlockExportBox([raws[:50], raws[50:]])
    monkeypatch.setattr(imap_mod, "_mailbox", lambda *a, **kw: nullcontext(box))
    gescannt = []
    chunks = imap_mod.iter_mbox(None, "pw", scan=lambda raw, meta: gescannt.append(raw))

    erster = next(chunks)
    assert len(gescannt) == 50
    assert b"block-0" in erster and b"block-49" in erster
    assert b"block-50" not in erster
    zweiter = next(chunks)
    assert len(gescannt) == 51
    assert b"block-50" in zweiter
    with pytest.raises(StopIteration):
        next(chunks)

    # Ohne Scan bleibt die bisherige Ausgabe pro Nachricht unveraendert.
    box_ohne_scan = _BlockExportBox([raws[:50], raws[50:]])
    monkeypatch.setattr(imap_mod, "_mailbox", lambda *a, **kw: nullcontext(box_ohne_scan))
    assert len(list(imap_mod.iter_mbox(None, "pw"))) == 51


def test_mbox_spaeterer_scanfehler_bricht_stream_ab(
        client, admin, account, schalter, monkeypatch):
    schalter(sec_virus_scan=True)
    monkeypatch.setattr(get_settings(), "clamav", "127.0.0.1:1")
    raws = _mbox_test_raws()
    box = _BlockExportBox([raws[:50], raws[50:]])
    monkeypatch.setattr(imap_mod, "_mailbox", lambda *a, **kw: nullcontext(box))
    aufrufe = 0

    def fake_scan(raw):
        nonlocal aufrufe
        aufrufe += 1
        if aufrufe == 51:
            return ("error", "synthetisch")
        return ("clean", "")

    monkeypatch.setattr(scan_mod, "scan_message", fake_scan)
    # Nicht werfender TestClient: So ist sichtbar, ob die Middleware nach
    # Antwortstart einen sauberen 200-Body statt eines Fehlers erzeugt.
    asgi_client = TestClient(asgi_app, raise_server_exceptions=False)
    try:
        r = asgi_client.get(f"/api/v1/mail/{account}/export.mbox?folder=INBOX", headers=admin)
    finally:
        asgi_client.close()

    assert r.status_code == 503
    assert b"From MAILER-DAEMON" not in r.content
    # Kein mbox-Rohdaten-Leck: Die Antwort ist der JSON-Fehler mit Grund und
    # Mail-Identifikation (Betreff der gesperrten Mail ist ABSICHT).
    body = r.json()
    assert body["scan_reason"] == "scanner_error" and body["scan_status"] == "error"
    assert "Betreff: block-50" in body["detail"]
    assert aufrufe == 51


def test_mbox_zweiblock_export_nach_vollstaendigem_scan(monkeypatch):
    raws = _mbox_test_raws()
    box = _BlockExportBox([raws[:50], raws[50:]])
    monkeypatch.setattr(imap_mod, "_mailbox", lambda *a, **kw: nullcontext(box))
    gescannt = []

    def fake_scan(raw):
        gescannt.append(raw)
        return ("clean", "")

    monkeypatch.setattr(scan_mod, "scan_message", fake_scan)
    headers = {}
    payload = b"".join(mail_api._streaming_mbox(
        None, "pw", 1, "INBOX", 5000, response_headers=headers,
    ))

    assert b"block-0" in payload and b"block-49" in payload
    assert b"block-50" in payload
    assert headers["Content-Length"] == str(len(payload))
    # Der zweite IMAP-Durchlauf vergleicht nur Hashes und scannt nicht erneut.
    assert len(gescannt) == 51


def test_mbox_geaenderter_zweitdurchlauf_echter_http_abbruch(
        client, admin, account, schalter, monkeypatch):
    schalter(sec_virus_scan=True)
    monkeypatch.setattr(get_settings(), "clamav", "127.0.0.1:1")
    raws = _mbox_test_raws()

    class GeaendertBox(_BlockExportBox):
        def fetch(self, *args, **kwargs):
            index = self.fetch_index
            self.fetch_index += 1
            block = self.blocks[index % len(self.blocks)]
            if index >= len(self.blocks) and index % len(self.blocks) == 1:
                # Nur im zweiten Durchlauf: Eine neue, nicht gescannte Mail.
                block = [b"Subject: geaendert\r\n\r\nungeprueft"] + block[1:]
            return [SimpleNamespace(obj=message_from_bytes(raw), date=None) for raw in block]

    box = GeaendertBox([raws[:50], raws[50:]])
    monkeypatch.setattr(imap_mod, "_mailbox", lambda *a, **kw: nullcontext(box))
    gescannt = []
    monkeypatch.setattr(scan_mod, "scan_message", lambda raw: gescannt.append(raw) or ("clean", ""))

    import time
    import uvicorn

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(uvicorn.Config(
        asgi_app, host="127.0.0.1", port=port,
        log_level="critical", access_log=False,
    ))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    body = bytearray()
    erwartete_laenge = 0
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started
        with httpx.Client(timeout=10) as net:
            with pytest.raises(httpx.RemoteProtocolError):
                with net.stream(
                    "GET",
                    f"http://127.0.0.1:{port}/api/v1/mail/{account}/export.mbox?folder=INBOX",
                    headers=admin,
                ) as r:
                    assert r.status_code == 200
                    erwartete_laenge = int(r.headers["content-length"])
                    for chunk in r.iter_bytes():
                        body.extend(chunk)
        assert 0 < len(body) < erwartete_laenge
        assert b"block-0" in body                  # bereits geprüft
        assert b"block-50" not in body and b"geaendert" not in body
        assert len(gescannt) == 51                 # nur der erste Durchlauf scannt
    finally:
        server.should_exit = True
        thread.join(5)
    assert not thread.is_alive()


def test_mbox_spaeterer_zweitdurchlauf_fehler_kein_sauberes_eof(
        client, admin, account, schalter, monkeypatch):
    # ASGI-Ebene: Ein ScanBlocked NACH Antwortstart (zweiter Durchlauf geaendert)
    # darf nicht als normale 200-Antwort oder als angeblicher JSON-Fehlerbody
    # enden. Gemessen: Starlette kann den registrierten Handler nach Antwortstart
    # nicht mehr ausliefern und wirft "response already started"; die Ursache
    # bleibt der ScanBlocked mit dem konkreten Grund. Der fuer Clients sichtbare
    # HTTP-Abbruch wird in test_mbox_geaenderter_zweitdurchlauf_echter_http_
    # abbruch mit echtem uvicorn/httpx gemessen.
    schalter(sec_virus_scan=True)
    monkeypatch.setattr(get_settings(), "clamav", "127.0.0.1:1")
    raws = _mbox_test_raws()

    class GeaendertBox(_BlockExportBox):
        def fetch(self, *args, **kwargs):
            index = self.fetch_index
            self.fetch_index += 1
            block = self.blocks[index % len(self.blocks)]
            if index >= len(self.blocks) and index % len(self.blocks) == 1:
                # Nur im zweiten Durchlauf, zweitem Block: ungepruefte Aenderung.
                block = [b"Subject: geaendert\r\n\r\nungeprueft"] + block[1:]
            return [SimpleNamespace(obj=message_from_bytes(raw), date=None) for raw in block]

    box = GeaendertBox([raws[:50], raws[50:]])
    monkeypatch.setattr(imap_mod, "_mailbox", lambda *a, **kw: nullcontext(box))
    monkeypatch.setattr(scan_mod, "scan_message", lambda raw: ("clean", ""))
    asgi_client = TestClient(asgi_app)  # Serverfehler werden nicht geschluckt
    try:
        with pytest.raises(RuntimeError) as exc:
            asgi_client.get(f"/api/v1/mail/{account}/export.mbox?folder=INBOX", headers=admin)
    finally:
        asgi_client.close()
    assert "response already started" in str(exc.value)
    ursache = exc.value.__cause__
    assert isinstance(ursache, scan_mod.ScanBlocked)
    assert ursache.status_code == 503
    assert ursache.scan_reason == "export_changed"


def test_iter_mbox_unlesbarer_datensatz_normal_wird_uebersprungen(monkeypatch):
    raws = [b"Subject: normal-1\r\n\r\nhallo", b"Subject: normal-2\r\n\r\nhallo"]
    gut = [SimpleNamespace(obj=message_from_bytes(raw), date=None) for raw in raws]
    box = _MessageExportBox([gut[0], _unlesbare_nachricht(), gut[1]])
    monkeypatch.setattr(imap_mod, "_mailbox", lambda *a, **kw: nullcontext(box))

    chunks = list(imap_mod.iter_mbox(None, "pw"))
    ausgabe = b"".join(chunks)
    assert len(chunks) == 2
    assert b"normal-1" in ausgabe and b"normal-2" in ausgabe


def test_mbox_unlesbarer_datensatz_im_scan_wird_vor_antwort_503(monkeypatch):
    raws = _mbox_test_raws(51)
    messages = [SimpleNamespace(obj=message_from_bytes(raw), date=None) for raw in raws]
    messages[10] = _unlesbare_nachricht()
    box = _MessageBlockExportBox([messages[:50], messages[50:]])
    monkeypatch.setattr(imap_mod, "_mailbox", lambda *a, **kw: nullcontext(box))
    gescannt = []

    def fake_scan(raw):
        gescannt.append(raw)
        return ("clean", "")

    monkeypatch.setattr(scan_mod, "scan_message", fake_scan)
    with pytest.raises(scan_mod.ScanBlocked) as exc:
        mail_api._streaming_mbox(None, "pw", 1, "INBOX", 5000)
    assert exc.value.status_code == 503
    assert exc.value.scan_reason == "not_readable"
    assert exc.value.scan_status == "error"

    # Der vollständige Prüfdurchlauf läuft vor Response-Start. Lesbare
    # Geschwister werden geprüft, aber kein Teildownload als erfolgreich ausgegeben.
    assert len(gescannt) == 50
    assert any(b"block-0" in raw for raw in gescannt)
    assert any(b"block-50" in raw for raw in gescannt)
    assert not any(b"block-10" in raw for raw in gescannt)


def test_befunde_in_der_mail_ansicht(client, admin, account, schalter, monkeypatch):
    scan_mod.record(account, "<v1@x.de>", [(0, "a.pdf", "clean", ""), (1, "b.exe", "infected", "Eicar-Test-Signature")])
    monkeypatch.setattr(mail_api, "_message_detail", lambda *a, **k: {
        "uid": "3", "folder": "Spam", "message_id": "<v1@x.de>", "subject": "", "from": "", "date": "",
        "seen": False, "flagged": False, "to": [], "text": "", "html": "", "attachments": []})
    url = f"/api/v1/mail/{account}/messages/3?folder=Spam"
    assert client.get(url, headers=admin).json()["virus"] == []                 # Schalter aus
    schalter(sec_virus_scan=True)
    assert client.get(url, headers=admin).json()["virus"] == [
        {"index": 1, "filename": "b.exe", "status": "infected", "signature": "Eicar-Test-Signature",
         "reason": "infected"}]
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM attachmentscan WHERE mail_key = '<v1@x.de>'"))


# --- Pruefung beim Eintreffen -------------------------------------------------------

def _msg(uid, *, anhaenge=(), gelesen=False, mid=None):
    return SimpleNamespace(
        uid=uid, size_rfc822=1000, flags=(imap_mod.SEEN,) if gelesen else (),
        attachments=[SimpleNamespace(filename=n, payload=p) for n, p in anhaenge],
        obj=SimpleNamespace(get=lambda k, d="": (mid or f"<{uid}@x.de>") if k == "Message-ID" else d,
                            as_bytes=lambda: b"Subject: x\r\n\r\nhallo"),
    )


class _PruefBox:
    def __init__(self, mails):
        self.mails = mails
        self.verschoben = []

    def fetch(self, *a, **kw):
        return self.mails

    def move(self, uids, ziel):
        self.verschoben.append((list(uids), ziel))


def test_eintreffen_virus_und_spam_in_den_spam_ordner(account, clamd, monkeypatch):
    mails = [_msg("1", anhaenge=[("ok.pdf", b"sauber")]),
             _msg("2", anhaenge=[("boese.exe", EICAR)]),
             _msg("3", gelesen=True),
             _msg("4")]
    box = _PruefBox(mails)
    monkeypatch.setattr(imap_mod, "_mailbox", lambda *a, **kw: nullcontext(box))
    monkeypatch.setattr(imap_mod, "_spam_folder", lambda b: "Spam")
    monkeypatch.setattr(get_settings(), "rspamd_url", "http://rspamd.local:11333")
    spam_uids = {"3"}
    # Welche Mail gerade bewertet wird, ueber die Reihenfolge der Mails ermitteln.
    reihenfolge = iter(["1", "3", "4"])          # "2" wird wegen Virus nicht mehr bewertet
    monkeypatch.setattr(scan_mod, "rspamd_check", lambda raw, headers=None: scan_mod.SpamUrteil(is_spam=next(reihenfolge) in spam_uids))
    erg = scan_mod.inspect_new(_konto(account), "pw", "INBOX", ["1", "2", "3", "4"], virus=True, spam=True)
    assert erg["moved"] == ["2", "3"] and erg["virus"] == 1 and erg["spam"] == 1
    assert erg["moved_unseen"] == 1                       # 2 ungelesen, 3 war gelesen
    assert box.verschoben == [(["2", "3"], "Spam")]
    with Session(engine) as s:
        befunde = s.exec(select(AttachmentScan).where(AttachmentScan.account_id == account)).all()
    assert {(b.mail_key, b.status) for b in befunde} >= {("<1@x.de>", "clean"), ("<2@x.de>", "infected")}
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM attachmentscan WHERE account_id = :a"), {"a": account})


def test_eintreffen_ohne_spam_ordner_bleibt_alles_liegen(account, clamd, monkeypatch):
    box = _PruefBox([_msg("2", anhaenge=[("boese.exe", EICAR)])])
    monkeypatch.setattr(imap_mod, "_mailbox", lambda *a, **kw: nullcontext(box))
    monkeypatch.setattr(imap_mod, "_spam_folder", lambda b: None)
    erg = scan_mod.inspect_new(_konto(account), "pw", "INBOX", ["2"], virus=True, spam=False)
    assert erg["moved"] == [] and box.verschoben == []
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM attachmentscan WHERE account_id = :a"), {"a": account})


def test_eintreffen_ohne_dienste_tut_nichts(account, monkeypatch):
    monkeypatch.setattr(get_settings(), "clamav", "")
    monkeypatch.setattr(get_settings(), "rspamd_url", "")
    monkeypatch.setattr(imap_mod, "_mailbox", lambda *a, **kw: pytest.fail("keine Verbindung noetig"))
    assert scan_mod.inspect_new(_konto(account), "pw", "INBOX", ["1"], virus=True, spam=True)["moved"] == []


def test_scheduler_prueft_vor_liste_und_push(account, schalter, monkeypatch):
    res = {"new": 3, "new_uids": ["7", "8", "9"], "unseen": 5}
    assert scheduler._neue_pruefen(_konto(account), "pw", res) is res             # Schalter aus
    schalter(sec_virus_scan=True)
    monkeypatch.setattr(scan_mod, "inspect_new", lambda *a, **k: {"moved": ["8"], "moved_unseen": 1, "virus": 1, "spam": 0})
    entfernt = []
    monkeypatch.setattr(scheduler.cache_mod, "remove_uids", lambda s, aid, folder, uids, **k: entfernt.append((folder, uids)))
    neu = scheduler._neue_pruefen(_konto(account), "pw", res)
    assert neu["new_uids"] == ["7", "9"] and neu["new"] == 2 and neu["unseen"] == 4
    assert entfernt == [("INBOX", ["8"])]


def test_scheduler_pruefung_ist_nie_fatal(account, schalter, monkeypatch):
    schalter(sec_spam_filter=True)

    def kaputt(*a, **k):
        raise TimeoutError("synthetisch")

    monkeypatch.setattr(scan_mod, "inspect_new", kaputt)
    res = {"new": 1, "new_uids": ["7"], "unseen": 1}
    assert scheduler._neue_pruefen(_konto(account), "pw", res) == res


# --- rspamd -------------------------------------------------------------------------

def test_rspamd_urteil(monkeypatch):
    monkeypatch.setattr(get_settings(), "rspamd_url", "http://rspamd.local:11333")
    antworten = {"add header": True, "rewrite subject": True, "reject": True, "no action": False, "greylist": False}
    for action, spam in antworten.items():
        monkeypatch.setattr(scan_mod.httpx, "post", lambda url, **k: httpx.Response(
            200, json={"action": action, "score": 9.5, "required_score": 15}, request=httpx.Request("POST", url)))
        u = scan_mod.rspamd_check(b"raw")
        assert u.is_spam is spam, action
    monkeypatch.setattr(scan_mod.httpx, "post", lambda url, **k: (_ for _ in ()).throw(httpx.ConnectError("weg")))
    assert scan_mod.rspamd_check(b"raw") is None                                  # nicht bewertet != kein Spam


def test_spam_knopf_lernt(account, monkeypatch):
    monkeypatch.setattr(get_settings(), "rspamd_controller_url", "http://rspamd.local:11334")
    monkeypatch.setattr(get_settings(), "rspamd_password", "geheim")
    gelernt = []
    monkeypatch.setattr(scan_mod, "rspamd_learn", lambda raw, spam: gelernt.append(spam) or True)
    box = SimpleNamespace(fetch=lambda *a, **k: [_msg("5")])
    monkeypatch.setattr(imap_mod, "_mailbox", lambda *a, **kw: nullcontext(box))
    monkeypatch.setattr(imap_mod, "_spam_folder", lambda b: "Spam")
    monkeypatch.setattr(imap_mod, "_trash_folder", lambda b, cur: "Trash")
    acc = _konto(account)
    assert scan_mod.learn_after_move(acc, "pw", ["<5@x.de>"], "INBOX", "Spam") == 1      # -> Spam
    assert scan_mod.learn_after_move(acc, "pw", ["<5@x.de>"], "Spam", "INBOX") == 1      # zurueck -> kein Spam
    assert scan_mod.learn_after_move(acc, "pw", ["<5@x.de>"], "Spam", "Trash") == 0      # Papierkorb: kein Signal
    assert scan_mod.learn_after_move(acc, "pw", ["<5@x.de>"], "INBOX", "Archiv") == 0
    assert scan_mod.learn_after_move(acc, "pw", ['<x"\r\nA1 LOGOUT@y>'], "INBOX", "Spam") == 0   # kaputte Message-ID
    assert gelernt == [True, False]
