"""What the meetings list and the meeting page show: filters, durations, relative times, the speaker-grouped
transcript (with where to seek in the recording), and the meeting's facts."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from dialo_intel.call_stats import speaker_colours
from dialo_intel.engine_client import meeting_ref
from dialo_intel.models import Line

GROUP_GAP_MS = 60_000             # a speaker's lines within a minute read as one block
STATUS_LABELS = {"completed": "Done", "active": "Live", "failed": "Failed", "requested": "Starting",
                 "joining": "Joining", "awaiting_admission": "In the lobby", "stopping": "Leaving",
                 "scheduled": "Scheduled", "idle": "Planned", "not_recorded": "Not recorded"}
STATUS_TONES = {"completed": "good", "active": "hot", "failed": "bad", "awaiting_admission": "warn",
                "joining": "warn", "requested": "warn", "stopping": "warn", "not_recorded": "bad"}
# Why a notetaker came back with nothing: the engine's completion reasons, in plain words
NOTHING_RECORDED = {
    "awaiting_admission_timeout": "Nobody let the notetaker in from the lobby within 15 minutes",
    "awaiting_admission_rejected": "Someone in the meeting declined to let the notetaker in",
    "join_failure": "The notetaker couldn't join the meeting",
    "startup_alone": "Nobody else was in the meeting when the notetaker arrived",
    "auth_session_missing": "The notetaker needed a sign-in it doesn't have",
    "validation_error": "The meeting link couldn't be used",
}
STOP_REASONS = {
    **NOTHING_RECORDED,
    "stopped": "Stopped from Dialo",
    "left_alone": "Left when everyone else had gone",
    "evicted": "Removed from the meeting by someone in it",
    "max_bot_time_exceeded": "Reached the longest recording time",
}


def ago(when: datetime | None, now: datetime | None = None) -> str:
    """'just now', '12 min ago', '4 h ago', 'yesterday', '3 days ago', or the date."""
    if when is None:
        return ""
    seconds = int(((now or datetime.now(timezone.utc)) - when).total_seconds())
    if seconds < 0:
        return "soon"
    for limit, unit, size in ((60, "", 1), (3600, "min", 60), (86_400, "h", 3600)):
        if seconds < limit:
            return "just now" if not unit else f"{seconds // size} {unit} ago"
    days = seconds // 86_400
    return "yesterday" if days == 1 else f"{days} days ago" if days < 14 else when.strftime("%d %b %Y")


def duration(start: datetime | None, end: datetime | None) -> str:
    if start is None or end is None or end < start:
        return ""
    minutes = round((end - start).total_seconds() / 60)
    return "under 1 min" if minutes < 1 else f"{minutes} min" if minutes < 60 else f"{minutes // 60} h {minutes % 60:02d} min"


def status_label(status: str) -> str:
    return STATUS_LABELS.get((status or "").lower(), (status or "unknown").replace("_", " "))


def status_tone(status: str) -> str:
    return STATUS_TONES.get((status or "").lower(), "")


def stop_reason(row: dict) -> str:
    """Why the notetaker left, in plain words ('' when the engine doesn't say)."""
    data = row.get("data") or {}
    reason = str(data.get("completion_reason") or "").lower()
    if reason:
        return STOP_REASONS.get(reason, reason.replace("_", " ").capitalize())
    if (row.get("status") or "").lower() == "failed":
        stage = str(data.get("failure_stage") or "").replace("_", " ")
        return f"The notetaker failed while {stage}" if stage else "The notetaker failed"
    return ""


def not_recorded(row: dict) -> str | None:
    """The reason this meeting has no recording, or None when it has (or may still get) one."""
    status = (row.get("status") or "").lower()
    reason = str((row.get("data") or {}).get("completion_reason") or "").lower()
    if status == "failed" or reason in NOTHING_RECORDED:
        return stop_reason(row)
    return None


def display_status(row: dict) -> str:
    return "not_recorded" if not_recorded(row) is not None else (row.get("status") or "").lower()


def matches(row: dict, query: str, platform: str, status: str, shown_status: str | None = None) -> bool:
    """The meetings-list filters: free text over title and meeting id, plus platform and status."""
    ref = meeting_ref(row)
    if platform and ref.platform.lower() != platform:
        return False
    if status and (shown_status if shown_status is not None else display_status(row)) != status:
        return False
    text = f"{ref.title or ''} {ref.native_id} {ref.platform}".lower()
    return all(word in text for word in query.lower().split())


@dataclass(frozen=True)
class Block:
    speaker: str
    colour: int
    label: str                    # mm:ss (or h:mm:ss) into the recording
    seek_s: float                 # where the audio player should jump
    texts: tuple[str, ...] = field(default_factory=tuple)


def _clock(seconds: float) -> str:
    whole = max(0, int(seconds))
    hours, rest = divmod(whole, 3600)
    return f"{hours}:{rest // 60:02d}:{rest % 60:02d}" if hours else f"{rest // 60:02d}:{rest % 60:02d}"


def transcript_blocks(lines: list[Line], source: str) -> list[Block]:
    """Consecutive lines from one speaker become one block. Whisper times already count from the start
    of the recording; Teams caption times are clock times, so they count from the first caption."""
    if not lines:
        return []
    origin = 0 if source == "whisper" else lines[0].start_ms
    colours = speaker_colours(lines)
    blocks: list[Block] = []
    last_ms = None
    for line in lines:
        colour = colours[line.speaker]
        seconds = max(0, line.start_ms - origin) / 1000
        if blocks and blocks[-1].speaker == line.speaker and last_ms is not None and line.start_ms - last_ms <= GROUP_GAP_MS:
            blocks[-1] = Block(blocks[-1].speaker, blocks[-1].colour, blocks[-1].label, blocks[-1].seek_s,
                               (*blocks[-1].texts, line.text))
        else:
            blocks.append(Block(line.speaker, colour, _clock(seconds), seconds, (line.text,)))
        last_ms = line.start_ms
    return blocks


def facts(row: dict, lines: list[Line]) -> dict:
    """The meeting-info panel."""
    ref = meeting_ref(row)
    shown = display_status(row)
    return {"platform": ref.platform.capitalize(), "when": ref.started_at, "duration": duration(ref.started_at, ref.ended_at),
            "status": status_label(shown), "tone": status_tone(shown), "reason": stop_reason(row),
            "speakers": len({line.speaker for line in lines}),
            "words": sum(len(line.text.split()) for line in lines)}
