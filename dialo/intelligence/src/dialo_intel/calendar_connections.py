"""A person's calendars (the engine allows ten each): names, the page's view of each, and its last read.

Feed links are secrets: the engine never returns them (only a masked host and last characters), and an
error text that quotes one is shown with the link removed.
"""
from __future__ import annotations

import re

from dialo_intel.engine_client import EngineClient, EngineError, parse_time

MAX_CALENDARS = 10                     # the engine's own limit per person
MAX_NAME = 100
LINK = re.compile(r"(?:https?|webcal)://\S+", re.IGNORECASE)


def clean_name(raw: str) -> str | None:
    """A calendar's name: trimmed, 1–100 characters, no control characters; else None."""
    name = " ".join((raw or "").split())
    if not name or len(name) > MAX_NAME or any(ord(ch) < 32 for ch in name):
        return None
    return name


def without_links(text) -> str:
    """An engine error with any link removed (a feed link is a secret), cut to one short line."""
    return LINK.sub("[link]", str(text or ""))[:300]


def find(calendars: list[dict], calendar_id: str) -> dict | None:
    """One of this person's calendars, or None (unknown, or someone else's: the engine only lists theirs)."""
    return next((c for c in calendars if c.get("id") == calendar_id), None)


def view(calendar: dict, status: dict) -> dict:
    """What the Calendar page shows for one calendar."""
    return {"id": calendar.get("id"), "name": calendar.get("name") or "Calendar",
            "masked": calendar.get("ics_url_masked") or "", "enabled": calendar.get("enabled", True) is not False,
            "last_sync": parse_time(status.get("last_sync")),
            "error": without_links(status.get("last_error")) if status.get("last_error") else ""}


def last_read(engine: EngineClient, calendar_id: str) -> dict:
    """The last read of one calendar; {} when the engine can't say (the page still lists the calendar)."""
    try:
        return engine.calendar_status_one(calendar_id)
    except EngineError:
        return {}
