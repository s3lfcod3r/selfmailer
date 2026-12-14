"""Google-Kalender via OAuth + Calendar-REST-API.

Google verlangt seit 14.03.2025 OAuth 2.0 — Benutzer + (App-)Passwort wird mit
401 abgelehnt. Da SelfMailer im LAN über http läuft und Google keine
http-Redirects (außer localhost) erlaubt, nutzen wir das **Refresh-Token-
Verfahren**: Der Nutzer holt EINMALIG client_id/client_secret + refresh_token
(z. B. über den Google OAuth Playground) und hinterlegt sie. Hier wird daraus je
Sync ein kurzlebiges access_token gemintet.

Statt Googles eigenwilligem CalDAV nutzen wir die **Calendar REST API v3** —
dasselbe OAuth-Token, aber deutlich robuster und sauber für späteres Schreiben.
"""
from __future__ import annotations

import datetime as dt
import urllib.parse
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx

_TOKEN_URL = "https://oauth2.googleapis.com/token"
_EVENTS_URL = "https://www.googleapis.com/calendar/v3/calendars/{cal}/events"
_CALLIST_URL = "https://www.googleapis.com/calendar/v3/users/me/calendarList"
_TIMEOUT = httpx.Timeout(20.0)


@contextmanager
def _http(client: httpx.Client | None) -> Iterator[httpx.Client]:
    """Nutzt einen übergebenen (wiederverwendeten) Client oder öffnet einen eigenen.

    So teilen sich Batch-Aufrufe (z. B. Geburtstags-Sync über viele Kontakte, oder
    ``all_events`` über viele Kalender) EINE keep-alive-Verbindung statt pro Aufruf
    neu TLS aufzubauen (N+1). Einzelaufrufe ohne ``client`` verhalten sich wie
    bisher: eigener, kurzlebiger Client."""
    if client is not None:
        yield client
    else:
        with httpx.Client(timeout=_TIMEOUT) as own:
            yield own


def access_token(
    client_id: str, client_secret: str, refresh_token: str, *, client: httpx.Client | None = None
) -> str:
    """Tauscht das refresh_token gegen ein frisches access_token (Bearer)."""
    with _http(client) as http:
        r = http.post(
            _TOKEN_URL,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
        )
        r.raise_for_status()
        tok = r.json().get("access_token")
    if not tok:
        raise httpx.HTTPError("Kein access_token von Google erhalten")
    return tok


def _utc_naive(d: dt.datetime) -> dt.datetime:
    """tz-aware → naive UTC (passt zur Speicherung der lokalen Events)."""
    return d.astimezone(dt.timezone.utc).replace(tzinfo=None) if d.tzinfo else d


def _map_event(item: dict[str, Any]) -> dict[str, Any] | None:
    """Google-REST-Event → SelfMailer-Event-Dict (wie ical.parse_events)."""
    if item.get("status") == "cancelled":
        return None
    uid = item.get("id") or ""
    if not uid:
        return None
    start = item.get("start") or {}
    end = item.get("end") or {}
    if start.get("date"):
        # Ganztägig: Google end.date ist exklusiv → inklusiven letzten Tag speichern.
        all_day = True
        s = dt.datetime.fromisoformat(start["date"])
        e = dt.datetime.fromisoformat(end["date"]) - dt.timedelta(days=1) if end.get("date") else s
    elif start.get("dateTime"):
        all_day = False
        s = _utc_naive(dt.datetime.fromisoformat(start["dateTime"]))
        e = _utc_naive(dt.datetime.fromisoformat(end["dateTime"])) if end.get("dateTime") else s
    else:
        return None
    return {
        "uid": uid,
        "title": item.get("summary", "") or "",
        "description": item.get("description", "") or "",
        "location": item.get("location", "") or "",
        "start": s,
        "end": e,
        "all_day": all_day,
    }


def calendars(access_tok: str, *, client: httpx.Client | None = None) -> list[dict[str, Any]]:
    """Listet ALLE Kalender des Kontos (eigene, geteilte, abonnierte: Geburtstage,
    Familienkalender …). Gibt ``[{id, name, primary, access_role}, …]`` zurück.

    ``access_role`` ist ``owner``/``writer``/``reader``/``freeBusyReader`` — nur
    owner/writer sind beschreibbar (relevant für die Ziel-Auswahl beim Anlegen)."""
    headers = {"Authorization": f"Bearer {access_tok}"}
    out: list[dict[str, Any]] = []
    page: str | None = None
    with _http(client) as http:
        while True:
            params: dict[str, str] = {"maxResults": "250"}
            if page:
                params["pageToken"] = page
            r = http.get(_CALLIST_URL, headers=headers, params=params)
            r.raise_for_status()
            data = r.json()
            for item in data.get("items", []):
                cid = item.get("id")
                if cid:
                    out.append({
                        "id": cid,
                        "name": item.get("summary", "") or cid,
                        "primary": bool(item.get("primary")),
                        "access_role": item.get("accessRole", "") or "",
                        "color": item.get("backgroundColor", "") or "",
                    })
            page = data.get("nextPageToken")
            if not page:
                break
    return out


def writable_calendars(access_tok: str, *, client: httpx.Client | None = None) -> list[dict[str, Any]]:
    """Nur die Kalender, in die der Nutzer schreiben darf (owner/writer)."""
    return [c for c in calendars(access_tok, client=client) if c.get("access_role") in ("owner", "writer")]


def primary_calendar_id(access_tok: str, *, client: httpx.Client | None = None) -> str:
    """Echte ID des Hauptkalenders (= i. d. R. die Konto-E-Mail). Fallback
    ``primary``, falls keiner als primary markiert ist."""
    for c in calendars(access_tok, client=client):
        if c.get("primary"):
            return str(c["id"])
    return "primary"


def _to_google_body(ev: dict[str, Any]) -> dict[str, Any]:
    """SelfMailer-Event-Dict → Google-REST-Event-Body.

    Der lokale Store hält Zeiten als **naive UTC** (so liefert sie auch der
    Pull, siehe ``_utc_naive``) → beim Zurückschreiben als UTC mit ``Z`` senden.
    Ganztags: Google ``end.date`` ist EXKLUSIV → inklusiven letzten Tag + 1 Tag.
    """
    start: dt.datetime = ev["start"]
    end: dt.datetime = ev["end"]
    body: dict[str, Any] = {
        "summary": ev.get("title", "") or "",
        "description": ev.get("description", "") or "",
        "location": ev.get("location", "") or "",
    }
    if ev.get("all_day"):
        body["start"] = {"date": start.date().isoformat()}
        body["end"] = {"date": (end.date() + dt.timedelta(days=1)).isoformat()}
    else:
        body["start"] = {"dateTime": _iso_z(start), "timeZone": "UTC"}
        body["end"] = {"dateTime": _iso_z(end), "timeZone": "UTC"}
    if ev.get("recurrence"):
        body["recurrence"] = list(ev["recurrence"])   # z. B. ["RRULE:FREQ=YEARLY"]
    if ev.get("transparency"):
        body["transparency"] = ev["transparency"]      # "transparent" = blockiert nicht
    return body


def _to_patch_body(ev: dict[str, Any]) -> dict[str, Any]:
    """Wie ``_to_google_body``, aber für PATCH: setzt das jeweils NICHT genutzte
    Zeitfeld (``date`` bzw. ``dateTime``/``timeZone``) explizit auf ``None``.

    Google führt ein PATCH als *Merge* aus. Schickt man für einen bisher
    getakteten Termin nur ``start.date`` (Umstellung auf ganztägig), behielte er
    zusätzlich das alte ``start.dateTime`` → ``start`` hätte dann ``date`` UND
    ``dateTime``, und Google lehnt mit „Invalid start time" (HTTP 400) ab.
    ``None`` löscht das Gegenfeld beim Merge. Für ``events.insert`` nicht nötig
    (dort gibt es keine Altwerte), daher nur hier.
    """
    body = _to_google_body(ev)
    for key in ("start", "end"):
        slot = body.get(key)
        if not isinstance(slot, dict):
            continue
        if "date" in slot:
            slot["dateTime"] = None
            slot["timeZone"] = None
        elif "dateTime" in slot:
            slot["date"] = None
    return body


def _iso_z(d: dt.datetime) -> str:
    """naive (UTC) datetime → ISO-8601 mit ``Z``."""
    base = d.replace(tzinfo=None) if d.tzinfo else d
    return base.isoformat(timespec="seconds") + "Z"


def create_event(
    access_tok: str, calendar_id: str, ev: dict[str, Any], *, client: httpx.Client | None = None
) -> str:
    """Legt einen Termin in Google an und gibt dessen Event-ID zurück."""
    headers = {"Authorization": f"Bearer {access_tok}"}
    url = _EVENTS_URL.format(cal=urllib.parse.quote(calendar_id, safe=""))
    with _http(client) as http:
        r = http.post(url, headers=headers, json=_to_google_body(ev))
        r.raise_for_status()
        return str(r.json().get("id") or "")


def patch_event(
    access_tok: str, calendar_id: str, event_id: str, ev: dict[str, Any], *, client: httpx.Client | None = None
) -> None:
    """Aktualisiert einen vorhandenen Google-Termin (partielles Update)."""
    headers = {"Authorization": f"Bearer {access_tok}"}
    base = _EVENTS_URL.format(cal=urllib.parse.quote(calendar_id, safe=""))
    url = f"{base}/{urllib.parse.quote(event_id, safe='')}"
    with _http(client) as http:
        r = http.patch(url, headers=headers, json=_to_patch_body(ev))
        r.raise_for_status()


def delete_event(
    access_tok: str, calendar_id: str, event_id: str, *, client: httpx.Client | None = None
) -> None:
    """Löscht einen Google-Termin. Bereits-gelöscht (404/410) gilt als Erfolg."""
    headers = {"Authorization": f"Bearer {access_tok}"}
    base = _EVENTS_URL.format(cal=urllib.parse.quote(calendar_id, safe=""))
    url = f"{base}/{urllib.parse.quote(event_id, safe='')}"
    with _http(client) as http:
        r = http.delete(url, headers=headers)
        if r.status_code not in (404, 410):
            r.raise_for_status()


def move_event(
    access_tok: str, calendar_id: str, event_id: str, destination_id: str, *, client: httpx.Client | None = None
) -> None:
    """Verschiebt einen Termin in einen anderen Kalender DESSELBEN Kontos (events.move).
    Die Event-ID bleibt erhalten; nur die Zugehörigkeit ändert sich."""
    headers = {"Authorization": f"Bearer {access_tok}"}
    base = _EVENTS_URL.format(cal=urllib.parse.quote(calendar_id, safe=""))
    url = f"{base}/{urllib.parse.quote(event_id, safe='')}/move"
    with _http(client) as http:
        r = http.post(url, headers=headers, params={"destination": destination_id})
        r.raise_for_status()


def split_uid(external_uid: str) -> tuple[str, str]:
    """``{calId}::{eventId}`` → (calId, eventId). Ohne Trenner: ('', uid)."""
    if "::" in external_uid:
        cal_id, _, event_id = external_uid.partition("::")
        return cal_id, event_id
    return "", external_uid


def events(
    access_tok: str, calendar_id: str = "primary", *, client: httpx.Client | None = None
) -> list[dict[str, Any]]:
    """Holt Termine EINES Google-Kalenders in einem sinnvollen Zeitfenster
    (1 Jahr zurück bis 2 Jahre voraus). WICHTIG bei wiederkehrenden Terminen
    (Geburtstage!): ohne Fenster expandiert Google z. B. ab Geburtsjahr 1945 in
    ~80 Instanzen und flutet den Kalender."""
    headers = {"Authorization": f"Bearer {access_tok}"}
    url = _EVENTS_URL.format(cal=urllib.parse.quote(calendar_id, safe=""))
    now = dt.datetime.now(dt.timezone.utc)
    time_min = (now - dt.timedelta(days=366)).strftime("%Y-%m-%dT%H:%M:%SZ")
    time_max = (now + dt.timedelta(days=730)).strftime("%Y-%m-%dT%H:%M:%SZ")
    out: list[dict[str, Any]] = []
    page: str | None = None
    with _http(client) as http:
        while True:
            params: dict[str, str] = {
                "singleEvents": "true", "maxResults": "2500", "showDeleted": "false",
                "timeMin": time_min, "timeMax": time_max, "orderBy": "startTime",
            }
            if page:
                params["pageToken"] = page
            r = http.get(url, headers=headers, params=params)
            r.raise_for_status()
            data = r.json()
            for item in data.get("items", []):
                mapped = _map_event(item)
                if mapped:
                    out.append(mapped)
            page = data.get("nextPageToken")
            if not page:
                break
    return out


def all_events(access_tok: str, *, client: httpx.Client | None = None) -> list[dict[str, Any]]:
    """Termine ALLER Kalender des Kontos. UID wird mit der Kalender-ID präfixt
    (eindeutig über Kalender hinweg); Kalendername als Quelle mitgegeben.

    Teilt EINEN keep-alive-Client über alle Kalender-Abrufe (spart je Kalender
    einen TLS-Handshake)."""
    out: list[dict[str, Any]] = []
    with _http(client) as http:
        for cal in calendars(access_tok, client=http):
            for ev in events(access_tok, cal["id"], client=http):
                ev = dict(ev)
                ev["uid"] = f'{cal["id"]}::{ev["uid"]}'
                ev["cal_id"] = cal["id"]
                ev["calendar"] = cal["name"]
                ev["color"] = cal.get("color", "")
                out.append(ev)
    return out
