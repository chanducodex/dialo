"""Calendar and engine values as the words people read: how each invitee answered, and the notetaker's timeline."""
from __future__ import annotations

from dialo_intel import meeting_view as view

# The calendar's PARTSTAT values (RFC 5545), as an invitee list shows them
INVITE_ANSWERS = {"accepted": "Accepted", "declined": "Declined", "tentative": "Maybe", "needs-action": "No reply",
                  "delegated": "Delegated"}
ENDED = frozenset({"completed", "failed"})


def invite_answer(partstat) -> str | None:
    """'NEEDS-ACTION' -> 'No reply'; None when the invite doesn't say."""
    value = str(partstat or "").strip().lower()
    if not value:
        return None
    return INVITE_ANSWERS.get(value, value.replace("-", " ").replace("_", " ").capitalize())


def timeline_step(status, row: dict) -> str:
    """One step of the notetaker's timeline: its status label, and why it left on the step where it ended."""
    value = str(status or "").strip().lower()
    label = view.status_label(value)
    why = view.stop_reason(row) if value in ENDED else ""
    return f"{label}: {why}" if why else label
