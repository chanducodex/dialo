"""Many engine reads at once, with a deadline.

A page (or a background pass) that needs something from every person's engine account asks them all side by side
and uses what came back in time: a call that fails or is still running at the deadline is reported in its Outcome,
never raised, so one slow or broken account can neither hold the page up nor empty it. Each fan-out has its own
small pool; a call still running at the deadline is abandoned (its thread ends with the engine client's own
timeout) and calls that hadn't started are cancelled.
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from typing import Generic, TypeVar

log = logging.getLogger("dialo.fanout")
T = TypeVar("T")
PAGE_DEADLINE_S = 8.0          # a page shows what arrived by then, with a note about the rest
CALL_TIMEOUT_S = 5.0           # for engine calls that accept their own timeout
MAX_WORKERS = 16


@dataclass(frozen=True)
class Outcome(Generic[T]):
    value: T | None = None
    error: BaseException | None = None
    late: bool = False             # still running at the deadline

    @property
    def ok(self) -> bool:
        return self.error is None and not self.late


def fan_out(calls: Sequence[Callable[[], T]], deadline_s: float = PAGE_DEADLINE_S,
            max_workers: int = MAX_WORKERS) -> list[Outcome[T]]:
    """Run every call side by side (at most `max_workers` at a time) and return their outcomes in the order given,
    within `deadline_s` seconds."""
    if not calls:
        return []
    pool = ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(calls))), thread_name_prefix="dialo-fanout")
    try:
        futures = [pool.submit(call) for call in calls]
        finished, unfinished = wait(futures, timeout=max(0.0, deadline_s))
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    if unfinished:
        log.warning("fan-out: %d of %d engine calls didn't answer within %.1f s", len(unfinished), len(calls), deadline_s)
    return [_outcome(future, future in finished) for future in futures]


def _outcome(future: Future, finished: bool) -> Outcome:
    if not finished:
        return Outcome(late=True)
    error = future.exception()
    return Outcome(error=error) if error is not None else Outcome(value=future.result())
