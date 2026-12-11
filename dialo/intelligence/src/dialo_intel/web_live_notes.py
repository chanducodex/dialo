"""Live notes on the meeting page: turn them on while a meeting is live; they update about every 90 s.

Anyone who may read the meeting can turn them on or off. The notes are stored, so the last version stays
on the meeting page after the call. Beside "Still to cover", the call's agenda (from the invite, else the reader's
prep brief) ticks off the same way, with time left until the scheduled end.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone

from fastapi import APIRouter, Form, Request
from fastapi.responses import PlainTextResponse

from dialo_intel.account_prep import Prep, prep_brief
from dialo_intel.accounts import Accounts
from dialo_intel.accounts_view import own_domains
from dialo_intel.agenda import invite_agenda
from dialo_intel.config import Settings
from dialo_intel.engine_client import EngineError
from dialo_intel.live_checklist import (ACTIONS, AGENDA_PREFIX, AgendaList, Checklist, build_agenda, build_checklist,
                                        call_plan)
from dialo_intel.live_notes import EVERY_S, LIVE_STATES, TOPICS, LiveNotesRunner, LiveNotesStore
from dialo_intel.service import DialoService
from dialo_intel.web_accounts import accounts_from
from dialo_intel.web_common import Pages, current_user, go
from dialo_intel.web_meeting_tools import visible_analyses
from dialo_intel.web_meetings import NOT_FOUND, MeetingAccess

log = logging.getLogger("dialo.live_notes")
GAPS_TTL_S = 60                  # the open topics change when a meeting is analysed, not every 10 s of a live page
MAX_KEPT = 200
NOT_A_TOPIC = "That isn't on the list."


class _Briefs:
    """The prep brief behind each person's checklist, kept for a minute: building it reads every meeting report the
    person may see, and a live page asks again every 10 seconds. Kept per person, so nobody gets another's."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._kept: dict[tuple[int, int], tuple[float, Prep]] = {}

    def get(self, key: tuple[int, int]) -> Prep | None:
        with self._lock:
            found = self._kept.get(key)
        return found[1] if found and time.monotonic() - found[0] < GAPS_TTL_S else None

    def put(self, key: tuple[int, int], prep: Prep) -> None:
        with self._lock:
            fresh = {k: v for k, v in self._kept.items() if time.monotonic() - v[0] < GAPS_TTL_S}
            self._kept = {**(fresh if len(fresh) < MAX_KEPT else {}), key: (time.monotonic(), prep)}


def owner_agenda(service: DialoService, accounts: Accounts, settings: Settings):
    """What Claude ticks off in a call: the invite's agenda, else the recording owner's prep-brief topics (from the
    meetings the owner may read: the notes are theirs)."""
    def agenda_for(owner_id: int, row: dict) -> tuple[str, ...]:
        invited = invite_agenda(row)
        owner = accounts.users.by_engine_account(owner_id) if not invited else None
        if invited or owner is None:
            return invited
        from dialo_intel.notify import Brand
        from dialo_intel.prep_emails import PrepEmails
        return tuple(PrepEmails(service, accounts, settings, Brand(settings.public_url)).brief(owner, row).agenda)
    return agenda_for


def build_live_notes_runner(service: DialoService, accounts: Accounts, settings: Settings) -> LiveNotesRunner:
    return LiveNotesRunner(service, accounts, LiveNotesStore(settings.data_dir / "dialo.db"),
                           agenda_for=owner_agenda(service, accounts, settings))


def live_notes_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                      access: MeetingAccess, runner: LiveNotesRunner | None = None) -> APIRouter:
    router = APIRouter()
    runner = runner or build_live_notes_runner(service, accounts, settings)
    page.templates.env.globals["live_notes_for"] = runner.store.state      # the meeting page's panel reads this
    briefs = _Briefs()

    def prep_for(request: Request, meeting_id: int, row: dict | None = None) -> Prep:
        """The brief for this meeting's customer from the reports this person may read, never from this meeting."""
        user = current_user(request)
        kept = briefs.get((user.id, meeting_id))
        if kept is not None:
            return kept
        if row is None:
            _engine, row = access(request, meeting_id)
        earlier = [s for s in visible_analyses(service, access, request) if s.meeting.meeting_id != meeting_id]
        own = own_domains(settings.allowed_email_domains, [u.email for u in accounts.users.all()])
        prep = prep_brief(row, accounts_from(service, accounts, settings, earlier), own)
        briefs.put((user.id, meeting_id), prep)
        return prep

    def checklist_for(request: Request, meeting_id: int, row: dict | None = None) -> Checklist | None:
        state = runner.store.state(meeting_id)
        covered = frozenset(c.topic for c in state.notes.covered) if state and state.notes else frozenset()
        marks = runner.store.marks(meeting_id, current_user(request).id)
        return build_checklist(prep_for(request, meeting_id, row), covered, marks)

    def still_to_cover(request: Request, meeting_id) -> Checklist | None:
        """The meeting page's checklist; the page itself never fails because of it."""
        try:
            return checklist_for(request, int(meeting_id))
        except Exception as error:                 # noqa: BLE001  an unreadable meeting shows the page's own error
            log.warning("still to cover for %s unavailable: %s", meeting_id, error.__class__.__name__)
            return None

    page.templates.env.globals["still_to_cover"] = still_to_cover
    plans = _Briefs()                     # each person's plan for the call, kept like their brief

    def plan_for(request: Request, meeting_id: int, row: dict | None = None):
        key = (current_user(request).id, meeting_id)
        kept = plans.get(key)
        if kept is not None:
            return kept
        if row is None:
            _engine, row = access(request, meeting_id)
        plan = call_plan(row, prep_for(request, meeting_id, row))
        plans.put(key, plan)
        return plan

    def agenda_for(request: Request, meeting_id: int, row: dict | None = None) -> AgendaList:
        state = runner.store.state(meeting_id)
        covered = (frozenset(AGENDA_PREFIX + h.key for h in state.notes.agenda_covered) if state and state.notes
                   else frozenset())
        marks = runner.store.marks(meeting_id, current_user(request).id)
        return build_agenda(plan_for(request, meeting_id, row), covered, marks, datetime.now(timezone.utc))

    def live_agenda(request: Request, meeting_id) -> AgendaList | None:
        """The meeting page's agenda and time left; the page itself never fails because of it."""
        try:
            return agenda_for(request, int(meeting_id))
        except Exception as error:                 # noqa: BLE001  an unreadable meeting shows the page's own error
            log.warning("agenda for %s unavailable: %s", meeting_id, error.__class__.__name__)
            return None

    page.templates.env.globals["live_agenda"] = live_agenda

    @router.post("/meetings/{meeting_id}/live-notes")
    def toggle(request: Request, meeting_id: int, action: str = Form("on")):
        here = f"/meetings/{meeting_id}"
        try:
            _engine, row = access(request, meeting_id)
        except EngineError as error:
            return go(here, error=NOT_FOUND if error.refused else str(error))
        if action == "off":
            runner.store.set_status(meeting_id, "off")
            return go(here, message="Live notes are off. The notes so far are kept.", anchor="#live-notes")
        if (row.get("status") or "").lower() not in LIVE_STATES or row.get("user_id") is None:
            return go(here, error="Live notes work while the meeting is going on.")
        runner.store.turn_on(meeting_id, current_user(request).id, int(row["user_id"]))
        runner.start(meeting_id, int(row["user_id"]))
        return go(here, message=f"Live notes are on: Dialo updates them about every {EVERY_S} seconds.",
                  anchor="#live-notes")

    @router.post("/meetings/{meeting_id}/live-notes/checklist")
    def checklist(request: Request, meeting_id: int, topic: str = Form(""), action: str = Form("")):
        """Tick, untick, hide or show one topic for this person in this meeting. The page's script asks for the
        refreshed list to put in place; without script the page reloads at the notes."""
        here = f"/meetings/{meeting_id}"
        in_place = request.headers.get("x-requested-with") == "fetch"
        try:
            _engine, row = access(request, meeting_id)
        except EngineError as error:
            problem = NOT_FOUND if error.refused else str(error)
            return (PlainTextResponse(problem, status_code=404 if error.refused else 502) if in_place
                    else go(here, error=problem))
        on_agenda = topic.startswith(AGENDA_PREFIX)
        known = topic in plan_for(request, meeting_id, row).keys if on_agenda else topic in TOPICS
        if not known or action not in ACTIONS:
            return PlainTextResponse(NOT_A_TOPIC, status_code=400) if in_place else go(here, error=NOT_A_TOPIC,
                                                                                      anchor="#live-notes")
        runner.store.set_mark(meeting_id, current_user(request).id, topic, ACTIONS[action])
        if not in_place:
            return go(here, anchor="#live-notes")
        live = (row.get("status") or "").lower() in LIVE_STATES
        if on_agenda:
            return page.templates.TemplateResponse(request, "_agenda.html", {
                "plan": agenda_for(request, meeting_id, row), "meeting_id": meeting_id, "live": live})
        return page.templates.TemplateResponse(request, "_still_to_cover.html", {
            "todo": checklist_for(request, meeting_id, row), "meeting_id": meeting_id, "live": live})

    return router
