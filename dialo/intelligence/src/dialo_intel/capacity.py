"""How many notetakers Dialo runs at once. Each one is a browser in a meeting on this server, and past what the
server can transcribe live transcripts lag or fail, so DIALO_MAX_LIVE_NOTETAKERS caps them (default 4; 0 means no
limit). At the cap a send is refused, and the planner leaves a meeting that is about to start unarmed, both saying
"Dialo is at capacity"; the planner arms it again on a later pass once a notetaker has left.

The count asks every account's engine at once, within a short deadline. An account that doesn't answer in time
isn't counted, so the cap is applied to a lower bound: it can let one notetaker too many through while an engine
is slow, but never refuses one that fits.
"""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from dialo_intel.recording_plan import Decision, Planned

log = logging.getLogger("dialo.capacity")
COUNT_DEADLINE_S = 1.5       # the longest a send or a planner pass waits for the count
CALL_TIMEOUT_S = 1.5
SOON = timedelta(minutes=5)  # the planner caps meetings starting this soon; it passes every minute
FINISHED = frozenset({"completed", "failed"})
AT_CAPACITY = "Dialo is at capacity: it was already running as many notetakers as it can at once"
FULL = ("Dialo is at capacity: {live} notetakers are in meetings now, the most this server runs at once. "
        "Try again when one leaves.")
# Shared by every count, so engines that hang tie up at most these threads (until their own call timeout)
_ASK = ThreadPoolExecutor(max_workers=16, thread_name_prefix="dialo-capacity")


@dataclass(frozen=True)
class LiveCount:
    live: int                # notetakers counted in meetings now
    cap: int                 # 0: no limit
    complete: bool           # every account answered in time

    @property
    def at_capacity(self) -> bool:
        return self.cap > 0 and self.live >= self.cap


def _running(accounts, user) -> int | None:
    """How many of this account's notetakers are running; None when its engine can't say in time."""
    try:
        rows = accounts.engine_for(user).running_bots(timeout=CALL_TIMEOUT_S)
    except Exception as error:                      # can't tell: never break a send or a pass over it
        log.info("notetaker count: an account couldn't be read (%s)", error.__class__.__name__)
        return None
    return sum(1 for row in rows if isinstance(row, dict) and str(row.get("status") or "").lower() not in FINISHED)


def live_count(accounts, cap: int, deadline_s: float | None = None) -> LiveCount:
    """Every account's running notetakers, asked all at once within the deadline."""
    people = [u for u in accounts.users.all() if u.active and u.engine_key]
    asked = [_ASK.submit(_running, accounts, person) for person in people]
    done, pending = wait(asked, timeout=COUNT_DEADLINE_S if deadline_s is None else deadline_s)
    for future in pending:
        future.cancel()                             # not started yet: never asked
    answers = [future.result() for future in done]
    live = sum(a for a in answers if a is not None)
    return LiveCount(live, max(0, int(cap)), not pending and None not in answers)


def refusal(accounts, settings) -> str:
    """Why a notetaker can't be sent now ('' when it can)."""
    cap = settings.max_live_notetakers
    if cap <= 0:
        return ""
    count = live_count(accounts, cap)
    return FULL.format(live=count.live) if count.at_capacity else ""


def _soon(item: Planned, now: datetime) -> bool:
    return item.at is not None and item.at <= now + SOON


def limit_plan(decisions: list[Decision], items: dict[int, Planned], live: int, cap: int,
               now: datetime) -> list[Decision]:
    """The decisions with meetings about to start left unarmed past the cap; the earliest keep the free places."""
    if cap <= 0:
        return decisions
    starting = sorted((d for d in decisions if d.record and _soon(items[d.row_id], now)),
                      key=lambda d: (items[d.row_id].at, d.row_id))
    over = {d.row_id for d in starting[max(0, cap - live):]}
    return [replace(d, record=False, reason=AT_CAPACITY, recorder_id=None) if d.row_id in over else d
            for d in decisions]


def cap_plan(decisions: list[Decision], items: dict[int, Planned], accounts, settings,
             now: datetime) -> list[Decision]:
    """The planner's check before it arms: counts the live notetakers only when a meeting is about to start."""
    cap = settings.max_live_notetakers
    if cap <= 0 or not any(d.record and _soon(items[d.row_id], now) for d in decisions):
        return decisions
    return limit_plan(decisions, items, live_count(accounts, cap).live, cap, now)
