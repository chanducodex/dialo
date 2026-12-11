"""Home, "your day": a greeting, Ask Dialo, next best actions, today's calls with the notetaker's plan, my open
promises, what needs attention, and the week so far. Where people land after signing in."""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from dialo_intel import home_view as view
from dialo_intel.accounts import Accounts
from dialo_intel.accounts_view import MeetingFact, action_key, outside_domains, own_domains
from dialo_intel.config import Settings
from dialo_intel.followup_store import FollowUpStore
from dialo_intel.engine_client import EngineError
from dialo_intel.live_now import live_now
from dialo_intel.recording_plan import DEFAULT_RULE
from dialo_intel.scheduler import RecordingPlanner
from dialo_intel.service import DialoService
from dialo_intel.web_accounts import accounts_from
from dialo_intel.web_calendar import upcoming, with_plans
from dialo_intel.web_common import Pages, current_user
from dialo_intel.web_meeting_tools import visible_analyses
from dialo_intel.web_meetings import MeetingAccess
from dialo_intel.user_tz import request_zone

ENGINE_ROWS = 50


def home_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                access: MeetingAccess, planner: RecordingPlanner) -> APIRouter:
    router = APIRouter()
    followups = FollowUpStore(settings.data_dir / "dialo.db")     # ticked-off items and follow-ups marked sent

    @router.get("/home", response_class=HTMLResponse)
    def home(request: Request):
        user, now = current_user(request), datetime.now(timezone.utc)
        local_now = now.astimezone(request_zone(request))
        planned, rows, calendar_set, auto_join, problem = [], [], False, True, ""
        try:
            engine = access.own(request)
            planned = engine.planned_meetings()
            rows = engine.meetings(limit=ENGINE_ROWS)
            if user.can("calendar.own"):
                config = engine.calendar()
                calendar_set = bool(config.get("ics_url_set"))
                # Dialo's planner decides what joins, by the person's rule; with it off the engine's switch does
                auto_join = ((planner.plans.rule(user.id) or DEFAULT_RULE) != "manual" if planner.enabled
                             else bool(config.get("auto_join", True)))
        except EngineError as error:
            problem = str(error)
        today, later = view.split_today(with_plans(upcoming(planned, now), planner, accounts), local_now)
        seen = visible_analyses(service, access, request)
        team = user.can("team.read")              # managers and admins see the team's week, everyone else their own
        mine = seen if team else [s for s in seen if s.meeting.owner_id == user.engine_user_id]
        left = [i for i in today if i["at"] >= now]
        # Promises and next actions are about the person's own work only, even for a manager who sees the team's
        own_reports = [s for s in seen if s.meeting.owner_id == user.engine_user_id]
        done = followups.done_keys(action_key(MeetingFact(stored=s, row=None), i)
                                   for s in view.recent_reports(own_reports, now, view.PROMISE_DAYS + 1)
                                   for i in s.analysis.action_items)
        promises = view.promises(own_reports, user.engine_user_id, user.display_name, local_now.date(),
                                 tz=local_now.tzinfo, done=done)
        actions = view.next_actions(
            overdue=view.overdue_actions(promises),
            follow_ups=view.follow_up_actions(own_reports, _sent_follow_ups(own_reports, now), now),
            quiet=view.quiet_account_actions(accounts_from(service, accounts, settings, own_reports), now,
                                             _booked(planned, settings, accounts)),
            stuck=view.stuck_actions(view.stuck_meetings(
                rows, {s.meeting.meeting_id for s in own_reports},
                {r.get("id") for r in rows if service.is_busy(int(r["id"]))}, service.last_error, now)))
        status = view.calendar_status(calendar_set, auto_join, user.can("calendar.own"), settings.bot_name)
        return page(request, "home.html", greeting=view.greeting(local_now), first_name=view.first_name(user.display_name),
                    local_now=local_now, gmt=view.gmt_label(local_now), today=today, later=later, left=len(left),
                    calendar_set=calendar_set, calendar=status, actions=actions, promises=promises,
                    attention=view.attention(seen, now), recent=view.latest(seen), week=view.week(mine, now), team=team,
                    bot_name=settings.bot_name, problem=problem,
                    live_now=live_now(rows, settings.bot_name, request_zone(request)))     # the person's live calls

    def _sent_follow_ups(reports: list, now: datetime) -> frozenset[int]:
        """Recent follow-ups the rep marked as sent (from their own mail app) or dismissed."""
        recent = view.recent_reports(reports, now, view.FOLLOW_UP_DAYS)
        return followups.settled_follow_ups(s.meeting.meeting_id for s in recent)

    def _booked(planned: list[dict], settings: Settings, accounts: Accounts) -> frozenset[str]:
        """Customer companies with a meeting already in the calendar: no point nudging about them."""
        own = own_domains(settings.allowed_email_domains, [u.email for u in accounts.users.all()])
        return frozenset(d for row in planned for d in outside_domains(row, own))

    return router
