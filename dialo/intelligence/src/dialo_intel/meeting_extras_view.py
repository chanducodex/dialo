"""What the meeting page and the meetings list need for the in-meeting chat, meetings planned by hand,
"Send now" / "Send again", and repeat runs of one meeting shown as one row.

Pure functions over engine rows.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from dialo_intel import meeting_view as view
from dialo_intel.engine_client import LIVE_STATUSES, parse_time
from dialo_intel.recording_plan import TRUSTED_PLANS
from dialo_intel.sharing import meeting_key, meeting_time

REPEAT_WINDOW = timedelta(hours=3)      # the notetaker re-joining the same meeting within this counts as one meeting
SEND_AGAIN_WINDOW = timedelta(hours=3)
PLANNED_STATES = {"scheduled", "idle"}
MS_EPOCH = 10 ** 11                     # a chat timestamp this large is milliseconds since 1970
S_EPOCH = 10 ** 8                       # this large: seconds since 1970; smaller: seconds into the meeting
MAX_CHAT_TEXT = 4000


@dataclass(frozen=True)
class ChatLine:
    sender: str
    text: str
    when: datetime | None
    from_bot: bool


def meeting_link(row: dict) -> str | None:
    """The meeting's join link, as the engine built it from the invite or the link the notetaker was sent to."""
    data = row.get("data") or {}
    link = row.get("constructed_meeting_url") or data.get("constructed_meeting_url") or data.get("meeting_url")
    return str(link) if isinstance(link, str) and link.startswith("https://") else None


def is_planned(row: dict) -> bool:
    return (row.get("status") or "").lower() in PLANNED_STATES


def is_manual_plan(row: dict) -> bool:
    """A planned meeting someone made by hand (not one from a calendar feed, which the calendar owns)."""
    data = row.get("data") or {}
    return is_planned(row) and not any(data.get(k) for k in TRUSTED_PLANS)


def can_send_again(row: dict, now: datetime) -> bool:
    """The notetaker is out of the meeting (it left, dropped, was removed or never got in), the meeting's link is
    known, and that was within three hours: the meeting may still be going, so it can be sent back in."""
    status = (row.get("status") or "").lower()
    if not status or status in LIVE_STATUSES or is_planned(row) or meeting_link(row) is None:
        return False
    times = [t for t in (parse_time(row.get("end_time")), meeting_time(row)) if t is not None]
    return bool(times) and abs(now - max(times)) <= SEND_AGAIN_WINDOW


def send_again_note(row: dict) -> str:
    """Why Send again is offered, in a line."""
    if view.not_recorded(row) is not None:
        return "The notetaker didn't record this meeting. If it's still going, send it back in."
    return "The notetaker has left. If the meeting is still going, send it back in."


def _when(stamp, start: datetime | None) -> datetime | None:
    try:
        value = float(stamp)
    except (TypeError, ValueError):
        return None
    if value >= MS_EPOCH:
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc)
    if value >= S_EPOCH:
        return datetime.fromtimestamp(value, tz=timezone.utc)
    return start + timedelta(seconds=max(0.0, value)) if start is not None else None


def chat_lines(row: dict, fetched: list) -> list[ChatLine]:
    """Messages typed into the meeting chat, from the meeting row and the engine's chat route, merged once
    and in time order. Text is kept as typed: templates escape it."""
    start = parse_time(row.get("start_time"))
    stored = (row.get("data") or {}).get("chat_messages")
    seen, lines = set(), []
    for message in [*(stored if isinstance(stored, list) else []), *(fetched or [])]:
        if not isinstance(message, dict):
            continue
        sender, text = str(message.get("sender") or "").strip(), str(message.get("text") or "").strip()
        if not text:
            continue
        key = (sender, text, message.get("timestamp"))
        if key in seen:
            continue
        seen.add(key)
        lines.append(ChatLine(sender=sender or "Someone", text=text[:MAX_CHAT_TEXT],
                              when=_when(message.get("timestamp"), start), from_bot=bool(message.get("is_from_bot"))))
    return sorted(lines, key=lambda line: (line.when is None, line.when or datetime.min.replace(tzinfo=timezone.utc)))


def _run_key(row: dict):
    key = meeting_key(row)
    return (row.get("user_id"), *key) if key else None


def _same_run(a: dict, b: dict) -> bool:
    key_a, when_a, when_b = _run_key(a), meeting_time(a), meeting_time(b)
    return (key_a is not None and key_a == _run_key(b) and when_a is not None and when_b is not None
            and abs(when_a - when_b) <= REPEAT_WINDOW)


def group_runs(entries: list[dict]) -> list[dict]:
    """Meetings-list entries (newest first) with repeat runs of one meeting folded into the newest one:
    it gains `runs` (how many) and `other_runs` (the older row ids). Rows that aren't real runs pass through.
    Linear: each row's key and time are worked out once, and a row is compared only with earlier rows of its key."""
    out: list[dict] = []
    leaders: dict[tuple, list[tuple[int, datetime]]] = {}       # run key -> (place in `out`, time) of each row kept
    for entry in entries:
        row = entry["row"]
        key, when = _run_key(row), meeting_time(row)
        timed = bool(entry.get("link")) and key is not None and when is not None
        if timed and not is_planned(row):
            leader = next((i for i, at in leaders.get(key, ()) if abs(at - when) <= REPEAT_WINDOW), None)
            if leader is not None:
                kept = out[leader]
                out[leader] = {**kept, "runs": kept["runs"] + 1, "other_runs": (*kept["other_runs"], row["id"])}
                continue
        if timed:
            leaders.setdefault(key, []).append((len(out), when))
        out.append({**entry, "runs": 1, "other_runs": ()})
    return out


def other_runs(rows: list[dict], row: dict) -> list[dict]:
    """The other times the same notetaker was in this meeting, oldest first."""
    found = [r for r in rows if r.get("id") != row.get("id") and not is_planned(r) and _same_run(row, r)]
    return sorted(found, key=lambda r: meeting_time(r) or datetime.min.replace(tzinfo=timezone.utc))
