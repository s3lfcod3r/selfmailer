"""Scam-Schutz (1.99.0): Absender-Kontext fuer rspamd, Grenzbereich, strenger Modus."""
from __future__ import annotations

from contextlib import nullcontext
from email import message_from_string
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import text
from sqlmodel import Session

from app.core.config import get_settings
from app.core.db import engine
from app.mail import imap as imap_mod
from app.mail import scan as scan_mod
from app.mail import spam_context
from app.mail import strict as strict_mod
from app.models import CachedMessage, Contact, MailAccount


def _konto(account_id: int) -> MailAccount:
    with Session(engine) as s:
        acc = s.get(MailAccount, account_id)
        s.expunge(acc)
        return acc


@pytest.fixture()
def aufraeumen(account):
    yield
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM cachedmessage WHERE account_id = :a"), {"a": account})
        conn.execute(text("DELETE FROM contact WHERE email LIKE '%@bekannt.de'"))


# --- Absender-Kontext ---------------------------------------------------------------

GMAIL_EXTERN = """Received: by 2002:a05:7110:6cc:b0:36a with SMTP id n12csp5913747gee; Mon, 2 Nov 2026
Received: from mail.shop.de (mail.shop.de. [185.12.34.56]) by mx.google.com with ESMTPS id x; Mon, 2 Nov 2026
Received: from [10.0.0.5] (unknown [10.0.0.5]) by mail.shop.de with ESMTPSA; Mon, 2 Nov 2026
Return-Path: <bounce@shop.de>
From: Shop <info@shop.de>

hallo"""

GOOGLE_INTERN = """Received: by 2002:a05:7110:6cc with SMTP id n12; Mon, 2 Nov 2026
Received: from mail-sor-f69.google.com (mail-sor-f69.google.com. [209.85.220.69]) by mx.google.com with SMTPS id 5; Mon
From: Google <families-noreply@google.com>

x"""

WEBDE_IONOS = """Received: from mout.kundenserver.de ([212.227.126.130]) by mx-ha.web.de (mxweb112 [212.227.15.17]) with ESMTPS; Fri
Received: from [192.168.1.5] ([84.1.2.3]) by mrelayeu.kundenserver.de (mreue106) with ESMTPSA; Fri
From: Peter <mail@peter.de>

x"""


def test_kontext_externer_absender_bei_gmail():
    ctx = spam_context.sender_context(message_from_string(GMAIL_EXTERN))
    assert ctx == {"ip": "185.12.34.56", "helo": "mail.shop.de", "hostname": "mail.shop.de"}


def test_kontext_mail_vom_anbieter_selbst():
    ctx = spam_context.sender_context(message_from_string(GOOGLE_INTERN))
    assert ctx["ip"] == "209.85.220.69" and ctx["hostname"] == "mail-sor-f69.google.com"


def test_kontext_ionos_kunde_ist_extern_nicht_die_heim_ip():
    # Der Hop darunter (Heimanschluss des Absenders) darf NICHT als Absender gelten.
    assert spam_context.sender_context(message_from_string(WEBDE_IONOS))["ip"] == "212.227.126.130"


def test_kontext_ohne_received_ist_leer():
    assert spam_context.sender_context(message_from_string("From: a@b.de\n\nx")) == {}


def test_rspamd_kopfzeilen():
    h = spam_context.rspamd_headers(message_from_string(GMAIL_EXTERN), "ich@gmail.com")
    assert h == {"IP": "185.12.34.56", "Helo": "mail.shop.de", "Hostname": "mail.shop.de",
                 "From": "bounce@shop.de", "Rcpt": "ich@gmail.com"}
    # Steuerzeichen/Unsinn im Empfaenger wird nicht weitergereicht.
    assert "Rcpt" not in spam_context.rspamd_headers(message_from_string(GMAIL_EXTERN), "a\r\nb")


def test_rspamd_bekommt_kontext_und_meldet_grenzbereich(monkeypatch):
    monkeypatch.setattr(get_settings(), "rspamd_url", "http://rspamd.local:11333")
    gesendet = {}

    def post(url, **k):
        gesendet.update(k.get("headers") or {})
        return httpx.Response(200, json={"action": "greylist", "score": 4.8, "required_score": 15},
                              request=httpx.Request("POST", url))

    monkeypatch.setattr(scan_mod.httpx, "post", post)
    u = scan_mod.rspamd_check(b"raw", {"IP": "185.12.34.56"})
    assert gesendet == {"IP": "185.12.34.56"}
    assert u.is_spam is False and u.suspicious is True


# --- Bekannte Absender --------------------------------------------------------------

def _cache(account, folder, uid, absender):
    with Session(engine) as s:
        s.add(CachedMessage(account_id=account, folder=folder, uid=uid, uidvalidity=1, from_addr=absender))
        s.commit()


def test_bekannt_ueber_kontakt_und_fruehere_mail(account, aufraeumen):
    acc = _konto(account)
    kw = {"account_id": account, "folder": "INBOX", "new_uids": ["9"]}
    assert not strict_mod.known_sender(acc.user_id, "neu@bekannt.de", **kw)
    with Session(engine) as s:
        s.add(Contact(user_id=acc.user_id, name="K", email="Kontakt@Bekannt.de"))
        s.commit()
    assert strict_mod.known_sender(acc.user_id, "kontakt@bekannt.de", **kw)
    # Nur die gerade eingetroffene Mail selbst -> noch nicht bekannt
    _cache(account, "INBOX", "9", "neu@bekannt.de")
    assert not strict_mod.known_sender(acc.user_id, "neu@bekannt.de", **kw)
    # Fruehere Mail im Spam zaehlt nicht, im Archiv schon
    _cache(account, "Spam", "3", "Neu <neu@bekannt.de>")
    assert not strict_mod.known_sender(acc.user_id, "neu@bekannt.de", **kw)
    _cache(account, "Archiv", "4", "Neu <neu@bekannt.de>")
    assert strict_mod.known_sender(acc.user_id, "neu@bekannt.de", **kw)
    # Teil-Treffer zaehlen nicht ("eu@bekannt.de" steckt in "neu@bekannt.de")
    assert not strict_mod.known_sender(acc.user_id, "eu@bekannt.de", **kw)


# --- Strenger Modus beim Eintreffen -------------------------------------------------

def _msg(uid, absender, *, gelesen=False):
    return SimpleNamespace(
        uid=uid, size_rfc822=1000, flags=(imap_mod.SEEN,) if gelesen else (), attachments=[], from_=absender,
        obj=SimpleNamespace(get=lambda k, d="": d, get_all=lambda k: None,
                            as_bytes=lambda: b"Subject: x\r\n\r\nhallo"),
    )


class _Box:
    def __init__(self, mails, ordner=("INBOX", "INBOX.Spam")):
        self.mails = mails
        self.verschoben = []
        self.angelegt = []
        self._ordner = list(ordner)
        self.folder = SimpleNamespace(list=self._list, create=self._create)

    def _list(self, *a, **k):
        return [SimpleNamespace(name=n, delim=".", flags=()) for n in self._ordner]

    def _create(self, name):
        self.angelegt.append(name)
        self._ordner.append(name)

    def fetch(self, *a, **kw):
        return self.mails

    def move(self, uids, ziel):
        self.verschoben.append((list(uids), ziel))


def _setup(monkeypatch, box, urteile):
    monkeypatch.setattr(imap_mod, "_mailbox", lambda *a, **kw: nullcontext(box))
    monkeypatch.setattr(imap_mod, "_spam_folder", lambda b: "INBOX.Spam")
    monkeypatch.setattr(get_settings(), "rspamd_url", "http://rspamd.local:11333")
    it = iter(urteile)
    monkeypatch.setattr(scan_mod, "rspamd_check", lambda raw, headers=None: next(it))


def _u(action):
    return scan_mod.SpamUrteil(is_spam=action == "spam", suspicious=action == "grau")


def test_streng_unbekannte_in_eigenen_ordner(account, aufraeumen, monkeypatch):
    acc = _konto(account)
    with Session(engine) as s:
        s.add(Contact(user_id=acc.user_id, name="F", email="freund@bekannt.de"))
        s.commit()
    box = _Box([_msg("1", "freund@bekannt.de"), _msg("2", "Fremd <fremd@x.top>"),
                _msg("3", "spammer@x.top", gelesen=True), _msg("4", "laden@shop.de", gelesen=True)])
    _setup(monkeypatch, box, [_u("ok"), _u("ok"), _u("spam"), _u("ok")])
    erg = scan_mod.inspect_new(acc, "pw", "INBOX", ["1", "2", "3", "4"], virus=False, spam=True, strict_mode="strict")
    assert box.verschoben == [(["3"], "INBOX.Spam"), (["2", "4"], "INBOX.Unbekannt")]
    assert box.angelegt == ["INBOX.Unbekannt"]
    assert erg["moved"] == ["3", "2", "4"] and erg["spam"] == 1 and erg["unknown"] == 2
    assert erg["moved_unseen"] == 1                       # nur "2" war ungelesen


def test_mittelweg_nur_unbekannt_und_grenzbereich(account, aufraeumen, monkeypatch):
    box = _Box([_msg("1", "laden@shop.de"), _msg("2", "fremd@x.top")], ordner=("INBOX", "Spam"))
    _setup(monkeypatch, box, [_u("ok"), _u("grau")])
    monkeypatch.setattr(imap_mod, "_spam_folder", lambda b: "Spam")
    erg = scan_mod.inspect_new(_konto(account), "pw", "INBOX", ["1", "2"], virus=False, spam=True,
                               strict_mode="suspect")
    assert box.verschoben == [(["2"], "Unbekannt")] and erg["unknown"] == 1


def test_aus_aendert_nichts(account, aufraeumen, monkeypatch):
    box = _Box([_msg("1", "fremd@x.top")])
    _setup(monkeypatch, box, [_u("grau")])
    erg = scan_mod.inspect_new(_konto(account), "pw", "INBOX", ["1"], virus=False, spam=True)
    assert box.verschoben == [] and erg["unknown"] == 0


def test_mittelweg_ohne_spamfilter_tut_nichts(account, monkeypatch):
    monkeypatch.setattr(get_settings(), "clamav", "")
    monkeypatch.setattr(imap_mod, "_mailbox", lambda *a, **kw: pytest.fail("keine Verbindung noetig"))
    erg = scan_mod.inspect_new(_konto(account), "pw", "INBOX", ["1"], virus=False, spam=False, strict_mode="suspect")
    assert erg["moved"] == []


def test_ordner_anlegen_scheitert_mails_bleiben(account, aufraeumen, monkeypatch):
    box = _Box([_msg("1", "fremd@x.top")])

    def kaputt(name):
        raise RuntimeError("NO [CANNOT]")

    box.folder.create = kaputt
    _setup(monkeypatch, box, [_u("ok")])
    erg = scan_mod.inspect_new(_konto(account), "pw", "INBOX", ["1"], virus=False, spam=True, strict_mode="strict")
    assert box.verschoben == [] and erg["moved"] == [] and erg["unknown"] == 0


# --- Einstellung am Konto -----------------------------------------------------------

def test_konto_schalter(client, admin, account):
    url = f"/api/v1/accounts/{account}"
    assert next(a for a in client.get("/api/v1/accounts", headers=admin).json()
                if a["id"] == account)["strict_mode"] == "off"
    r = client.patch(url, headers=admin, json={"strict_mode": "suspect"})
    assert r.status_code == 200, r.text
    assert r.json()["strict_mode"] == "suspect"
    assert client.patch(url, headers=admin, json={"strict_mode": "boese"}).status_code == 422
    client.patch(url, headers=admin, json={"strict_mode": "off"})


def test_bekannt_ueber_gesendete_mail(account, aufraeumen):
    import json
    acc = _konto(account)
    with Session(engine) as s:
        s.add(CachedMessage(account_id=account, folder="Gesendet", uid="1", uidvalidity=1, from_addr="ich@x.de",
                            detail_json=json.dumps({"to": ["Kunde <Kunde@Bekannt.de>"]})))
        s.commit()
    bekannt = strict_mod.known_senders(acc.user_id, account_id=account, folder="INBOX", new_uids=[])
    assert "kunde@bekannt.de" in bekannt and "ich@x.de" not in bekannt


def test_spam_lernen_im_thread_mit_frischem_konto(client, admin, account, monkeypatch):
    """Befund 27.11.2026: der Lern-Thread benutzte das abgelaufene Request-Objekt."""
    import threading
    from app.api import mail as mail_api
    from app.mail import security as security_mod
    from app.models import User
    monkeypatch.setattr(get_settings(), "rspamd_controller_url", "http://rspamd.local:11334")
    monkeypatch.setattr(get_settings(), "rspamd_password", "geheim")
    monkeypatch.setattr(security_mod, "flag", lambda uid, key: True)
    with Session(engine) as s:
        s.add(CachedMessage(account_id=account, folder="INBOX", uid="5", uidvalidity=1, message_id="<5@x.de>"))
        s.commit()
    fertig = threading.Event()
    gesehen = {}

    def lernen(konto, pw, mids, quelle, ziel):
        gesehen["email"] = konto.email      # wuerde mit abgelaufenem Objekt werfen
        fertig.set()
        return 1

    monkeypatch.setattr(scan_mod, "learn_after_move", lernen)
    with Session(engine) as s:
        acc = s.get(MailAccount, account)
        user = s.get(User, acc.user_id)
        mail_api._spam_lernen(acc, user, s, "INBOX", ["5"], "Spam")
        s.commit()                       # laesst acc ablaufen, wie im echten Request
    assert fertig.wait(5) and gesehen["email"] == "test@example.com"
