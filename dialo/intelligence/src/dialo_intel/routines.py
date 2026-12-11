"""Routines: a saved question that runs daily or weekly over the meeting reports its owner may see.

The answer comes from Dialo AI's machinery (quotes checked word for word). Each run is stored, and
optionally emailed to the owner (only when Microsoft 365 mail is set up and the owner asked for it).
One Dialo process runs routines at a time: they hold a lease in the database.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import uuid
from datetime import datetime, time, timedelta, timezone, tzinfo

from dialo_intel import heartbeat
from dialo_intel.accounts_view import outside_domains, own_domains
from dialo_intel.ask import ask_across, citation_number
from dialo_intel.engine_client import EngineError
from dialo_intel.log_redact import describe_error
from dialo_intel.notes_overlay import edited_all
from dialo_intel.routines_store import Routine, RoutineStore, Run, Spec
from dialo_intel.user_tz import person_zone, server_zone

log = logging.getLogger("dialo.routines")
SCOPES = {"mine": "My meetings", "team": "The team's meetings", "account": "One account"}
CADENCES = {"daily": "Every day", "weekly": "Every week"}
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
TIME = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")
DOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+")
LEASE = "routines"
LEASE_FOR = timedelta(minutes=5)
TEMPLATES = (
    {"key": "risks", "name": "Weekly deal risk review", "cadence": "weekly", "weekday": 0, "at": "08:30",
     "scope": "mine", "question": "Which of my deals are at risk this week, why, and what should I do about each?"},
    {"key": "competitors", "name": "Competitor mentions this week", "cadence": "weekly", "weekday": 4, "at": "16:00",
     "scope": "team", "question": "Which competitors came up in meetings this week, in which deals, and what was said?"},
    {"key": "followups", "name": "Follow-ups I owe", "cadence": "daily", "weekday": 0, "at": "08:00",
     "scope": "mine", "question": "List every follow-up and action item I owe, by meeting, with the due date."},
)


def clean_spec(name: str, question: str, scope: str, account: str, cadence: str, weekday: str, at: str,
               email: bool, can_team: bool) -> Spec | str:
    """A valid routine, or a message saying what to fix."""
    name, question = " ".join(name.split())[:80], question.strip()[:1000]
    domain, day = account.strip().lower(), weekday.strip()
    problems = [(not name, "Give the routine a name."), (not question, "Write the question it should answer."),
                (scope not in SCOPES, "Pick what it reads."), (scope == "team" and not can_team,
                                                                "Only managers and admins can read the team's meetings."),
                (scope == "account" and not DOMAIN.fullmatch(domain), "Enter the account's domain, like acme.com."),
                (cadence not in CADENCES, "Pick daily or weekly."),
                (not (day.isascii() and day.isdigit() and int(day) < 7), "Pick a weekday."),
                (not TIME.fullmatch(at.strip()), "Pick a time like 09:00.")]
    for bad, message in problems:
        if bad:
            return message
    return Spec(name, question, scope, domain if scope == "account" else "", cadence, int(day), at.strip(), bool(email))


def next_run(spec: Spec, after: datetime, zone: tzinfo | None = None) -> datetime:
    """The first scheduled moment strictly after `after`, at the routine's wall-clock time in `zone` (the owner's;
    the server's when None), as UTC. Each day's time is placed on that day's own offset, so it stays put across
    daylight-saving changes."""
    zone = zone or server_zone()
    hour, minute = (int(part) for part in spec.at.split(":"))
    day = after.astimezone(zone).date()
    for _ in range(9):
        candidate = datetime.combine(day, time(hour, minute), tzinfo=zone).astimezone(timezone.utc)
        on_day = spec.cadence == "daily" or day.weekday() == spec.weekday
        if on_day and candidate > after:
            return candidate
        day += timedelta(days=1)
    raise ValueError("no next run found")


def schedule_text(spec: Spec) -> str:
    return f"Every day at {spec.at}" if spec.cadence == "daily" else f"Every {WEEKDAYS[spec.weekday]} at {spec.at}"


class RoutineRunner:
    """Runs routines: on their schedule from the background loop, or right away from the page."""

    def __init__(self, service, accounts, settings, store: RoutineStore, access, deliver=None) -> None:
        self.service, self.accounts, self.settings, self.store = service, accounts, settings, store
        self.access, self.deliver = access, deliver
        self.holder = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self._running = threading.Lock()

    def material(self, user, spec: Spec) -> list:
        """The meeting reports this routine may read, newest first: the owner's permissions at run time."""
        if spec.scope == "team" and user.can("team.read"):
            return self.access.privacy.analyses(user, self.service.store.all())
        own = self.service.store.all(owner_id=user.engine_user_id)
        try:
            rows = self.access.rows_of(self.accounts.engine_for(user))
        except (EngineError, RuntimeError):
            rows = []
        shared = self.service.store.get_many([r["id"] for r in self.access.shared_with(rows, user)]).values()
        seen = sorted([*own, *shared], key=lambda s: s.analyzed_at, reverse=True)
        if spec.scope != "account":
            return seen
        mine = own_domains(self.settings.allowed_email_domains, [u.email for u in self.accounts.users.all()])
        rows_by_id = self.service.store.meeting_rows([s.meeting.meeting_id for s in seen if s.meeting.meeting_id])
        return [s for s in seen if spec.account in outside_domains(rows_by_id.get(s.meeting.meeting_id), mine)]

    def run(self, routine: Routine) -> Run:
        """Answer the routine's question now and store the result (and email it if asked)."""
        user = self.accounts.users.by_id(routine.user_id)
        with self._running:
            if user is None or not user.active:
                return self.store.record_run(routine.id, False, {}, "The owner's account is turned off.")
            try:
                reports = edited_all(self.service, self.material(user, routine.spec))   # with people's edits
                answer, links = ask_across(self.service.ask_llm, routine.spec.question, reports, link_text=False)
            except (RuntimeError, ValueError) as error:
                log.warning("routine %s failed: %s", routine.id, describe_error(error))
                return self.store.record_run(routine.id, False, {}, "Dialo AI couldn't answer this time.")
            cited = [links.get(citation_number(c.where)) for c in answer.citations]
            run = self.store.record_run(routine.id, True, {**answer.model_dump(), "meeting_ids": cited})
        if routine.spec.email and self.deliver is not None:
            self._email(user, routine, run)
        return run

    def _email(self, user, routine: Routine, run: Run) -> None:
        try:
            if self.deliver(user, routine, run):
                self.store.mark_emailed(run.id)
        except Exception as error:           # a mail problem must never lose the stored result
            log.warning("routine %s email failed: %s", routine.id, error.__class__.__name__)

    def run_due(self, now: datetime | None = None) -> int:
        """Run every routine that is due, if this process holds the lease. Returns how many ran."""
        now = now or datetime.now(timezone.utc)
        if not self.store.lease(LEASE, self.holder, LEASE_FOR, now):
            return 0
        done = 0
        for routine in self.store.due(now):
            zone = person_zone(self.accounts.users.by_id(routine.user_id))
            self.store.scheduled(routine.id, next_run(routine.spec, now, zone).isoformat(), now.isoformat())
            self.run(routine)
            heartbeat.progress("routines")           # a pass of many routines is long, but not stalled
            done += 1
        return done


def routines_loop(runner: RoutineRunner, every_s: int, done: threading.Event) -> None:
    while not done.wait(every_s):
        heartbeat.beat("routines", every_s, stale_after_s=max(3 * every_s, 1800))   # passes wait on Claude
        try:
            runner.run_due()
        except Exception as error:           # the loop must survive anything one pass hits
            log.warning("routines pass failed: %s", error, exc_info=True)
