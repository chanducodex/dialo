"""One bounded line for every analysis, automatic or asked for.

Each analysis is a long Claude call, so only a few run at once (WORKERS). The rest wait in order: one someone asked
for on the meeting page first, then by when the meeting ended, earliest first. A meeting is never in the line twice:
asking again gets the run already waiting or under way. Worker threads start when there is work and end after a
quiet minute.
"""
from __future__ import annotations

import heapq
import itertools
import logging
import threading
from collections.abc import Callable
from concurrent.futures import Future
from datetime import datetime

log = logging.getLogger("dialo.analysis")
WORKERS = 2
IDLE_S = 60.0
ASKED, AUTOMATIC = 0, 1                         # priority: a person waiting on the page goes first


class AnalysisQueue:
    def __init__(self, workers: int = WORKERS, idle_s: float = IDLE_S) -> None:
        self.workers, self._idle_s = max(1, int(workers)), idle_s
        self._cond = threading.Condition()
        self._waiting: list[tuple] = []         # heap of (priority, ended, order, meeting id, job)
        self._futures: dict[int, Future] = {}   # waiting or running
        self._running: set[int] = set()
        self._threads = 0
        self._order = itertools.count()

    def submit(self, meeting_id: int, job: Callable[[], object], *, ended_at: datetime | None = None,
               asked: bool = False) -> Future:
        """Queue `job` for this meeting (or return the run already queued or under way for it)."""
        with self._cond:
            found = self._futures.get(meeting_id)
            if found is not None:
                return found
            future: Future = Future()
            ended = ended_at.timestamp() if ended_at is not None else float("inf")
            heapq.heappush(self._waiting, (ASKED if asked else AUTOMATIC, ended, next(self._order), meeting_id, job))
            self._futures[meeting_id] = future
            if self._threads < min(self.workers, len(self._waiting) + len(self._running)):
                self._threads += 1
                threading.Thread(target=self._work, daemon=True, name="dialo-analysis").start()
            self._cond.notify()
            return future

    def holds(self, meeting_id: int) -> bool:
        with self._cond:
            return meeting_id in self._futures

    @property
    def running(self) -> int:
        with self._cond:
            return len(self._running)

    @property
    def waiting(self) -> int:
        with self._cond:
            return len(self._waiting)

    def _next(self) -> tuple | None:
        with self._cond:
            if not self._waiting:
                self._cond.wait(self._idle_s)
            if not self._waiting:
                self._threads -= 1
                return None
            *_, meeting_id, job = heapq.heappop(self._waiting)
            self._running.add(meeting_id)
            return meeting_id, job, self._futures[meeting_id]

    def _work(self) -> None:
        while (taken := self._next()) is not None:
            meeting_id, job, future = taken
            try:
                future.set_result(job())
            except BaseException as error:      # the job reports its own failures; never lose the worker
                log.warning("analysis job for meeting %s raised: %s", meeting_id, error)
                future.set_exception(error)
            finally:
                with self._cond:
                    self._running.discard(meeting_id)
                    self._futures.pop(meeting_id, None)
