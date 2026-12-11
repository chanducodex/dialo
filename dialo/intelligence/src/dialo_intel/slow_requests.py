"""A watchdog for requests that hang. When one runs far longer than any page should, the log gets where every thread is
(once per request): the evidence needed to find a deadlock in a running server. Code locations only, never data:
a request shows as its method and path, with share-link tokens blanked and no query string.
Long-lived streams (the live transcript, recordings) are expected to run long and are left out."""
from __future__ import annotations

import itertools
import logging
import sys
import threading
import time
import traceback

from dialo_intel.log_redact import endpoint

log = logging.getLogger("dialo.slow")
SLOW_AFTER_S = 60
CHECK_EVERY_S = 15
MAX_FRAMES = 30
LONG_BY_DESIGN = ("/live/stream", "/recording")


class SlowRequests:
    def __init__(self, slow_after_s: float = SLOW_AFTER_S, clock=time.monotonic) -> None:
        self.slow_after_s, self.clock = slow_after_s, clock
        self._open: dict[int, tuple[str, float]] = {}
        self._reported: set[int] = set()
        self._ids = itertools.count(1)
        self._lock = threading.Lock()

    def start(self, method: str, path: str) -> int | None:
        if path.endswith(LONG_BY_DESIGN):
            return None
        rid = next(self._ids)
        with self._lock:
            self._open[rid] = (f"{method} {endpoint(path)}", self.clock())     # never a link token or query
        return rid

    def end(self, rid: int | None) -> None:
        if rid is None:
            return
        with self._lock:
            self._open.pop(rid, None)
            self._reported.discard(rid)

    def check(self) -> list[str]:
        """Requests that just became slow; logs every thread's stack once for them."""
        now = self.clock()
        with self._lock:
            fresh = [(rid, what, now - began) for rid, (what, began) in self._open.items()
                     if now - began >= self.slow_after_s and rid not in self._reported]
            self._reported.update(rid for rid, _what, _age in fresh)
        if fresh:
            log.warning("slow requests: %s\n%s", "; ".join(f"{what} for {age:.0f}s" for _rid, what, age in fresh),
                        thread_stacks())
        return [what for _rid, what, _age in fresh]

    def run(self, stop: threading.Event, every_s: float = CHECK_EVERY_S) -> None:
        while not stop.wait(every_s):
            try:
                self.check()
            except Exception:                        # the watchdog must never take the server down
                log.warning("slow-request check failed", exc_info=True)


def thread_stacks() -> str:
    names = {t.ident: t.name for t in threading.enumerate()}
    parts = []
    for ident, frame in sys._current_frames().items():
        stack = "".join(traceback.format_stack(frame)[-MAX_FRAMES:])
        parts.append(f"--- thread {names.get(ident, ident)}\n{stack}")
    return "\n".join(parts)
