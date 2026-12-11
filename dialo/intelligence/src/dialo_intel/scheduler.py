"""The recording planner: every minute (or soon after someone changes a choice), decide which notetaker
joins each upcoming calendar meeting.

The engine reads each person's calendar into planned meetings, and sends a notetaker to every planned
meeting that is "armed" when it starts. Dialo takes that choice over: it turns the engine's own
per-calendar auto-join off, and arms rows one by one with a per-meeting switch, which the engine's
calendar sync then leaves alone. Disarms go first, and a meeting's chosen row is armed only once its
other copies are confirmed disarmed, so a failed call never leaves two notetakers armed.

With DIALO_PLAN_RECORDINGS off the planner does nothing, and `hand_back` (run once at startup, or with
`dialo planner-handback`) gives control back to the engine: each person's calendar auto-join and their
upcoming calendar meetings are set from their rule again.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import Callable

from dialo_intel import capacity, heartbeat
from dialo_intel.accounts import Accounts
from dialo_intel.config import Settings
from dialo_intel.engine_client import EngineError, parse_time
from dialo_intel.engine_fanout import fan_out
from dialo_intel.plan_store import PlanStore
from dialo_intel.policy_store import planning_inputs, policy_at
from dialo_intel.recording_plan import (Decision, Planned, company_domains, notetaker_from_row, plan,
                                        planned_from_row)
from dialo_intel.users import User

log = logging.getLogger("dialo.planner")
GRACE = timedelta(minutes=15)          # the engine still sends a notetaker up to 10 min after the start
RECENT_ROWS = 25                       # recent meetings, to see notetakers in (or just out of) a meeting
RECENT_BOT = timedelta(hours=3)        # how far back a notetaker can still cover a meeting starting now
FINISHING = ("completed", "stopping", "needs_help", "needs_human_help")
HANDED_BACK = "handed_back"
MAX_UNKNOWN_PASSES = 3                 # how long an unreadable recorder keeps colleagues' rows disarmed
READ_DEADLINE_S = 30.0                 # everyone's meetings are read at once; an account still reading by then is unreadable
NOT_APPLIED = "Dialo couldn't update this meeting just now; it tries again every minute"
HELD = "Waiting until a colleague's copy of this meeting is switched off, so only one notetaker joins"


@dataclass(frozen=True)
class PlanRun:
    armed: int = 0
    disarmed: int = 0
    failed: int = 0                    # accounts whose meetings couldn't be read
    held: int = 0                      # rows left unarmed because a colleague's copy couldn't be disarmed


class RecordingPlanner:
    def __init__(self, accounts: Accounts, plans: PlanStore, settings: Settings,
                 clock: Callable[[], datetime] | None = None, max_unknown_passes: int = MAX_UNKNOWN_PASSES) -> None:
        self.accounts, self.plans, self.settings = accounts, plans, settings
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._max_unknown = max_unknown_passes
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self.last_run: tuple[datetime, PlanRun] | None = None      # shown on System health
        self._failures: dict[int, int] = {}
        self.watch: Callable[[User, list], None] | None = None     # sees each person's recent meetings (live_watch)

    @property
    def enabled(self) -> bool:
        return self.settings.plan_recordings

    def request(self) -> None:
        """Plan again soon (someone changed a rule, a switch or their calendar)."""
        self._wake.set()

    def wait_for_work(self, every_s: float, done: threading.Event) -> None:
        for _ in range(max(1, int(every_s))):
            if done.is_set() or self._wake.wait(1):
                break
        self._wake.clear()

    def run_once(self) -> PlanRun:
        if not self.enabled:
            return PlanRun()
        with self._lock:
            result = self._run()
            self.last_run = (self._clock(), result)
            return result

    # ---- reading everyone's meetings -------------------------------------------------------------
    def _takeover(self, user: User, engine) -> None:
        """Every pass: the engine's own auto-join stays off on each of the person's calendars (one added
        outside Dialo included), since Dialo arms meetings one by one. On their first pass, their old choice
        is carried over afterwards, so a failed call is simply tried again next pass."""
        calendars = engine.calendars()
        for found in calendars:
            if found.get("auto_join"):
                engine.update_calendar(found["id"], auto_join=False)
        if self.plans.rule(user.id) is None:
            was_on = any(found.get("auto_join", True) for found in calendars) if calendars else True
            self.plans.ensure_rule(user.id, policy_at(self.settings.data_dir).default_rule if was_on else "manual")

    def _read_user(self, user: User, now: datetime):
        engine = self.accounts.engine_for(user)
        self._takeover(user, engine)
        items = []
        for row in engine.planned_meetings():
            try:
                if not isinstance(row, dict) or str(row.get("status") or "").lower() != "scheduled":
                    continue
                item = planned_from_row(row, user.id)
            except (KeyError, TypeError, ValueError, AttributeError) as error:
                log.warning("planner: skipped a malformed meeting of account %s: %s", user.id, error)
                continue
            if item.at is not None and item.at >= now - GRACE:
                items.append(item)
        return items, self._notetakers(engine, user, now)

    def _notetakers(self, engine, user: User, now: datetime) -> list:
        """The person's notetakers that are in a meeting now, or were let in and left recently. The meeting
        list leaves the history out, so a finished one is read in full to see if it was ever let in."""
        notes = []
        recent = engine.meetings(limit=RECENT_ROWS)
        if self.watch is not None:
            self.watch(user, recent)                   # lobby alerts, live notes in every call
        for row in recent:
            try:
                if not isinstance(row, dict) or row.get("id") is None:
                    continue
                status = str(row.get("status") or "").lower()
                started = parse_time(row.get("start_time"))
                if status in FINISHING and (started is None or started < now - RECENT_BOT):
                    continue
                if status in FINISHING and "status_transition" not in (row.get("data") or {}):
                    row = engine.meeting(int(row["id"]))
                found = notetaker_from_row(row, user.id)
            except (EngineError, TypeError, ValueError, AttributeError, KeyError):
                found = None
            if found is not None:
                notes.append(found)
        return notes

    def _failed(self, user: User, error: Exception, unknown: set[int]) -> None:
        log.warning("planner: can't read account %s: %s", user.id, error)
        if isinstance(error, EngineError) and error.refused:
            self._failures.pop(user.id, None)          # refused: their meetings are gone from Dialo's view
            return
        self._failures[user.id] = self._failures.get(user.id, 0) + 1
        if self._failures[user.id] <= self._max_unknown:
            unknown.add(user.id)                       # down for now: don't replace their notetaker yet

    def _read(self, users: list[User], now: datetime):
        """Everyone's planned meetings and notetakers, read side by side within READ_DEADLINE_S. An account that errs
        or is still reading then is unreadable this pass (one person's account must not stop everyone's planning)."""
        items: dict[int, Planned] = {}
        notes, unknown, failed = [], set(), 0
        reads = fan_out([partial(self._read_user, user, now) for user in users], deadline_s=READ_DEADLINE_S)
        for user, read in zip(users, reads):
            if not read.ok:
                failed += 1
                self._failed(user, read.error or TimeoutError("no answer in time"), unknown)
                continue
            user_items, user_notes = read.value
            self._failures.pop(user.id, None)
            items.update({i.row_id: i for i in user_items})
            notes += user_notes
        return items, notes, unknown, failed

    # ---- applying ---------------------------------------------------------------------------------
    def _patch(self, user: User, row_id: int, on: bool) -> bool:
        try:
            self.accounts.engine_for(user).set_auto_join(row_id, on)
            return True
        except EngineError as error:
            log.warning("planner: can't %s meeting %s: %s", "arm" if on else "disarm", row_id, error)
            return False

    def _apply(self, decisions: list[Decision], items: dict[int, Planned], users: dict[int, User]):
        """Disarm first; arm a meeting's chosen row only once its other copies are confirmed off. Returns
        the decisions as actually applied, and the counts."""
        off: dict[int, bool] = {}
        disarmed = armed = held = 0
        for d in (d for d in decisions if not d.record):
            item = items[d.row_id]
            done = (not item.armed) or self._patch(users[d.user_id], d.row_id, False)
            disarmed += int(done and item.armed)
            off[d.row_id] = done
        # a chosen row waits only for the colleagues who stood down for it, never for someone who kept their own
        clear = {d.row_id: all(off.get(o.row_id, True) for o in decisions
                               if o.group == d.group and not o.record and o.recorder_id == d.user_id
                               and o.row_id != d.row_id)
                 for d in decisions if d.record}
        applied = []
        for d in decisions:
            item = items[d.row_id]
            if not d.record:
                applied.append(d if off[d.row_id] else replace(d, record=item.armed, reason=NOT_APPLIED))
            elif not clear[d.row_id]:
                # a colleague's copy is still armed and will record: make sure this one isn't as well
                held += 1
                done = (not item.armed) or self._patch(users[d.user_id], d.row_id, False)
                applied.append(replace(d, record=not done and item.armed, reason=HELD))
            elif item.armed and item.pinned:
                applied.append(d)
            elif self._patch(users[d.user_id], d.row_id, True):
                armed += 1
                applied.append(d)
            else:
                applied.append(replace(d, record=item.armed, reason=NOT_APPLIED))
        return applied, armed, disarmed, held

    def _run(self) -> PlanRun:
        now = self._clock()
        everyone = self.accounts.users.all()
        users = [u for u in everyone if u.active and u.engine_key]
        items, notes, unknown, failed = self._read(users, now)
        decisions = plan(list(items.values()), rules=self.plans.rules(), switches=self.plans.switches(),
                         domains=company_domains(self.settings.allowed_email_domains,
                                                 [u.email for u in everyone if u.active]),
                         notetakers=notes, previous=self.plans.previous_recorders(items.values()),
                         unknown_users=frozenset(unknown),
                         # only accounts an admin added can be vouched for
                         emails={u.id: u.email for u in everyone if u.active and u.vouched},
                         names={u.id: u.display_name for u in everyone}, now=now,
                         **planning_inputs(self.settings.data_dir, now))      # company policy, guests' objections
        decisions = capacity.cap_plan(decisions, items, self.accounts, self.settings, now)   # DIALO_MAX_LIVE_NOTETAKERS
        applied, armed, disarmed, held = self._apply(decisions, items, {u.id: u for u in users})
        self.plans.save(applied, items, now)
        self.plans.set_state(HANDED_BACK, "")          # planning again: hand back again if switched off later
        return PlanRun(armed, disarmed, failed, held)

    # ---- handing control back to the engine --------------------------------------------------------
    def _hand_back_user(self, user: User, rule: str, now: datetime) -> None:
        engine = self.accounts.engine_for(user)
        on = rule != "manual"                          # the engine can't tell external meetings apart
        for found in engine.calendars():               # every calendar of this person
            if bool(found.get("auto_join")) != on:
                engine.update_calendar(found["id"], auto_join=on)
        for row in engine.planned_meetings():
            try:
                item = planned_from_row(row, user.id) if str(row.get("status") or "").lower() == "scheduled" else None
            except (KeyError, TypeError, ValueError, AttributeError):
                item = None
            if item is None or not item.managed or item.at is None or item.at < now - GRACE:
                continue
            if item.armed != on or not item.pinned:
                engine.set_auto_join(item.row_id, on)

    def hand_back(self, force: bool = False) -> int:
        """Give recording back to the engine's own auto-join, once, after the planner was switched off.
        Returns how many people were handed back; a person whose engine can't be reached is tried again
        next time (the hand-back is only marked done when everyone succeeded)."""
        if self.enabled or (self.plans.state(HANDED_BACK) == "done" and not force):
            return 0
        now, rules, done, failed = self._clock(), self.plans.rules(), 0, 0
        for user in self.accounts.users.all():
            if user.id not in rules or not user.active or not user.engine_key:
                continue
            try:
                self._hand_back_user(user, rules[user.id], now)
                done += 1
            except Exception as error:                 # keep going for everyone else
                failed += 1
                log.warning("planner hand-back: account %s failed: %s", user.id, error)
        if not failed:
            self.plans.set_state(HANDED_BACK, "done")
        return done


def planner_loop(planner: RecordingPlanner, every_s: int, done: threading.Event) -> None:
    while not done.is_set():
        heartbeat.beat("recording planner", every_s)
        try:
            planner.run_once()
        except Exception as error:      # the loop must survive a stack restart
            log.warning("recording planner pass failed: %s", error, exc_info=True)
        planner.wait_for_work(every_s, done)
