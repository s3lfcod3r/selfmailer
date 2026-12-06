"""Schlanker In-Memory-Rate-Limiter (kein externer Dienst, kein Redis).

Bewusst minimal für das Single-Container-Deployment: ein gleitendes Zeit-
fenster pro (Schlüssel) im Prozessspeicher. Genügt, um Online-Brute-Force
gegen Login und TOTP-Codes praktisch zu unterbinden. Bei mehreren Workern/
Replicas wäre ein geteilter Store nötig — für SelfMailer (ein Prozess) ok.

Verwendung::

    check_rate_limit(f"login:{client_ip}", limit=10, window_s=60)

wirft HTTP 429, sobald mehr als ``limit`` Treffer im ``window_s``-Fenster
liegen.
"""
from __future__ import annotations

import threading
import time
from collections import defaultdict, deque

from fastapi import HTTPException, Request, status

_LOCK = threading.Lock()
# Schlüssel -> Zeitstempel (monotonic) der jüngsten Treffer.
_HITS: dict[str, deque[float]] = defaultdict(deque)
# Schutz gegen unbegrenztes Wachstum: ab dieser Schlüsselzahl wird beim
# nächsten Aufruf leeres/altes Material aufgeräumt.
_MAX_KEYS = 10_000


def client_ip(request: Request) -> str:
    """Beste Näherung der Client-IP.

    Bewusst ``request.client.host`` und NICHT ``X-Forwarded-For`` selbst
    auswerten: XFF ist vom Client fälschbar. Hinter einem Reverse-Proxy setzt
    uvicorn ``client.host`` selbst auf die echte Client-IP - aber NUR fuer
    Anfragen von SELFMAILER_TRUSTED_PROXIES (siehe app/serve.py). Ohne diese
    Einstellung saehen alle Nutzer hinter dem Proxy wie EINE IP aus und
    teilten sich ein Login-Limit.
    """
    return request.client.host if request.client else "unknown"


def check_rate_limit(key: str, *, limit: int, window_s: float) -> None:
    """Zählt einen Treffer für ``key``; wirft 429 bei Überschreitung."""
    now = time.monotonic()
    cutoff = now - window_s
    with _LOCK:
        if len(_HITS) > _MAX_KEYS:
            _gc(cutoff)
        hits = _HITS[key]
        while hits and hits[0] < cutoff:
            hits.popleft()
        if len(hits) >= limit:
            retry = max(1, int(hits[0] + window_s - now) + 1)
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "Zu viele Versuche. Bitte später erneut versuchen.",
                headers={"Retry-After": str(retry)},
            )
        hits.append(now)


def _gc(cutoff: float) -> None:
    """Entfernt vollständig veraltete Schlüssel (unter gehaltenem Lock)."""
    stale = [k for k, dq in _HITS.items() if not dq or dq[-1] < cutoff]
    for k in stale:
        del _HITS[k]


# ---- Wachsende Wartezeit nach Fehlversuchen beim Login (seit 1.99.2) --------
# Durchsicht 2026-12-05, Befund N2: das feste Limit (30/min je Benutzername)
# liess einem verteilten Angreifer ~43 000 Versuche am Tag. Eine harte
# Kontosperre waere schlimmer: dann koennte jeder Fremde den Admin mit ein paar
# falschen Passwoertern aussperren. Deshalb zwei Stufen mit WACHSENDER Wartezeit:
#   - je Benutzername UND Absender-IP nach 5 Fehlversuchen (trifft den
#     einzelnen Angreifer, nicht den echten Nutzer an einem anderen Geraet),
#   - je Benutzername allein erst nach 50 Fehlversuchen (verteilter Angriff).
# Wartezeit: 30 s, 60 s, 120 s ... hoechstens 15 Min. Fehlversuche zaehlen
# 30 Min lang. Ein erfolgreicher Login loescht nur die eigene IP-Stufe.
_FAIL_WINDOW_S = 30 * 60
_FAIL_BASE_WAIT_S = 30.0
_FAIL_MAX_WAIT_S = 15 * 60.0
_FREE_PER_USER_IP = 5
_FREE_PER_USER = 50
_FAILS: dict[str, deque[float]] = defaultdict(deque)


def _fail_keys(username: str, ip: str) -> list[tuple[str, int]]:
    name = (username or "").strip().lower()
    return [(f"{name}|{ip}", _FREE_PER_USER_IP), (name, _FREE_PER_USER)]


def _wait_for(fails: deque[float], free: int, now: float) -> float:
    while fails and fails[0] < now - _FAIL_WINDOW_S:
        fails.popleft()
    # Nach `free` Fehlversuchen beginnt die Wartezeit (30 s, dann 60 s ...).
    over = len(fails) - free + 1
    if over <= 0:
        return 0.0
    wait = min(_FAIL_BASE_WAIT_S * (2 ** (over - 1)), _FAIL_MAX_WAIT_S)
    return wait - (now - fails[-1])


def check_login_backoff(username: str, ip: str) -> None:
    """Wirft 429, solange nach zu vielen Fehlversuchen noch gewartet werden muss.

    Laeuft VOR der DB-Abfrage und unabhaengig davon, ob es den Namen gibt -
    sonst verriete die Antwort, welche Benutzernamen existieren."""
    now = time.monotonic()
    with _LOCK:
        wait = max(
            (_wait_for(_FAILS[key], free, now) for key, free in _fail_keys(username, ip) if key in _FAILS),
            default=0.0,
        )
    if wait > 0:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Zu viele falsche Anmeldungen. Bitte später erneut versuchen.",
            headers={"Retry-After": str(max(1, int(wait) + 1))},
        )


def record_login_failure(username: str, ip: str) -> None:
    now = time.monotonic()
    with _LOCK:
        if len(_FAILS) > _MAX_KEYS:
            for key in [k for k, dq in _FAILS.items() if not dq or dq[-1] < now - _FAIL_WINDOW_S]:
                del _FAILS[key]
        for key, _free in _fail_keys(username, ip):
            _FAILS[key].append(now)


def record_login_success(username: str, ip: str) -> None:
    """Nur die eigene (Name+IP)-Stufe zuruecksetzen: ein erfolgreicher Login
    des echten Nutzers darf einem verteilten Angreifer nicht den Zaehler leeren."""
    key = _fail_keys(username, ip)[0][0]
    with _LOCK:
        _FAILS.pop(key, None)


def reset_login_failures() -> None:
    """Fuer Tests."""
    with _LOCK:
        _FAILS.clear()
