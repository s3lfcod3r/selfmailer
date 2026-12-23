"""Batch-Labels: ein Label an vielen Mails in einer IMAP-Session (1.100.0).

Kernpunkt: Lehnt der Server das Label ab, muss SelfMailer das melden und darf es
nicht im Cache als gesetzt führen (sonst zeigt die Liste Labels, die es nicht gibt).
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext

import pytest
from sqlmodel import Session, select

from app.core.db import engine
from app.mail import cache as cache_mod
from app.mail import imap as imap_mod
from app.models import CachedMessage, FolderSync

FOLDER = "INBOX"
GENERATION = 77


class _Client:
    """IMAP-Attrappe: nimmt STORE an oder lehnt ab dem n-ten Befehl ab."""

    def __init__(self, ok_calls: int | None = None):
        self.stores: list[tuple] = []
        self.ok_calls = ok_calls

    def uid(self, *args):
        self.stores.append(args)
        if self.ok_calls is not None and len(self.stores) > self.ok_calls:
            return "NO", [b"keywords not permitted"]
        return "OK", [b"done"]


class _Box:
    def __init__(self, ok_calls: int | None = None):
        self.client = _Client(ok_calls)


@pytest.fixture()
def server(monkeypatch):
    def start(ok_calls: int | None = None) -> _Client:
        box = _Box(ok_calls)
        monkeypatch.setattr(imap_mod, "_mailbox", lambda *a, **kw: nullcontext(box))
        monkeypatch.setattr(imap_mod, "mailbox_generation", lambda *a, **kw: GENERATION)
        return box.client
    return start


def _fill(account: int, rows: dict[str, str], generation: int = GENERATION) -> None:
    with Session(engine) as s:
        s.add(FolderSync(account_id=account, folder=FOLDER, uidvalidity=generation))
        for uid, keywords in rows.items():
            s.add(CachedMessage(account_id=account, folder=FOLDER, uid=uid, uidvalidity=generation, keywords=keywords))
        s.commit()


def _keywords(account: int) -> dict[str, list[str]]:
    with Session(engine) as s:
        rows = s.exec(select(CachedMessage).where(CachedMessage.account_id == account)).all()
        return {r.uid: r.keywords.split() for r in rows}


def _post(client, admin, account: int, uids: list[str], **extra):
    body = {"folder": FOLDER, "uids": uids, "uidvalidity": GENERATION, "keyword": "wichtig", "on": True, **extra}
    return client.post(f"/api/v1/mail/{account}/messages/batch-label", headers=admin, json=body)


def test_label_wird_gesetzt_ohne_doppelte(client, admin, account, server):
    _fill(account, {"1": "", "2": "privat", "3": "wichtig", "4": ""})
    imap = server()
    r = _post(client, admin, account, ["1", "2", "3"])
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "count": 3}
    assert imap.stores == [("STORE", "1,2,3", "+FLAGS", "(wichtig)")]
    assert _keywords(account) == {"1": ["wichtig"], "2": ["privat", "wichtig"], "3": ["wichtig"], "4": []}


def test_label_wird_entfernt(client, admin, account, server):
    _fill(account, {"1": "privat wichtig", "2": "wichtig"})
    imap = server()
    assert _post(client, admin, account, ["1", "2"], on=False).status_code == 200
    assert imap.stores[0][2] == "-FLAGS"
    assert _keywords(account) == {"1": ["privat"], "2": []}


def test_ablehnung_wird_gemeldet_und_nicht_gecacht(client, admin, account, server):
    _fill(account, {"1": "", "2": ""})
    server(ok_calls=0)
    r = _post(client, admin, account, ["1", "2"])
    assert r.status_code == 502
    assert "nur bei 0 von 2" in r.json()["detail"]
    assert _keywords(account) == {"1": [], "2": []}


def test_verbindungsfehler_wird_gemeldet(client, admin, account, monkeypatch):
    _fill(account, {"1": ""})

    @contextmanager
    def kaputt(*a, **kw):
        raise OSError("Verbindung weg")
        yield

    monkeypatch.setattr(imap_mod, "_mailbox", kaputt)
    assert _post(client, admin, account, ["1"]).status_code == 502
    assert _keywords(account) == {"1": []}


def test_teilerfolg_cacht_nur_die_bestaetigten(client, admin, account, server):
    uids = [str(i) for i in range(1, 251)]
    _fill(account, dict.fromkeys(uids, ""))
    imap = server(ok_calls=1)                      # erster 200er-Teil ok, zweiter abgelehnt
    r = _post(client, admin, account, uids)
    assert r.status_code == 502
    assert "nur bei 200 von 250" in r.json()["detail"]
    assert len(imap.stores) == 2
    gesetzt = {uid for uid, kws in _keywords(account).items() if kws}
    assert gesetzt == set(uids[:200])


def test_cache_nur_fuer_die_passende_generation(account):
    _fill(account, {"1": ""}, generation=GENERATION)
    with Session(engine) as s:
        cache_mod.update_keyword_bulk(s, account, FOLDER, ["1"], "wichtig", True, uidvalidity=GENERATION + 1)
    assert _keywords(account) == {"1": []}


def test_cache_mit_sehr_vielen_mails(account):
    uids = [str(i) for i in range(1, 1202)]
    _fill(account, dict.fromkeys(uids, ""))
    with Session(engine) as s:
        cache_mod.update_keyword_bulk(s, account, FOLDER, uids, "wichtig", True, uidvalidity=GENERATION)
    assert all(kws == ["wichtig"] for kws in _keywords(account).values())


def test_veraltete_ansicht_und_boeses_keyword_abgelehnt(client, admin, account, server):
    _fill(account, {"1": ""})
    imap = server()
    assert _post(client, admin, account, ["1"], uidvalidity=GENERATION + 1).status_code == 409
    for keyword in ("a b", "x)", "lab\r\nA1 LOGOUT", ""):
        assert _post(client, admin, account, ["1"], keyword=keyword).status_code == 400
    assert imap.stores == []


def test_leere_auswahl_und_anmeldung(client, admin, account, server):
    imap = server()
    assert _post(client, admin, account, []).json() == {"ok": True, "count": 0}
    assert _post(client, {}, account, ["1"]).status_code == 401
    assert imap.stores == []
