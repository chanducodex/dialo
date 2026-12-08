"""Who was in a meeting: everyone who was part of a meeting may open its recording and notes.

The engine keeps one meeting row per account. A person was part of a colleague's recorded meeting only
by facts the person doesn't control:
- the recorder's own invite lists the person's email (`invited`), for accounts an admin added, or
- the person's own notetaker was admitted to the same meeting (same platform and meeting id, about the
  same time, and its history has an "active" step: `was_in`).

The person's own calendar is never proof: anyone can save an event with any meeting link, time and guests.
The time matters too: a recurring Teams meeting keeps the same join link for every occurrence, and being in
one occurrence must not open all the others.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from dialo_intel.engine_client import parse_time
from dialo_intel.recording_plan import TRUSTED_PLANS, got_in

SAME_MEETING_WINDOW = timedelta(hours=3)


def meeting_time(row: dict) -> datetime | None:
    """When the meeting happened (or is planned): the calendar time, else when the bot started."""
    data = row.get("data") or {}
    return parse_time(data.get("scheduled_at")) or parse_time(row.get("start_time"))


def meeting_key(row: dict) -> tuple[str, str] | None:
    platform, native = (row.get("platform") or "").lower(), str(row.get("native_meeting_id") or "")
    return (platform, native) if platform and native else None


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


def bot_row(row: dict) -> bool:
    """A row where the person's own notetaker was sent (not just planned)."""
    return (row.get("status") or "").lower() not in {"scheduled", "idle", ""}


def could_show(mine: dict, theirs: dict) -> bool:
    """`mine` is a notetaker of the person's own at the same meeting: read it in full to see if it got in."""
    return bot_row(mine) and same_meeting(mine, theirs)


def was_in(my_rows: list[dict], theirs: dict) -> bool:
    """The person's own notetaker was admitted to the meeting `theirs`. Rows need their history (the
    engine's meeting list leaves it out), so pass rows read one by one."""
    return any(could_show(row, theirs) and got_in(row) for row in my_rows)
