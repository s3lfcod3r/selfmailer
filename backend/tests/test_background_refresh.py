"""Hintergrund-Abgleich sieht neue Mails auch auf einer wiederverwendeten Verbindung."""
from types import SimpleNamespace

import pytest

from app.mail import imap as imap_mod
from app.models import MailAccount


@pytest.fixture
def noops(monkeypatch):
    calls: list[int] = []
    box = SimpleNamespace(client=SimpleNamespace(noop=lambda: calls.append(1)))
    monkeypatch.setattr(imap_mod, "_POOL", {})
    monkeypatch.setattr(imap_mod, "_POOL_ENABLED", True)
    monkeypatch.setattr(imap_mod, "_connect", lambda *a: box)
    monkeypatch.setattr(imap_mod, "_select", lambda *a: None)
    monkeypatch.setattr(imap_mod, "_close", lambda b: None)
    monkeypatch.setattr(imap_mod, "_schedule_reap_idle", lambda: None)
    return calls


def _run(op: str, folder: str = "INBOX") -> None:
    account = MailAccount(id=77, email="a@example.org", imap_host="imap.example.org")
    with imap_mod._mailbox(account, "x", folder=folder, op=op):
        pass


@pytest.mark.parametrize("op", ["sync-idle", "sync-hintergrund", "apply_rules", "apply_rules-neu"])
def test_background_run_refreshes_reused_connection(noops, op):
    _run(op)
    assert noops == [], "frisch ausgewaehlter Ordner ist schon aktuell"
    _run(op)
    assert noops == [1]


def test_folder_change_needs_no_refresh(noops):
    _run("sync-idle")
    _run("sync-idle", "Archiv")
    assert noops == []


def test_user_actions_stay_without_extra_round_trip(noops):
    _run("sync-ui")
    _run("sync-ui")
    assert noops == []
