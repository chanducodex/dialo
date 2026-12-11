"""Dialo's background worker threads, and waiting for them when Dialo stops.

On shutdown every loop is told to stop, then the workers get up to JOIN_S to finish the pass they are in (an email
being sent, a meeting being armed). Uvicorn first gives open requests 5 s, so the whole stop fits a 30 s container
stop grace period. A worker still running after that is named in the log and ends with the process.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable

log = logging.getLogger("dialo.workers")
JOIN_S = 22.0


class Workers:
    """The threads one Dialo app started, joined together at shutdown."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._threads: tuple[threading.Thread, ...] = ()

    def start(self, name: str, target: Callable, *args) -> threading.Thread:
        thread = threading.Thread(target=target, args=args, daemon=True, name=name)
        thread.start()
        self.watch(thread)
        return thread

    def watch(self, thread: threading.Thread) -> None:
        """Join a thread another part of Dialo started at shutdown too."""
        with self._lock:
            self._threads = (*self._threads, thread)

    def join_all(self, timeout_s: float = JOIN_S, clock: Callable[[], float] = time.monotonic) -> list[str]:
        """Wait for every worker until the deadline; returns the names of those still running."""
        with self._lock:
            threads = [t for t in self._threads if t.is_alive()]
        if not threads:
            return []
        log.info("stopping: waiting up to %d s for %d background workers (%s)", round(timeout_s), len(threads),
                 ", ".join(t.name for t in threads))
        started = clock()
        for thread in threads:
            thread.join(max(0.0, started + timeout_s - clock()))
        left = [t.name for t in threads if t.is_alive()]
        if left:
            log.warning("still running after %d s, ending with Dialo: %s", round(timeout_s), ", ".join(left))
        else:
            log.info("background workers stopped in %.1f s", clock() - started)
        return left


def start_watched(app, thread: threading.Thread) -> threading.Thread:
    """Start `thread` and, when the app keeps its workers (web.py), have it joined with them at shutdown."""
    thread.start()
    workers = getattr(getattr(app, "state", None), "workers", None)
    if isinstance(workers, Workers):
        workers.watch(thread)
    return thread
