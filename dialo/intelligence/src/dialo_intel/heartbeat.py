"""Heartbeats of Dialo's background loops. Each loop calls `beat` as it starts a pass; a loop with no pass for three
times its interval (or its own longer limit, for loops whose passes wait on Claude) has stalled. A pass made of many
slow steps calls `progress` after each, so only a pass that stops moving stalls. /readyz and System health read them;
with DIALO_EXIT_WHEN_STALLED the watchdog stops Dialo so its container restarts.

The heartbeats live in this process only: they describe the loops running here.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Callable

log = logging.getLogger("dialo.heartbeat")
STALE_AFTER = 3                 # intervals without a pass before a loop counts as stalled
WATCH_EVERY_S = 30


@dataclass(frozen=True)
class Beat:
    name: str
    every_s: float
    stale_after_s: float
    at: float                   # monotonic time of the last pass, or of the last progress within it
    when: datetime              # when the last pass started, in UTC, for people

    def age_s(self, now: float) -> float:
        return max(0.0, now - self.at)

    def stale(self, now: float) -> bool:
        return self.age_s(now) > self.stale_after_s


class Heartbeats:
    def __init__(self, clock: Callable[[], float] = time.monotonic,
                 wall: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> None:
        self.clock, self._wall = clock, wall
        self._lock = threading.Lock()
        self._beats: dict[str, Beat] = {}

    def beat(self, name: str, every_s: float, stale_after_s: float | None = None) -> None:
        limit = float(stale_after_s) if stale_after_s is not None else STALE_AFTER * float(every_s)
        found = Beat(name, float(every_s), limit, self.clock(), self._wall())
        with self._lock:
            self._beats = {**self._beats, name: found}

    def progress(self, name: str) -> None:
        """A long pass is still moving: its loop's stall clock starts again (its last pass, interval and limit stay).
        A loop that hasn't started a pass yet is left alone."""
        with self._lock:
            found = self._beats.get(name)
            if found is not None:
                self._beats = {**self._beats, name: replace(found, at=self.clock())}

    def forget(self, name: str) -> None:
        with self._lock:
            self._beats = {k: v for k, v in self._beats.items() if k != name}

    def clear(self) -> None:
        with self._lock:
            self._beats = {}

    def all(self) -> list[Beat]:
        with self._lock:
            found = self._beats
        return sorted(found.values(), key=lambda b: b.name)

    def stale(self) -> list[Beat]:
        now = self.clock()
        return [b for b in self.all() if b.stale(now)]


HEARTBEATS = Heartbeats()


def beat(name: str, every_s: float, stale_after_s: float | None = None) -> None:
    """A loop starts a pass. `stale_after_s` replaces three intervals for loops whose passes can be long."""
    HEARTBEATS.beat(name, every_s, stale_after_s)


def progress(name: str) -> None:
    """A pass that does many slow things (routines, each waiting on Claude) finished one: it is still moving."""
    HEARTBEATS.progress(name)


def forget(name: str) -> None:
    """A loop ended on purpose (a meeting's live notes are done): it is no longer watched."""
    HEARTBEATS.forget(name)


def rows() -> list[dict]:
    """Every loop for System health: name, last pass, interval, and whether it has stalled."""
    now = HEARTBEATS.clock()
    return [{"name": b.name, "when": b.when, "every_s": int(b.every_s), "stale": b.stale(now)}
            for b in HEARTBEATS.all()]


def watchdog(done: threading.Event, stop: Callable[[], None], every_s: float | None = None,
             beats: Heartbeats | None = None) -> None:
    """Call `stop` once a loop has stalled (Dialo then shuts down and its container restarts); returns after that,
    or when `done` is set. Looks every `every_s` seconds (WATCH_EVERY_S when not given)."""
    while not done.wait(WATCH_EVERY_S if every_s is None else every_s):
        stalled = (beats or HEARTBEATS).stale()
        if stalled:
            log.error("background loop stalled (%s): stopping Dialo so it restarts", ", ".join(b.name for b in stalled))
            stop()
            return
