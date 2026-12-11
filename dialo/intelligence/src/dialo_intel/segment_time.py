"""Where in a meeting a transcript segment falls: seconds from the meeting's start.

The engine's segment ``start``/``end`` carry one of two meanings, depending on what produced the segment: seconds
into the meeting (the transcript built after the call) or clock time as epoch seconds (the live pipeline). A value at
or above EPOCH_THRESHOLD_S is clock time, and becomes an offset from the meeting's start; anything below already is
one. The engine draws the line at the same value.
"""
from __future__ import annotations

import math
from collections.abc import Iterable

EPOCH_THRESHOLD_S = 1_000_000_000          # 2001-09-09: no meeting offset gets near it


def _seconds(value) -> float | None:
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return seconds if math.isfinite(seconds) else None


def is_clock_time(value) -> bool:
    seconds = _seconds(value)
    return seconds is not None and seconds >= EPOCH_THRESHOLD_S


def offset_seconds(value, meeting_start: float | None) -> float:
    """Seconds from the meeting's start (never negative). Clock time with no known meeting start counts as 0."""
    seconds = _seconds(value)
    if seconds is None:
        return 0.0
    if seconds < EPOCH_THRESHOLD_S:
        return max(0.0, seconds)
    return max(0.0, seconds - meeting_start) if meeting_start is not None else 0.0


def first_clock_time(segments: Iterable) -> float | None:
    """The earliest clock-time start among the segments, or None when none uses clock time."""
    starts = [_seconds(s.get("start")) for s in segments if isinstance(s, dict) and is_clock_time(s.get("start"))]
    return min(starts) if starts else None


def has_clock_time(lines: Iterable) -> bool:
    """True when any transcript line's start_ms is clock time (epoch milliseconds), as Teams captions are stamped."""
    return any(is_clock_time(line.start_ms / 1000) for line in lines)


def lines_in_meeting_time(lines: Iterable, meeting_start: float | None) -> list:
    """New transcript lines whose start_ms is time into the meeting. With no known meeting start, the first clock-time
    line is the zero."""
    listed = list(lines)
    clock = [line.start_ms / 1000 for line in listed if is_clock_time(line.start_ms / 1000)]
    if not clock:
        return listed
    base = meeting_start if meeting_start is not None else min(clock)
    return [line.model_copy(update={"start_ms": round(offset_seconds(line.start_ms / 1000, base) * 1000)})
            if is_clock_time(line.start_ms / 1000) else line
            for line in listed]


def in_meeting_time(segments: Iterable, meeting_start: float | None) -> list:
    """New segments whose start/end are seconds from the meeting's start. With no known meeting start, the first
    clock-time line is the zero, so lines keep their spacing instead of all reading 0:00."""
    listed = list(segments)
    base = meeting_start if meeting_start is not None else first_clock_time(listed)
    shifted = []
    for item in listed:
        if not isinstance(item, dict):
            shifted.append(item)
            continue
        start = item.get("start")
        end = item.get("end", start)
        shifted.append({**item, "start": offset_seconds(start, base), "end": offset_seconds(end, base)})
    return shifted
