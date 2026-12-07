"""Who was in a meeting: everyone who was part of a meeting may open its recording and notes.

The engine keeps one meeting row per account. A person was part of a colleague's recorded meeting
when the calendar invite lists their email, or when one of their own rows (from their calendar, or
because they sent the notetaker) has the same platform and meeting id at about the same time. The time matters: a recurring Teams meeting keeps the
same join link for every occurrence, and being in one occurrence must not open all the others.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from dialo_intel.engine_client import parse_time

SAME_MEETING_WINDOW = timedelta(hours=3)


def meeting_time(row: dict) -> datetime | None:
    """When the meeting happened (or is planned): the calendar time, else when the bot started."""
    data = row.get("data") or {}
    return parse_time(data.get("scheduled_at")) or parse_time(row.get("start_time"))


def meeting_key(row: dict) -> tuple[str, str] | None:
    platform, native = (row.get("platform") or "").lower(), str(row.get("native_meeting_id") or "")
    return (platform, native) if platform and native else None


TRUSTED_PLANS = ("calendar_managed", "calendar_sources", "sources")


def _engine_made(row: dict) -> bool:
    status = (row.get("status") or "").lower()
    data = row.get("data") or {}
    return status not in {"scheduled", "idle", ""} or any(bool(data.get(k)) for k in TRUSTED_PLANS)


def same_meeting(mine: dict, theirs: dict) -> bool:
    if not _engine_made(mine):
        return False
    key = meeting_key(mine)
    if key is None or key != meeting_key(theirs):
        return False
    when_mine, when_theirs = meeting_time(mine), meeting_time(theirs)
    return when_mine is not None and when_theirs is not None and abs(when_mine - when_theirs) <= SAME_MEETING_WINDOW


def invited(theirs: dict, email: str) -> bool:
    """The person's email is on the meeting's calendar invite (the engine keeps the ATTENDEE lines)."""
    wanted = (email or "").strip().lower()
    attendees = (theirs.get("data") or {}).get("attendees") or []
    return bool(wanted) and any(isinstance(a, dict) and (a.get("email") or "").strip().lower() == wanted
                                and str(a.get("partstat") or "").lower() != "declined" for a in attendees)


def was_in(my_rows: list[dict], theirs: dict) -> bool:
    """The same meeting is in the person's own list at the same time (the invite rule is `invited`)."""
    return any(same_meeting(row, theirs) for row in my_rows)
