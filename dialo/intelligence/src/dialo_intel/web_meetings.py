"""Meetings: the list, sending the notetaker, a meeting's report, recording, stop, analysis, HubSpot
and the weekly digest.

Engine calls are made with the signed-in person's own key. A manager may also read, and an admin act
on, a team member's analysed meeting; that fallback is taken only when the engine says the meeting
isn't the person's own (never when the engine is simply down).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse, urlunparse

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, Response, StreamingResponse

from dialo_intel.accounts import Accounts
from dialo_intel.config import Settings
from dialo_intel.digest import build_digest
from dialo_intel.engine_client import EngineClient, EngineError, meeting_ref, parse_time
from dialo_intel.hubspot import valid_deal_id
from dialo_intel import meeting_view as view
from dialo_intel.call_stats import call_stats, clock
from dialo_intel.scheduler import GRACE, RecordingPlanner
from dialo_intel.transcript_export import FORMATS
from dialo_intel.sharing import invited, meeting_key, meeting_time, same_meeting, was_in
from dialo_intel.service import DialoService, is_settled
from dialo_intel.transcript import render_for_prompt
from dialo_intel.web_calendar import UPCOMING_STATES, upcoming, with_plans
from dialo_intel.web_common import Pages, current_user, go, require

ALLOWED_MEETING_HOSTS = ("teams.microsoft.com", "teams.live.com", "teams.cloud.microsoft", "meet.google.com", "zoom.us")
MAX_TRANSCRIPT_LINES_ON_PAGE = 1500
LIVE_STATES = {"requested", "joining", "awaiting_admission", "active", "stopping"}
NOT_FOUND = "That meeting doesn't exist, or it isn't yours."
MISSED_FOR = timedelta(days=14)            # how far back calendar meetings without a recording are listed
COMING_UP = 3
ENGINE_PAGE = 100                          # the most rows the engine returns at once
NOT_SENT = "The notetaker wasn't sent: Dialo or the meeting engine wasn't running"


def clean_meeting_url(url: str) -> str | None:
    """The meeting link rebuilt from its parsed parts, or None unless it is a plain https link to
    Teams, Google Meet or Zoom (no credentials, ports or backslash tricks)."""
    raw = url.strip()
    if not raw or "\\" in raw or any(ch.isspace() for ch in raw):
        return None
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if (parsed.scheme != "https" or "@" in parsed.netloc or parsed.port is not None
            or not any(host == h or host.endswith("." + h) for h in ALLOWED_MEETING_HOSTS)):
        return None
    return urlunparse(("https", host, parsed.path, "", parsed.query, ""))


class MeetingAccess:
    """Which engine client may see (or act on) a meeting, for the person asking.

    Your own meetings first. Then a colleague's recording: anyone who was in that meeting may read it,
    managers may read the team's, and admins may also act on them."""

    def __init__(self, service: DialoService, accounts: Accounts) -> None:
        self.service, self.accounts = service, accounts

    def own(self, request: Request) -> EngineClient:
        return self.accounts.engine_for(current_user(request))

    @staticmethod
    def rows_of(engine: EngineClient) -> list[dict]:
        """A person's latest meetings plus their calendar meetings (the engine pages at 100 rows)."""
        rows = {r.get("id"): r for r in engine.meetings(limit=ENGINE_PAGE)}
        for row in engine.planned_meetings(limit=ENGINE_PAGE):
            rows.setdefault(row.get("id"), row)
        return list(rows.values())

    def __call__(self, request: Request, meeting_id: int, write: bool = False) -> tuple[EngineClient, dict]:
        user, own = current_user(request), self.own(request)
        try:
            return own, own.meeting(meeting_id)
        except EngineError as error:
            if not error.refused:
                raise                                    # the engine is down: say so, don't guess
            owner = self.service.store.meeting_owner(meeting_id)
            other = (self.accounts.engine_for_account(owner)
                     if owner is not None and owner != user.engine_user_id else None)
            if other is None:
                raise
            row = other.meeting(meeting_id)
            if (user.can("users.manage") if write else self._may_read(user, own, row)):
                return other, row
            raise

    def _may_read(self, user, own: EngineClient, row: dict) -> bool:
        return (user.can("team.read") or (user.vouched and invited(row, user.email))
                or was_in(self.rows_of(own), row))

    def shared_with(self, own_rows: list[dict], user) -> list[dict]:
        """Colleagues' recordings of meetings this person was in (and didn't record themselves)."""
        engine_user_id = user.engine_user_id
        mine = {r.get("id") for r in own_rows}
        by_invite = self.service.store.recorded_for_invitee(user.email, engine_user_id) if user.vouched else []
        found: dict[int, dict] = {r["id"]: r for r in by_invite if r["id"] not in mine and invited(r, user.email)}
        for row in own_rows:
            key = meeting_key(row)
            if key is None or meeting_time(row) is None:
                continue
            for theirs in self.service.store.recorded_by_others(*key, engine_user_id):
                if theirs["id"] not in mine and was_in([row], theirs):
                    found[theirs["id"]] = theirs
        return list(found.values())


def _recorded_by(accounts: Accounts, row: dict, user) -> str:
    """Who recorded a colleague's meeting ('' for your own)."""
    owner = row.get("user_id")
    if owner in (None, user.engine_user_id):
        return ""
    colleague = accounts.users.by_engine_account(owner)
    return colleague.display_name if colleague else "a colleague"


def _problem(page: Pages, request: Request, error: EngineError):
    return page(request, "error.html", status_code=404 if error.refused else 502,
                problem=NOT_FOUND if error.refused else str(error))


def _people(row: dict, lines) -> dict:
    """Who was invited (this meeting's calendar invite) and who was heard (its transcript), never merged."""
    invited = [{"name": a.get("name") or None, "email": a.get("email") or None,
                "response_status": str(a.get("partstat") or "").lower() or None}
               for a in (row.get("data") or {}).get("attendees") or [] if isinstance(a, dict)]
    return {"invited": invited, "heard": sorted({line.speaker for line in lines if line.speaker})}


def _history(row: dict) -> list[dict]:
    steps = (row.get("data") or {}).get("status_transition") or []
    return [{"to": (s.get("to") or "").replace("_", " "), "at": parse_time(s.get("timestamp"))}
            for s in steps if isinstance(s, dict) and s.get("to")]


def _planned(rows: list[dict]) -> list[dict]:
    return [r for r in rows if r.get("id") is not None and (r.get("status") or "").lower() in UPCOMING_STATES]


def _missed(planned: list[dict], recorded: list[dict], planner: RecordingPlanner, now: datetime) -> list[dict]:
    """Calendar meetings of the last two weeks that nobody recorded, with Dialo's reason."""
    gone = [r for r in planned if (at := meeting_time(r)) is not None and now - MISSED_FOR <= at < now - GRACE
            and not any(same_meeting(r, rec) for rec in recorded)]
    plans = planner.plans.plans_for(r["id"] for r in gone)
    return [{**r, "dialo_reason": (plans[r["id"]]["reason"] if r["id"] in plans and not plans[r["id"]]["record"]
                                   else NOT_SENT)} for r in gone]


def _entry(service: DialoService, accounts: Accounts, row: dict, user, analyses: dict) -> dict:
    missed = row.get("dialo_reason")
    ref = meeting_ref(row)
    return {"row": row, "ref": ref, "when": ref.started_at or meeting_time(row), "analysis": analyses.get(str(row["id"])),
            "busy": service.is_busy(int(row["id"])), "by": _recorded_by(accounts, row, user),
            "status": "not_recorded" if missed else view.display_status(row),
            "reason": missed or view.not_recorded(row) or "", "link": not missed}


def meetings_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                    access: MeetingAccess, planner: RecordingPlanner) -> APIRouter:
    router = APIRouter()

    @router.get("/", response_class=HTMLResponse)
    def index(request: Request, q: str = "", platform: str = "", status: str = ""):
        rows, planned, problem, user = [], [], "", current_user(request)
        q, platform, status = q.strip()[:100], platform.strip().lower()[:20], status.strip().lower()[:30]
        try:
            own = access.own(request)
            rows = own.meetings(limit=50)
            service.store.remember_meetings(rows)
            planned = own.planned_meetings()
        except EngineError as error:
            problem = str(error)
        now = datetime.now(timezone.utc)
        planned = list({r["id"]: r for r in _planned(rows) + _planned(planned)}.values())
        shared = [r for r in access.shared_with(rows + planned, user)
                  if (r.get("status") or "").lower() not in UPCOMING_STATES]
        recorded = [r for r in rows if r.get("id") is not None
                    and (r.get("status") or "").lower() not in UPCOMING_STATES] + shared
        past = sorted(recorded + _missed(planned, recorded, planner, now),
                      key=lambda r: str(meeting_time(r) or ""), reverse=True)
        analyses = service.store.get_many(r["id"] for r in past)
        entries = [_entry(service, accounts, r, user, analyses) for r in past]
        shown = [e for e in entries if view.matches(e["row"], q, platform, status, e["status"])]
        return page(request, "index.html", meetings=shown, problem=problem, total=len(entries),
                    coming_up=with_plans(upcoming(planned, now), planner, accounts)[:COMING_UP],
                    bot_name=settings.bot_name, hubspot_live=bool(settings.hubspot_token),
                    q=q, platform=platform, status=status,
                    platforms=sorted({(r.get("platform") or "").lower() for r in past if r.get("platform")}),
                    statuses=sorted({e["status"] for e in entries if e["status"]}))

    @router.post("/join")
    def join(request: Request, meeting_url: str = Form(...)):
        url = clean_meeting_url(meeting_url)
        if url is None:
            return go("/", error="That is not a Teams, Google Meet or Zoom meeting link.")
        try:
            access.own(request).send_bot(url, settings.bot_name)
        except EngineError as error:
            return go("/", error=str(error))
        return go("/", message=f"{settings.bot_name} is on its way. Admit it from the lobby.")

    @router.get("/meetings/{meeting_id}", response_class=HTMLResponse)
    def meeting(request: Request, meeting_id: int):
        try:
            engine, row = access(request, meeting_id)
            source, lines = service.transcript(engine, meeting_id, settled=is_settled(row))
        except EngineError as error:
            return _problem(page, request, error)
        try:
            recording = engine.recording_for(meeting_id)
        except EngineError:
            recording = None
        user, status = current_user(request), (row.get("status") or "").lower()
        shown = lines[:MAX_TRANSCRIPT_LINES_ON_PAGE]
        stats = call_stats(lines, source)
        mine = row.get("user_id") in (None, user.engine_user_id)
        return page(request, "meeting.html", recorded_by=_recorded_by(accounts, row, user),
                    blocks=view.transcript_blocks(shown, source), facts=view.facts(row, lines),
                    stats=stats, clock=clock,
                    people=_people(row, lines), history=_history(row), formats=tuple(FORMATS),
                    questions=service.store.questions(user.id, f"meeting:{meeting_id}", limit=5), ref=meeting_ref(row), stored=service.store.get(meeting_id), source=source,
                    status=status, live=status in LIVE_STATES, recording=recording,
                    can_act=mine or user.can("users.manage"), lines=lines,
                    transcript_text=render_for_prompt(shown), transcript_cut=len(lines) > len(shown),
                    busy=service.is_busy(meeting_id), failure=service.last_error.get(meeting_id, ""),
                    sync=service.store.last_sync(meeting_id), hubspot_live=bool(settings.hubspot_token))

    @router.get("/meetings/{meeting_id}/recording")
    def recording(request: Request, meeting_id: int, download: bool = False):
        try:
            engine, _row = access(request, meeting_id)
            found = engine.recording_for(meeting_id)
            if not found:
                return Response("No recording for this meeting.", status_code=404)
            status, headers, body = engine.media(found["id"], found["media_id"], request.headers.get("range"))
        except EngineError as error:
            return Response("The recording isn't available.", status_code=404 if error.refused else 502)
        if download:
            extension = "".join(ch for ch in found.get("format", "webm") if ch.isalnum())[:5] or "webm"
            headers = {**headers, "Content-Disposition": f'attachment; filename="dialo-meeting-{meeting_id}.{extension}"'}
        return StreamingResponse(body, status_code=status, headers=headers,
                                 media_type=headers.get("content-type", "audio/webm"))

    @router.post("/meetings/{meeting_id}/stop")
    def stop_notetaker(request: Request, meeting_id: int):
        try:
            engine, row = access(request, meeting_id, write=True)
            ref = meeting_ref(row)
            engine.stop_bot(ref.platform, ref.native_id)
        except EngineError as error:
            return go(f"/meetings/{meeting_id}", error=NOT_FOUND if error.refused else str(error))
        return go(f"/meetings/{meeting_id}", message=f"{settings.bot_name} is leaving the meeting.")

    @router.post("/meetings/{meeting_id}/analyze")
    def analyze(request: Request, meeting_id: int):
        try:
            engine, _row = access(request, meeting_id, write=True)
        except EngineError as error:
            return go(f"/meetings/{meeting_id}", error=NOT_FOUND if error.refused else str(error))
        if service.is_busy(meeting_id):
            return go(f"/meetings/{meeting_id}", message="Already analysing this meeting.")
        service.analyze_in_background(engine, meeting_id)
        return go(f"/meetings/{meeting_id}", message="Analysing with Claude: this takes about a minute.")

    router.add_api_route("/meetings/{meeting_id}/hubspot", _hubspot_route(service, settings, access),
                         methods=["POST"])

    @router.post("/hubspot/setup")
    def hubspot_setup(request: Request):
        require(request, "hubspot.setup")
        try:
            results = service.hubspot_setup()
        except RuntimeError as error:
            return go("/connections", error=str(error))
        if any(not r.get("ok") for r in results):
            return go("/connections", error="HubSpot setup failed; see the Dialo log.")
        return go("/connections", message="Dialo fields are set up in HubSpot.")

    @router.get("/digest", response_class=HTMLResponse)
    def digest(request: Request, scope: str = "mine"):
        user = current_user(request)
        team = scope == "team" and user.can("team.read")
        analyses = service.store.all() if team else service.store.all(owner_id=user.engine_user_id)
        return page(request, "digest.html", digest=build_digest(analyses), team=team, can_team=user.can("team.read"))

    return router


def _hubspot_route(service: DialoService, settings: Settings, access: MeetingAccess):
    def hubspot(request: Request, meeting_id: int, deal_id: str = Form(""), action: str = Form("preview")):
        here = f"/meetings/{meeting_id}"
        try:
            access(request, meeting_id, write=True)
        except EngineError as error:
            return go(here, error=NOT_FOUND if error.refused else str(error))
        live = action == "send"
        if live and not settings.hubspot_token:
            return go(here, error="Set HUBSPOT_TOKEN to send to HubSpot.")
        deal = deal_id.strip()
        if deal and not valid_deal_id(deal):
            return go(here, error="The HubSpot deal ID is digits only.")
        try:
            outcome = service.hubspot(meeting_id, deal or None, live)
        except (RuntimeError, ValueError) as error:
            return go(here, error=str(error), anchor="#hubspot")
        failed = live and any(not r.get("ok") for r in outcome["results"] or [])
        note = ("HubSpot rejected a step; see below." if failed else
                "Sent to HubSpot." if live else "Preview ready: nothing was sent.")
        return go(here, message=note, anchor="#hubspot")

    return hubspot
