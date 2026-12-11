"""Analytics: the leadership dashboard (rep leaderboard, skills heat map, risks), each rep's own view,
and the meetings behind every number.

Whoever `sees_team` sees the whole team (minus other people's private meetings). Everyone else is sent
to their own rep view. The CEO numbers (calls, hours, follow-ups, prospect sentiment) live in `ceo_view`.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from dialo_intel import analytics_view as av
from dialo_intel import ceo_view as cv
from dialo_intel.accounts_view import MeetingFact, build_accounts, own_domains
from dialo_intel.accounts import Accounts, PermissionDenied
from dialo_intel.call_stats import clock
from dialo_intel.config import Settings
from dialo_intel.followup_store import FollowUpStore
from dialo_intel.models import ActionItem, StoredAnalysis
from dialo_intel.notes_overlay import edited_all, item_key
from dialo_intel.service import DialoService
from dialo_intel.stats_store import StatsStore, week_of
from dialo_intel.speakers_store import SpeakersStore
from dialo_intel.web_common import Pages, current_user
from dialo_intel.web_meetings import MeetingAccess

CHART_W, CHART_H = 640, 170
BARS_W, BARS_H = 380, 200                  # the weekly chart sits in a third-width card
MAX_LISTED = 200
CEO_METRICS = ("customer", "follow_up")    # click-throughs that need the CEO's view of a call


def _link(path: str, filters: av.Filters, **changes) -> str:
    params = {"days": filters.days, "rep": filters.rep or "", "product": filters.product,
              "meeting_type": filters.meeting_type, **changes}
    return f"{path}?{urlencode({k: v for k, v in params.items() if v not in ('', None)})}"


def _snapshot(cache: StatsStore, analyses: list[StoredAnalysis], reps: list[av.Rep], now: datetime) -> None:
    """This ISO week's team numbers so far, kept so later weeks can be compared with it (S4-9)."""
    monday = datetime.fromisoformat(week_of(now.date())).replace(tzinfo=timezone.utc)
    week = [s for s in analyses if monday <= av.when(s) <= now]
    rows = av.leaderboard(week, [], reps, {}, "score")
    cache.snapshot(now.date(), "team", {
        "meetings": len(week), "avg_score": av.average(s.analysis.lead_score.score for s in week),
        "positive_pct": av.percent(sum(1 for s in week if s.analysis.sentiment.overall.lower() == "positive"), len(week)),
        "reps": [{"name": r.name, "meetings": r.meetings, "avg_score": r.avg_score} for r in rows]})


def team_without_private(service: DialoService, access: MeetingAccess) -> list[StoredAnalysis]:
    """Every report minus every private meeting: what the weekly history all leaders share may hold, whoever
    happens to be looking (a leader who was part of a private meeting must not write it into everyone's history)."""
    hidden = access.privacy.private.private_ids()
    return [s for s in service.store.all() if s.meeting.meeting_id not in hidden]


def sees_team(user) -> bool:
    """May this person see the whole team's analytics? The one place that rule lives."""
    return user.can("team.read")


def readable(service: DialoService, access: MeetingAccess, user) -> list[StoredAnalysis]:
    """The meeting reports this person's analytics may count: the one place the team rule lives.
    Leaders get the team's minus other people's private meetings; everyone else their own,
    private ones included. Each with people's edits to its notes (notes_overlay)."""
    if sees_team(user):
        return edited_all(service, access.privacy.analyses(user, service.store.all()))
    return edited_all(service, service.store.all(owner_id=user.engine_user_id))


def open_actions(followups: FollowUpStore, analyses: list[StoredAnalysis]) -> list[tuple[StoredAnalysis, ActionItem]]:
    """The action items in these reports that nobody has ticked off."""
    items = [(s, i) for s in analyses for i in s.analysis.action_items]
    done = followups.done_keys(item_key(s, i) for s, i in items)
    return [(s, i) for s, i in items if item_key(s, i) not in done]


def _facts(service: DialoService, analyses: list[StoredAnalysis]) -> list[MeetingFact]:
    """Each report with its invite (for the customer company)."""
    rows = service.store.meeting_rows(s.meeting.meeting_id for s in analyses)
    return [MeetingFact(stored=s, row=rows.get(s.meeting.meeting_id)) for s in analyses]


def ceo_numbers(service: DialoService, accounts: Accounts, settings: Settings, cache: StatsStore,
                analyses: list[StoredAnalysis], filters: av.Filters, people: list[av.Rep], now: datetime,
                csort: str = "calls") -> dict:
    """Calls, hours, follow-ups and prospect sentiment for the chosen period, against the one before."""
    users = accounts.users.all()
    own = own_domains(settings.allowed_email_domains, [u.email for u in users])
    names = {u.engine_user_id: u.display_name for u in users}
    colleagues = tuple(u.display_name for u in users)           # their voices aren't the prospect's
    facts = [f for f in _facts(service, analyses) if f.when <= now]
    found = build_accounts(facts, own, names, colleagues, now=now)
    calls = cv.calls_by_meeting(facts, found, colleagues, cache.get_many(f.meeting_id for f in facts))
    current, previous = av.select(analyses, filters, people, now)
    now_calls = [calls[s.meeting.meeting_id] for s in current if s.meeting.meeting_id in calls]
    before_calls = [calls[s.meeting.meeting_id] for s in previous if s.meeting.meeting_id in calls]
    before_end = now - timedelta(days=filters.days)
    earlier = build_accounts([f for f in facts if f.when <= before_end], own, names, colleagues, now=before_end)
    now_ids, before_ids = {c.fact.meeting_id for c in now_calls}, {c.fact.meeting_id for c in before_calls}
    rep = next((p for p in people if p.user_id == filters.rep), None)
    mine = (lambda owner: owner == rep.engine_user_id) if rep else (lambda owner: True)
    waiting = [w for w in cv.waiting_accounts(found, names, now) if mine(w.owner_id)]
    drops = [d for d in cv.dropped_accounts(found, names) if d.meeting_id in now_ids]
    risky = sum(1 for a in found if a.health.label == "At risk" and a.latest.meeting_id in now_ids)
    risky_before = sum(1 for a in earlier if a.health.label == "At risk" and a.latest.meeting_id in before_ids)
    return {"tiles": cv.ceo_tiles(now_calls, before_calls, risky, risky_before, now, before_end),
            "calls": cv.rep_calls(now_calls, people, csort), "follow_ups": cv.rep_follow_ups(now_calls, people, waiting, now),
            "prospects": cv.rep_prospects(now_calls, people, drops), "waiting": waiting, "drops": drops,
            "by_meeting": calls}


def analytics_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                     access: MeetingAccess) -> APIRouter:
    router = APIRouter(prefix="/analytics")
    cache = StatsStore(settings.data_dir / "dialo.db")
    followups = FollowUpStore(settings.data_dir / "dialo.db")    # action items people ticked off
    speakers = SpeakersStore(settings.data_dir / "dialo.db",       # which speaker is which rep, by Dialo user id
                             private_ids=access.private.private_ids)
    # talk numbers are kept as each analysis finishes, so dashboards never fetch transcripts
    service.analysis_listeners = (*getattr(service, "analysis_listeners", ()), cache.remember)

    def reps() -> list[av.Rep]:
        return [av.Rep(u.id, u.engine_user_id, u.display_name, av.rep_tokens(u.name, u.email))
                for u in accounts.users.all()]

    def choices(analyses: list[StoredAnalysis]) -> dict:
        return {"products": sorted({p for s in analyses for p in s.analysis.products_discussed}),
                "types": sorted({s.analysis.meeting_type for s in analyses if s.analysis.meeting_type})}

    @router.get("", response_class=HTMLResponse)
    def leadership(request: Request, days: str = "", rep: str = "", product: str = "", meeting_type: str = "",
                   sort: str = "score", csort: str = "calls"):
        user = current_user(request)
        if not sees_team(user):
            return RedirectResponse(f"/analytics/rep/{user.id}", status_code=303)
        filters, people, now = av.parse_filters(days, rep, product, meeting_type), reps(), datetime.now(timezone.utc)
        analyses = readable(service, access, user)
        current, previous = av.select(analyses, filters, people, now)
        stats = cache.get_many(s.meeting.meeting_id for s in current + previous)
        everything, _ = av.select(analyses, av.Filters(90, filters.rep, filters.product, filters.meeting_type), people, now)
        weeks = av.weekly_series(everything, now)
        _snapshot(cache, team_without_private(service, access), people, now)
        csort = csort if csort in cv.CALL_SORTS else "calls"
        ceo = ceo_numbers(service, accounts, settings, cache, analyses, filters, people, now, csort)
        return page(request, "analytics.html", filters=filters, link=_link, clock=clock, sorts=av.SORTS,
                    ceo=ceo, csort=csort, reports=analyses,      # the Dashboard's tiles reuse what was read here
                    sort=sort if sort in av.SORTS else "score", windows=av.WINDOWS, people=people,
                    tiles=av.kpis(current, previous, stats),
                    rows=av.leaderboard(current, previous, people, stats, sort if sort in av.SORTS else "score",
                                        linked=speakers.linked_users(s.meeting for s in current)),
                    heat=av.heatmap(current, people), dimensions=av.DIMENSIONS, dim_labels=dict(av.DIMENSIONS),
                    risks=av.top_risks(current), rivals=av.competitors(current), weeks=weeks,
                    bars=av.bar_chart([(w.start.strftime("%d %b"), w.meetings) for w in weeks], BARS_W, BARS_H, top_pad=16),
                    bars_w=BARS_W, bars_h=BARS_H,
                    chart_w=CHART_W, chart_h=CHART_H, history=cache.snapshots("team", limit=8), **choices(analyses))

    @router.get("/rep/{user_id}", response_class=HTMLResponse)
    def rep_view(request: Request, user_id: int, days: str = ""):
        user = current_user(request)
        if user.id != user_id and not sees_team(user):
            raise PermissionDenied("You can see your own numbers. Managers see the whole team.")
        target = accounts.users.by_id(user_id)
        if target is None:
            return page(request, "error.html", status_code=404, problem="There is no such person in Dialo.")
        filters, people, now = av.parse_filters(days, str(user_id), "", ""), reps(), datetime.now(timezone.utc)
        analyses = readable(service, access, user)
        current, previous = av.select(analyses, filters, people, now)
        team, _ = av.select(analyses, av.Filters(filters.days), people, now)
        stats = cache.get_many(s.meeting.meeting_id for s in current + previous)
        me = next((p for p in people if p.user_id == user_id), None)
        row = next(iter(av.leaderboard(current, previous, [me] if me else [], stats,
                                       linked=speakers.linked_users(s.meeting for s in current))), None)
        team_skills = _team_skills(team)
        mine = dict(next((cells for rep, cells in av.heatmap(current, people) if rep == me), []))
        ranked = sorted(current, key=lambda s: s.analysis.lead_score.score, reverse=True)
        team_avg = av.average(s.analysis.lead_score.score for s in team)
        return page(request, "analytics_rep.html", target=target, filters=filters, link=_link, clock=clock,
                    windows=av.WINDOWS, row=row, tiles=av.kpis(current, previous, stats), team_avg=team_avg,
                    chart=av.line_chart([(av.when(s), s.analysis.lead_score.score) for s in current], CHART_W, CHART_H),
                    team_y=None if team_avg is None else 8 + (1 - team_avg / 100) * (CHART_H - 16),
                    chart_w=CHART_W, chart_h=CHART_H, dimensions=av.DIMENSIONS, mine=mine, team_skills=team_skills,
                    best=ranked[:3], worst=list(reversed(ranked[3:]))[:3] if len(ranked) > 3 else [],
                    actions=open_actions(followups, current)[:15],
                    ceo=ceo_numbers(service, accounts, settings, cache, analyses, filters, people, now),
                    can_team=sees_team(user))

    @router.get("/meetings", response_class=HTMLResponse)
    def behind_the_numbers(request: Request, days: str = "", rep: str = "", product: str = "",
                           meeting_type: str = "", metric: str = "all", risk: str = "", competitor: str = ""):
        user = current_user(request)
        filters = av.parse_filters(days, rep if sees_team(user) else str(user.id), product, meeting_type)
        people, now = reps(), datetime.now(timezone.utc)
        analyses = readable(service, access, user)
        current, _ = av.select(analyses, filters, people, now)
        metric = metric if metric in av.METRICS + CEO_METRICS else "all"
        if metric in CEO_METRICS:
            calls = ceo_numbers(service, accounts, settings, cache, analyses, filters, people, now)["by_meeting"]
            wanted = (lambda c: c.customer) if metric == "customer" else (lambda c: c.follow_up)
            shown = [s for s in current if s.meeting.meeting_id in calls and wanted(calls[s.meeting.meeting_id])]
        else:
            shown = [s for s in current if av.matches_metric(s, metric)]
        risk, competitor = " ".join(risk.split())[:200], " ".join(competitor.split())[:200]   # the Dashboard's pills
        shown = [s for s in shown if av.matches_label(s, risk, competitor)][:MAX_LISTED]
        owners = {s.meeting.meeting_id: getattr(av.owner_rep(s, people), "name", "—") for s in shown}
        return page(request, "analytics_meetings.html", filters=filters, metric=metric, meetings=shown,
                    owners=owners, link=_link, can_team=sees_team(user), at_risk=av.at_risk, when=av.when,
                    risk=risk, competitor=competitor)

    return router


def _team_skills(team: list[StoredAnalysis]) -> dict[str, int]:
    """The whole team's share of calls covering each qualification dimension."""
    found = [av.dimensions(s.analysis) for s in team]
    return {key: av.percent(sum(1 for d in found if d[key]), len(found)) for key, _ in av.DIMENSIONS}
