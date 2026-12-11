"""Trackers: the admin page (Settings, Admin), the calls behind a tracker on the Dashboard, and the hooks that put
trackers to work.

Admins define trackers, add the starters, choose who is alerted and write cue cards, and can scan past calls. After
each analysis the scanner (tracker_scan.TrackerScanner) records each meeting's hits and sends alerts; the meeting page
and the Dashboard read them through template globals. Everything people see goes through the usual rules: the meeting
page is only rendered for people who may open the meeting, and the Dashboard counts only the reports the person's
analytics may count (web_analytics.readable), so other people's private meetings never add to a number.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import replace
from datetime import datetime, timezone
from typing import Callable

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse

from dialo_intel import analytics_view as av
from dialo_intel import audit_log
from dialo_intel import tracker_views as tv
from dialo_intel.accounts import Accounts
from dialo_intel.config import Settings
from dialo_intel.cue_cards import CueCards
from dialo_intel.notifications_store import NotificationStore
from dialo_intel.service import DialoService
from dialo_intel.tracker_alerts import TrackerAlerts, TrackerMailer
from dialo_intel.tracker_defs import CATEGORIES, Tracker, TrackerError, clean_tracker
from dialo_intel.tracker_scan import BackfillCounts, TrackerScanner, backfill
from dialo_intel.trackers_store import TrackerStore
from dialo_intel.web_analytics import _link, readable, sees_team
from dialo_intel.web_common import Pages, current_user, go, require
from dialo_intel.web_meetings import MeetingAccess

log = logging.getLogger("dialo.trackers")
HERE = "/settings/trackers"
ADMIN = "users.manage"


def _in_background(job: Callable[[], None]) -> None:
    threading.Thread(target=job, daemon=True, name="dialo-tracker-backfill").start()


class BackfillJob:
    """One scan of past calls at a time, started from the admin page; the page shows how the last one went."""

    def __init__(self, run_later: Callable[[Callable[[], None]], None]) -> None:
        self.run_later, self.running, self.last = run_later, False, None
        self._lock = threading.Lock()

    def start(self, run: Callable[[], BackfillCounts]) -> bool:
        with self._lock:
            if self.running:
                return False
            self.running = True

        def job() -> None:
            try:
                self.last = run()
            except Exception as error:
                log.warning("scanning past calls for trackers failed: %s", error.__class__.__name__)
            finally:
                with self._lock:
                    self.running = False

        self.run_later(job)
        return True


def tracker_form(name: str = Form(""), category: str = Form("other"), phrases: str = Form(""),
                 concept: str = Form(""), points: str = Form(""), proof: str = Form(""), links: str = Form(""),
                 alert_to: list[str] = Form([])) -> dict:
    """The admin's tracker form, bounded before it is cleaned."""
    return {"name": name[:200], "category": category[:40], "phrases": phrases[:8000], "concept": concept[:1000],
            "points": points[:4000], "proof": proof[:4000], "links": links[:4000], "alert_to": alert_to[:100]}


def _reps(accounts: Accounts) -> list[av.Rep]:
    return [av.Rep(u.id, u.engine_user_id, u.display_name, av.rep_tokens(u.name, u.email)) for u in accounts.users.all()]


def trackers_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                    access: MeetingAccess, *, mailer=None,
                    run_later: Callable[[Callable[[], None]], None] | None = None) -> APIRouter:
    store = TrackerStore(settings.data_dir / "dialo.db")
    alerts = TrackerAlerts(service, accounts, access, NotificationStore(settings.data_dir / "dialo.db"),
                           mailer if mailer is not None else TrackerMailer(service, accounts, settings))
    scanner = TrackerScanner(store, service, alerts=alerts)
    service.analysis_listeners = (*getattr(service, "analysis_listeners", ()), scanner.after_analysis)
    service.forget_listeners = (*getattr(service, "forget_listeners", ()), store.forget_meeting)
    job = BackfillJob(run_later or _in_background)
    _install_globals(service, accounts, page, access, store)
    router = APIRouter()
    _admin_routes(router, service, accounts, page, store, job)
    _dashboard_routes(router, service, accounts, page, access, store)
    return router


def _install_globals(service: DialoService, accounts: Accounts, page: Pages, access: MeetingAccess,
                     store: TrackerStore) -> None:
    """For the meeting page (rendered only for people who may open the meeting) and the Dashboard."""
    cues = CueCards(store)

    def tracker_hits_for(meeting_id: int) -> list[tv.MeetingTracker]:
        return tv.meeting_trackers(store.enabled(), store.hits_for(meeting_id))

    def cue_log_for(meeting_id: int, user=None) -> list[dict]:
        return tv.cue_lines(store.cues_for(meeting_id, user.id if user is not None else None))

    def tracker_board(request: Request, filters: av.Filters, reports: list | None = None) -> tv.Board | None:
        """The Dashboard's Trackers tile, over the `reports` the page already read for this person (`readable`
        when it gives none); a page never fails because of it."""
        try:
            trackers, user = store.enabled(), current_user(request)
            analyses = reports if reports is not None else readable(service, access, user)
            counts = store.counts(s.meeting.meeting_id for s in analyses)
            return tv.board(trackers, counts, analyses, filters, _reps(accounts), datetime.now(timezone.utc), _link)
        except Exception as error:
            log.warning("the Trackers tile is unavailable: %s", error.__class__.__name__)
            return None

    page.templates.env.globals.update(tracker_hits_for=tracker_hits_for, cue_log_for=cue_log_for,
                                      cue_cards_on=cues.any_cards, tracker_board=tracker_board)


def _people(accounts: Accounts) -> list:
    return sorted((u for u in accounts.users.all() if u.active), key=lambda u: u.display_name.lower())


def _checked(accounts: Accounts, tracker: Tracker) -> Tracker:
    """Alerts go only to people with an active Dialo account."""
    active = {u.id for u in _people(accounts)}
    return replace(tracker, alert_to=tuple(u for u in tracker.alert_to if u in active))


def _admin_routes(router: APIRouter, service: DialoService, accounts: Accounts, page: Pages, store: TrackerStore,
                  job: BackfillJob) -> None:
    def audit(request: Request, action: str, tracker: Tracker | None) -> None:
        target = f"tracker {tracker.id}" if tracker is not None else "trackers"
        audit_log.record(accounts.users, current_user(request), action, target=target,
                         detail=tracker.name if tracker is not None else "")

    @router.get(HERE, response_class=HTMLResponse)
    def trackers_page(request: Request):
        require(request, ADMIN)
        return page(request, "trackers.html", trackers=store.all(), starters=store.starters_left(),
                    categories=CATEGORIES, people=_people(accounts), scan=tv.scan_note(job.last, job.running))

    @router.post(HERE)
    def add_tracker(request: Request, form: dict = Depends(tracker_form)):
        actor = require(request, ADMIN)
        try:
            saved = store.save(_checked(accounts, replace(clean_tracker(form), enabled=True)), actor.email)
        except TrackerError as error:
            return go(HERE, error=str(error))
        audit(request, "saved a tracker", saved)
        return go(HERE, message=f"Saved {saved.name}. Calls analysed from now on are checked for it.")

    @router.post(HERE + "/{tracker_id:int}")
    def edit_tracker(request: Request, tracker_id: int, form: dict = Depends(tracker_form)):
        actor = require(request, ADMIN)
        found = store.get(tracker_id)
        if found is None:
            return go(HERE, error="That tracker doesn't exist any more.")
        try:
            draft = replace(clean_tracker(form), id=found.id, enabled=found.enabled)
            saved = store.save(_checked(accounts, draft), actor.email)
        except TrackerError as error:
            return go(HERE, error=str(error), anchor=f"#tracker-{tracker_id}")
        audit(request, "saved a tracker", saved)
        return go(HERE, message=f"Saved {saved.name}.", anchor=f"#tracker-{tracker_id}")

    @router.post(HERE + "/{tracker_id:int}/enabled")
    def switch_tracker(request: Request, tracker_id: int, enabled: str = Form("")):
        require(request, ADMIN)
        found = store.get(tracker_id)
        if found is None or not store.set_enabled(tracker_id, enabled == "on"):
            return go(HERE, error="That tracker doesn't exist any more.")
        audit(request, "switched a tracker on" if enabled == "on" else "switched a tracker off", found)
        return go(HERE, message=f"{found.name} is {'on' if enabled == 'on' else 'off'}.")

    @router.post(HERE + "/{tracker_id:int}/delete")
    def delete_tracker(request: Request, tracker_id: int):
        require(request, ADMIN)
        found = store.get(tracker_id)
        if found is None or not store.delete(tracker_id):
            return go(HERE, error="That tracker doesn't exist any more.")
        audit(request, "deleted a tracker", found)
        return go(HERE, message=f"Deleted {found.name} and everything it found.")

    @router.post(HERE + "/starters/{key}")
    def add_starter(request: Request, key: str):
        actor = require(request, ADMIN)
        added = store.add_starter(key[:40], actor.email)
        if added is None:
            return go(HERE, error="That starter is already added, or another tracker has the same name.")
        audit(request, "saved a tracker", added)
        return go(HERE, message=f"Added {added.name}. Change its phrases to fit your calls.",
                  anchor=f"#tracker-{added.id}")

    @router.post(HERE + "/backfill")
    def scan_past_calls(request: Request):
        require(request, ADMIN)
        if not store.enabled():                      # nothing to look for: don't read every transcript
            return go(HERE, error="Switch on a tracker first, then scan past calls for it.")
        if not job.start(lambda: backfill(service, accounts, store)):
            return go(HERE, message="Already scanning past calls.")
        audit(request, "scanned past calls for trackers", None)
        return go(HERE, message="Scanning past calls. Their tracker hits appear as each one is read.")


def _dashboard_routes(router: APIRouter, service: DialoService, accounts: Accounts, page: Pages,
                      access: MeetingAccess, store: TrackerStore) -> None:
    @router.get("/analytics/trackers/{tracker_id:int}", response_class=HTMLResponse)
    def tracker_calls(request: Request, tracker_id: int, days: str = "", rep: str = "", product: str = "",
                      meeting_type: str = ""):
        user = current_user(request)
        tracker = store.get(tracker_id)
        if tracker is None:
            return page(request, "error.html", status_code=404, problem="There is no such tracker.")
        filters = av.parse_filters(days, rep if sees_team(user) else str(user.id), product, meeting_type)
        people, now = _reps(accounts), datetime.now(timezone.utc)
        current, _ = av.select(readable(service, access, user), filters, people, now)
        hits = store.hits_in(tracker_id, (s.meeting.meeting_id for s in current))
        return page(request, "tracker_meetings.html", tracker=tracker, filters=filters, link=_link,
                    calls=tv.tracked_calls(current, hits, people), can_team=sees_team(user), when=av.when)
