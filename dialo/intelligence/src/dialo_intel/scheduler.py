"""The recording planner: every minute, decide which notetaker joins each upcoming calendar meeting.

The engine reads each person's calendar into planned meetings, and sends a notetaker to every planned
meeting that is "armed" when it starts. Dialo takes that choice over: it turns the engine's own
per-calendar auto-join off, and arms exactly one row per meeting with a per-meeting switch, which the
engine's calendar sync then leaves alone.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable

from dialo_intel.accounts import Accounts
from dialo_intel.config import Settings
from dialo_intel.engine_client import EngineError
from dialo_intel.plan_store import PlanStore
from dialo_intel.recording_plan import Planned, company_domains, plan, planned_from_row
from dialo_intel.users import User

log = logging.getLogger("dialo.planner")
GRACE = timedelta(minutes=15)          # the engine still sends a notetaker up to 10 min after the start


@dataclass(frozen=True)
class PlanRun:
    armed: int = 0
    disarmed: int = 0
    failed: int = 0                    # accounts whose meetings couldn't be read


class RecordingPlanner:
    def __init__(self, accounts: Accounts, plans: PlanStore, settings: Settings,
                 clock: Callable[[], datetime] | None = None) -> None:
        self.accounts, self.plans, self.settings = accounts, plans, settings
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()

    def _rule(self, user: User, engine) -> None:
        """First pass for a person: carry their old auto-join choice over and turn the engine's own off."""
        if self.plans.rule(user.id) is not None:
            return
        config = engine.calendar()
        self.plans.set_rule(user.id, "all" if config.get("auto_join", True) else "manual")
        if config.get("ics_url_set") and config.get("auto_join"):
            engine.set_calendar(auto_join=False)

    def _read(self, users: list[User], now: datetime):
        items: dict[int, Planned] = {}
        live: set[tuple[str, str]] = set()
        failed: set[int] = set()
        for user in users:
            try:
                engine = self.accounts.engine_for(user)
                self._rule(user, engine)
                rows = engine.planned_meetings()
                bots = engine.running_bots()
            except EngineError as error:
                log.warning("planner: can't read %s's meetings: %s", user.email, error)
                failed.add(user.id)
                continue
            for row in rows:
                if (row.get("status") or "").lower() != "scheduled" or row.get("id") is None:
                    continue
                item = planned_from_row(row, user.id)
                if item.at is not None and item.at >= now - GRACE:
                    items[item.row_id] = item
            live |= {(str(b.get("platform") or "").lower(), str(b.get("native_meeting_id") or "")) for b in bots}
        return items, live, failed

    def run_once(self) -> PlanRun:
        with self._lock:
            return self._run()

    def _run(self) -> PlanRun:
        now = self._clock()
        everyone = self.accounts.users.all()
        users = [u for u in everyone if u.active and u.engine_key]
        items, live, failed = self._read(users, now)
        decisions = plan(list(items.values()), rules=self.plans.rules(), switches=self.plans.switches(),
                         domains=company_domains(self.settings.allowed_email_domains, [u.email for u in everyone]),
                         live=live, previous=self.plans.previous_recorders(items), unknown_users=frozenset(failed),
                         names={u.id: u.display_name for u in everyone}, now=now)
        by_id = {u.id: u for u in users}
        armed = disarmed = 0
        for decision in decisions:
            item = items[decision.row_id]
            if item.armed == decision.record and item.pinned:
                continue
            try:
                self.accounts.engine_for(by_id[decision.user_id]).set_auto_join(decision.row_id, decision.record)
            except EngineError as error:
                log.warning("planner: can't %s meeting %s: %s", "arm" if decision.record else "disarm",
                            decision.row_id, error)
                continue
            armed, disarmed = (armed + 1, disarmed) if decision.record else (armed, disarmed + 1)
        self.plans.save(decisions, items)
        return PlanRun(armed, disarmed, len(failed))


def planner_loop(planner: RecordingPlanner, every_s: int, done: threading.Event) -> None:
    while True:
        try:
            planner.run_once()
        except Exception as error:      # the loop must survive a stack restart
            log.warning("recording planner pass failed: %s", error)
        if done.wait(every_s):
            return
