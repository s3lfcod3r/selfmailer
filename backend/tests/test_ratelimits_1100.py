"""Rate-Limits und CSP der Mail-Endpunkte (1.100.0).

Drei Befunde aus dem 1.100.0-Auftrag:
  1. Die App-CSP muss externe Bilder (https:) in img-src erlauben — das
     srcdoc-iframe der Mail-Vorschau ERBT die Header-CSP der Hauptseite.
  2. Das Suchlimit zaehlt je Nutzer UND Konto (die Strg+K-Suche fragt jedes
     Konto einzeln ab).
  3. sync/migrate/transfer haben echte Limits (lagen bisher nur im Docstring).

conftest.py deaktiviert ``check_rate_limit`` in ``app.api.mail`` — hier setzen
wir die ECHTE Funktion aus ``app.core.ratelimit`` wieder ein und leeren deren
Zähler, damit die Tests unabhaengig von der Reihenfolge laufen.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.api import mail as mail_mod
from app.core import ratelimit


@pytest.fixture()
def echte_limits(monkeypatch):
    """Echtes check_rate_limit mit leerem Zaehler (isoliert pro Test)."""
    ratelimit._HITS.clear()
    monkeypatch.setattr(mail_mod, "check_rate_limit", ratelimit.check_rate_limit)
    yield
    ratelimit._HITS.clear()


def _acc(acc_id: int) -> SimpleNamespace:
    return SimpleNamespace(id=acc_id)


def _user(user_id: int = 7) -> SimpleNamespace:
    return SimpleNamespace(id=user_id)


# --- Punkt 1: CSP-Header -----------------------------------------------------

def test_app_csp_allows_https_images_but_only_self_scripts(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    csp = r.headers["content-security-policy"]
    assert "img-src 'self' data: cid: https:;" in csp
    assert "script-src 'self';" in csp
    # Kein blanket http: — sonst waere die Freigabe-Pflicht der Vorschau wertlos.
    assert "img-src 'self' data: cid: https: http:;" not in csp


# --- Punkt 2: Suche — Limit je Nutzer UND Konto -------------------------------

def test_search_limit_is_per_user_and_account(client, account, admin, monkeypatch, echte_limits):
    calls = []

    def fake_account(account_id, user, session):
        return _acc(account_id)

    def fake_imap_search(acc, pw, query, folders, **kwargs):
        calls.append((acc.id, query))
        return {"items": [], "folders_searched": 1, "folders_total": 1,
                "timed_out": False, "truncated": False}

    monkeypatch.setattr(mail_mod, "_account", fake_account)
    monkeypatch.setattr(mail_mod, "_account_secret", lambda acc: "pw")
    monkeypatch.setattr(mail_mod.imap_mod, "list_folders", lambda *a, **k: ["INBOX"])
    monkeypatch.setattr(mail_mod.imap_mod, "search_messages", fake_imap_search)

    # 30 Suchen fuer dasselbe Konto gehen durch, die 31te kommt auf 429.
    for i in range(30):
        r = client.get(f"/api/v1/mail/{account}/search?q=test&folder=INBOX",
                       headers=admin)
        assert r.status_code == 200, f"Lauf {i}: {r.text}"
    r = client.get(f"/api/v1/mail/{account}/search?q=test&folder=INBOX",
                   headers=admin)
    assert r.status_code == 429

    # Ein ZWEITES Konto desselben Nutzers darf weiterarbeiten.
    r = client.get(f"/api/v1/mail/{account + 999999}/search?q=test&folder=INBOX",
                   headers=admin)
    # Konto existiert nicht (fake _account akzeptiert alles) -> der Limit-Schluessel
    # ist neu, also darf die Suche laufen (hier: 502/200 je nach Attrappen, nie 429).
    assert r.status_code != 429


# --- Punkt 3: sync / migrate / transfer haben echte Limits --------------------

def test_sync_limit_is_real_and_per_account(client, account, admin, monkeypatch, echte_limits):
    monkeypatch.setattr(mail_mod, "_account", lambda aid, u, s: _acc(aid))
    monkeypatch.setattr(mail_mod, "_account_secret", lambda acc: "pw")
    monkeypatch.setattr(
        mail_mod.cache_mod, "sync_folder",
        lambda *a, **k: {"ok": True, "new": 0},
    )
    for i in range(60):
        r = client.post(f"/api/v1/mail/{account}/sync?folder=INBOX", headers=admin)
        assert r.status_code == 200, f"Lauf {i}: {r.text}"
    r = client.post(f"/api/v1/mail/{account}/sync?folder=INBOX", headers=admin)
    assert r.status_code == 429
    # Zweites Konto desselben Nutzers: weiterarbeiten.
    r = client.post(f"/api/v1/mail/{account + 999999}/sync?folder=INBOX", headers=admin)
    assert r.status_code != 429


def test_transfer_limit_is_real(client, account, admin, monkeypatch, echte_limits):
    monkeypatch.setattr(mail_mod, "_account", lambda aid, u, s: _acc(aid))
    monkeypatch.setattr(mail_mod, "_account_secret", lambda acc: "pw")
    monkeypatch.setattr(
        mail_mod.migrate_mod, "transfer_messages",
        lambda *a, **k: {"moved": 0},
    )
    body = {"dest_account_id": account + 1, "source_folder": "INBOX",
            "dest_folder": "Archive", "uids": ["1"], "move": False, "limit": 10}
    for i in range(10):
        r = client.post(f"/api/v1/mail/{account}/transfer", json=body, headers=admin)
        assert r.status_code == 200, f"Lauf {i}: {r.text}"
    r = client.post(f"/api/v1/mail/{account}/transfer", json=body, headers=admin)
    assert r.status_code == 429


def test_migrate_limit_is_real(client, account, admin, monkeypatch, echte_limits):
    monkeypatch.setattr(mail_mod, "_account", lambda aid, u, s: _acc(aid))
    monkeypatch.setattr(mail_mod, "_account_secret", lambda acc: "pw")
    monkeypatch.setattr(
        mail_mod.migrate_mod, "migrate_folders",
        lambda *a, **k: {"migrated": 0},
    )
    body = {"dest_account_id": account + 1, "target_prefix": "", "dry_run": True, "limit": 10}
    for i in range(10):
        r = client.post(f"/api/v1/mail/{account}/migrate", json=body, headers=admin)
        assert r.status_code == 200, f"Lauf {i}: {r.text}"
    r = client.post(f"/api/v1/mail/{account}/migrate", json=body, headers=admin)
    assert r.status_code == 429