"""1.99.1: drei Befunde der Code-Durchsicht vom 26.11.2026.

1. Markieren loeste ein EXPUNGE aus (endgueltiges Loeschen fremd markierter Mails).
2. Suche/Unterhaltung mit Umlauten scheiterte (CHARSET US-ASCII).
3. Gescheiterte Zaehler wurden als 0 gespeichert -> falscher Push.
"""
from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from imap_tools import AND
from imap_tools.mailbox import BaseMailBox
from sqlmodel import Session, select

from app.core.db import engine
from app.mail import cache as cache_mod
from app.mail import imap as imap_mod
from app.mail import scheduler
from app.models import CachedFolder, FolderNotify, MailAccount


class _Client:
    def __init__(self):
        self.befehle = []
        self.literal = None
        self.treffer = {}

    def uid(self, *args):
        if self.literal is not None:          # wie imaplib: Literal haengt am Befehl
            args = (*args, self.literal)
            self.literal = None
        self.befehle.append(args)
        if args[0] == "SEARCH":
            return "OK", [self.treffer.get(args[-1], b"3 7")]
        return "OK", [b"done"]

    def expunge(self):
        self.befehle.append(("EXPUNGE",))
        return "OK", []


class _Box(BaseMailBox):
    """Echte imap_tools-Logik (uids, flag) auf einem Attrappen-Client."""

    def __init__(self):  # noqa: D401 - kein Login
        self.client = _Client()

    def _get_mailbox_client(self):  # pragma: no cover - nie benutzt
        raise NotImplementedError


def _konto(account_id: int) -> MailAccount:
    with Session(engine) as s:
        acc = s.get(MailAccount, account_id)
        s.expunge(acc)
        return acc


# --- 1. Kein EXPUNGE beim Markieren -------------------------------------------------

def test_markieren_ohne_expunge(account, monkeypatch):
    box = _Box()
    monkeypatch.setattr(imap_mod, "_mailbox", lambda *a, **kw: nullcontext(box))
    imap_mod.set_flags(_konto(account), "pw", "5", "INBOX", seen=True, flagged=False)
    assert box.client.befehle == [("STORE", "5", "+FLAGS", r"(\Seen)"), ("STORE", "5", "-FLAGS", r"(\Flagged)")]
    # Gegenprobe: genau das tat imap_tools' flag() bisher zusaetzlich.
    box2 = _Box()
    box2.flag("5", imap_mod.SEEN, True)
    assert ("EXPUNGE",) in box2.client.befehle


def test_viele_markieren_in_teilen(account, monkeypatch):
    box = _Box()
    monkeypatch.setattr(imap_mod, "_mailbox", lambda *a, **kw: nullcontext(box))
    uids = [str(i) for i in range(1, 451)]
    assert imap_mod.set_flags_many(_konto(account), "pw", uids, "INBOX", seen=True) == 450
    stores = [b for b in box.client.befehle if b[0] == "STORE"]
    assert len(stores) == 3 and all(len(b[1].split(",")) <= 200 for b in stores)
    assert ("EXPUNGE",) not in box.client.befehle


def test_flag_name_und_uid_werden_geprueft():
    box = _Box()
    for kaputt in ("a b", "x)", "lab\r\nA1 LOGOUT", ""):
        with pytest.raises(ValueError):
            imap_mod._store_flags(box, "5", kaputt, True)
    with pytest.raises(ValueError):
        imap_mod._store_flags(box, "5 6", imap_mod.SEEN, True)
    imap_mod._store_flags(box, ["5"], "$Label1", True)
    assert box.client.befehle == [("STORE", "5", "+FLAGS", "($Label1)")]


# --- 2. Umlaute in der Suche --------------------------------------------------------

def test_suche_mit_umlaut_als_literal():
    box = _Box()
    with pytest.raises(UnicodeEncodeError):           # so scheiterte es bisher
        box.uids(AND(text="Müller"))
    assert imap_mod._search_uids(box, {"text": "Müller"}) == ["3", "7"]
    # Gmail will 8-Bit-Zeichen als Literal, nicht in einem normalen String.
    assert box.client.befehle[-1] == ("SEARCH", "CHARSET", "UTF-8", "TEXT", "Müller".encode())
    imap_mod._search_uids(box, {"text": "Mueller"})
    assert box.client.befehle[-1][2] == "US-ASCII"    # reines ASCII wie bisher


def test_suche_mehrere_felder_schnittmenge():
    box = _Box()
    box.client.treffer = {"Größe".encode(): b"3 5 9", "Müller".encode(): b"5 9 11"}
    box.client.treffer[b'(UNSEEN)'] = b"5 7"
    erg = imap_mod._search_uids(box, {"subject": "Größe", "from_": "Müller", "seen": False})
    assert erg == ["5"]
    literale = [b[-1] for b in box.client.befehle if b[:3] == ("SEARCH", "CHARSET", "UTF-8")]
    assert literale == ["Größe".encode(), "Müller".encode()]


# --- 3. Gescheiterte Zaehler --------------------------------------------------------

def test_status_fehler_ist_unbekannt_nicht_null(account, monkeypatch):
    class _B:
        folder = SimpleNamespace(status=lambda name, items: (_ for _ in ()).throw(TimeoutError("weg")))

    assert imap_mod._status_of(_B(), "INBOX", "") is None
    monkeypatch.setattr(imap_mod, "_mailbox", lambda *a, **kw: nullcontext(_B()))
    monkeypatch.setattr(imap_mod, "_liste_ordner", lambda acc, pw, box: {"INBOX": (), "Archiv": ()})
    monkeypatch.setattr(imap_mod, "_POOL_ENABLED", False)
    out = imap_mod.folder_counts(_konto(account), "pw")
    assert [o["failed"] for o in out] == [True, True]


def test_leere_ordnerliste_bricht_ab(account, monkeypatch):
    monkeypatch.setattr(imap_mod, "_mailbox", lambda *a, **kw: nullcontext(object()))
    monkeypatch.setattr(imap_mod, "_liste_ordner", lambda acc, pw, box: {})
    with pytest.raises(RuntimeError):
        imap_mod.folder_counts(_konto(account), "pw")


def test_cache_behaelt_alte_zaehler_und_kein_push(account, monkeypatch):
    with Session(engine) as s:
        cache_mod.write_folder_counts(s, account, [{"name": "INBOX", "unseen": 4, "total": 50, "special": "inbox"}])
        s.add(FolderNotify(account_id=account, folder="INBOX", last_unseen=4))
        s.commit()
        neu = cache_mod.write_folder_counts(
            s, account, [{"name": "INBOX", "unseen": 0, "total": 0, "special": "inbox", "failed": True}])
        zeile = s.exec(select(CachedFolder).where(CachedFolder.account_id == account)).one()
    assert (zeile.unseen, zeile.total) == (4, 50) and neu[0]["unseen"] == 4
    pushes, refresh = [], []
    monkeypatch.setattr(scheduler.push_mod, "push_new_mail", lambda *a, **k: pushes.append(a))
    monkeypatch.setattr(scheduler.push_mod, "push_refresh", lambda *a, **k: refresh.append(a))
    scheduler._push_check(_konto(account), neu)
    with Session(engine) as s:
        fn = s.exec(select(FolderNotify).where(FolderNotify.account_id == account)).one()
        assert fn.last_unseen == 4
        s.delete(fn)
        s.commit()
    assert pushes == [] and refresh == []
