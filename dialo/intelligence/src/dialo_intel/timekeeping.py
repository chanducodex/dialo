"""Timekeeping for a live call: time left until the scheduled end, a nudge past halfway naming the agenda items still
open, and a warning in the last five minutes to agree next steps. Pure: the caller passes the times and open items."""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime

WRAP_UP_MIN = 5
NEXT_STEPS = "agree next steps and who does what."


@dataclass(frozen=True)
class Timing:
    phase: str                    # unknown (no end known) | on | midway | wrap (last minutes) | over
    minutes_left: int | None
    minutes_in: int | None
    minutes_over: int = 0
    nudge: str = ""

    @property
    def label(self) -> str:
        if self.phase == "over":
            return f"{self.minutes_over} min over" if self.minutes_over else "Time's up"
        if self.minutes_left is not None:
            return f"{self.minutes_left} min left"
        return f"{self.minutes_in} min in" if self.minutes_in is not None else ""

    @property
    def warn(self) -> bool:
        return self.phase in ("wrap", "over")


def _listed(items: tuple[str, ...]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + f" and {items[-1]}"


def _minutes(seconds: float) -> int:
    return max(0, math.ceil(seconds / 60))


def timing(start: datetime | None, end: datetime | None, now: datetime, open_items: tuple[str, ...]) -> Timing:
    """Where the call is against its schedule. `open_items`: the agenda items not covered yet, in order."""
    minutes_in = max(0, int((now - start).total_seconds() // 60)) if start is not None else None
    if end is None:
        return Timing("unknown", None, minutes_in)
    left_s = (end - now).total_seconds()
    if left_s <= 0:
        over = int(-left_s // 60)
        return Timing("over", 0, minutes_in, over, f"The scheduled time is up: {NEXT_STEPS}")
    left = _minutes(left_s)
    if left <= WRAP_UP_MIN:
        return Timing("wrap", left, minutes_in, 0, f"{left} min left: {NEXT_STEPS}")
    if start is not None and now >= start + (end - start) / 2:
        nudge = f"Past halfway. Still to cover: {_listed(open_items)}." if open_items else ""
        return Timing("midway", left, minutes_in, 0, nudge)
    return Timing("on", left, minutes_in)
