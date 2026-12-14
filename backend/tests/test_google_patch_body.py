"""PATCH-Body für Google-Termine: beim Ändern muss das jeweils NICHT genutzte
Zeitfeld explizit geleert werden (``None``), sonst mischt Googles PATCH ``date``
und ``dateTime`` und lehnt mit „Invalid start time" (HTTP 400) ab.

Regression zu dem Fall „Termin lässt sich nicht bearbeiten / auf ganztägig
stellen" (Dashboard-Kalender → SelfMailer → Google).
"""

import datetime as dt

from app.dav.google import _to_google_body, _to_patch_body


def _timed() -> dict:
    return {
        "title": "Arzt", "description": "", "location": "",
        "start": dt.datetime(2026, 12, 15, 8, 0, 0),
        "end": dt.datetime(2026, 12, 15, 8, 30, 0),
        "all_day": False,
    }


def _allday() -> dict:
    return {
        "title": "Arzt", "description": "", "location": "",
        "start": dt.datetime(2026, 12, 15, 0, 0, 0),
        "end": dt.datetime(2026, 12, 15, 0, 0, 0),
        "all_day": True,
    }


def test_patch_timed_clears_date():
    body = _to_patch_body(_timed())
    for key in ("start", "end"):
        assert "dateTime" in body[key] and body[key]["dateTime"]
        assert body[key]["timeZone"] == "UTC"
        # Gegenfeld muss explizit auf None stehen, damit Google ein altes date löscht.
        assert body[key]["date"] is None


def test_patch_allday_clears_datetime():
    body = _to_patch_body(_allday())
    for key in ("start", "end"):
        assert "date" in body[key] and body[key]["date"]
        # dateTime/timeZone müssen explizit None sein (Umstellung getaktet → ganztägig).
        assert body[key]["dateTime"] is None
        assert body[key]["timeZone"] is None


def test_create_body_unchanged_timed():
    """``_to_google_body`` (events.insert) bleibt schlank – KEINE None-Gegenfelder."""
    body = _to_google_body(_timed())
    assert "date" not in body["start"]
    assert "date" not in body["end"]


def test_create_body_unchanged_allday():
    body = _to_google_body(_allday())
    assert "dateTime" not in body["start"]
    assert "timeZone" not in body["start"]
