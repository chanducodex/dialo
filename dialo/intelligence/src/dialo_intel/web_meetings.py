"""Meetings: the list, sending the notetaker, a meeting's report, recording, stop, analysis, HubSpot
and the weekly digest.

Engine calls are made with the signed-in person's own key. A manager may also read, and an admin act
on, a team member's analysed meeting; that fallback is taken only when the engine says the meeting
isn't the person's own (never when the engine is simply down).
"""
from __future__ import annotations

import logging

import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse, urlunparse

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import HTMLResponse, Response, StreamingResponse

from dialo_intel import audit_log
from dialo_intel.accounts import Accounts
from dialo_intel.config import Settings
from dialo_intel.digest import build_digest
from dialo_intel.engine_client import LIVE_STATUSES, EngineClient, EngineError, meeting_ref, parse_time
from dialo_intel.followup_store import FollowUpStore
from dialo_intel.hubspot import valid_deal_id
from dialo_intel import capacity
from dialo_intel import error_text, wording
from dialo_intel import meeting_view as view
from dialo_intel import meeting_extras_view as extras
from dialo_intel import meeting_list as listing
from dialo_intel.notes_store import NotesStore
from dialo_intel.notes_overlay import edited, edited_all
from dialo_intel.send_guard import Resender, after_conflict, ask_before_sending, bell_resender
from dialo_intel.call_stats import call_stats, clock
from dialo_intel.recording_plan import EARLIEST
from dialo_intel.scheduler import GRACE, RecordingPlanner
from dialo_intel.transcript_export import FORMATS
from dialo_intel.sharing import bot_row, could_show, invited, meeting_key, meeting_time, same_meeting, was_in
from dialo_intel.service import DialoService, is_settled
from dialo_intel.share_store import ShareStore
from dialo_intel.speakers_view import speaker_page
from dialo_intel.private_store import PrivateStore, Privacy
from dialo_intel.transcript import render_for_prompt
from dialo_intel.web_calendar import UPCOMING_STATES, upcoming, with_plans
from dialo_intel.web_common import Pages, current_user, go, relay_bytes, require
from dialo_intel.web_policy import link_refusal
from dialo_intel.user_tz import request_zone

ALLOWED_MEETING_HOSTS = ("teams.microsoft.com", "teams.live.com", "teams.cloud.microsoft", "meet.google.com", "zoom.us",
                         "meet.jit.si")
JOIN_LANGUAGES = (("en", "English"), ("", "Detect automatically"), ("es", "Spanish"), ("fr", "French"), ("de", "German"),
                  ("pt", "Portuguese"), ("it", "Italian"), ("nl", "Dutch"), ("hi", "Hindi"), ("ar", "Arabic"),
                  ("ja", "Japanese"), ("zh", "Chinese"))
PASSCODE = re.compile(r"[A-Za-z0-9._-]{1,64}")
MAX_TRANSCRIPT_LINES_ON_PAGE = 1500
LIVE_STATES = LIVE_STATUSES
log = logging.getLogger("dialo.meetings")
NOT_FOUND = "That meeting doesn't exist, or it isn't yours."
MISSED_FOR = timedelta(days=14)            # how far back calendar meetings without a recording are listed
COMING_UP = 3
ENGINE_PAGE = 100                          # the most rows the engine returns at once
NOT_SENT = "The notetaker wasn't sent: Dialo or its meeting service wasn't running at the time"
SCOPES = ("mine", "team")
SCOPE_KEPT_FOR = 365 * 86400               # a person's Mine/Team choice on the list is remembered for a year


def scope_cookie(settings: Settings, user) -> str:
    """The cookie that remembers one person's Mine/Team choice: named for the person, so a shared browser
    never hands one person's choice to another (and for the instance, so live and staging never mix)."""
    return f"{settings.session_cookie}_scope_{user.id}"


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

    Your own meetings first. Then a colleague's recording, when facts you don't control show you were in
    it: the recorder's invite lists you (accounts an admin added), or your own notetaker was admitted to
    it. Managers may read the team's, and admins may also act on them. The owner (or an admin) may also
    share a meeting with named colleagues: an explicit grant. A private meeting is only for the people who
    were part of it: never through the team path, not even for managers and admins."""

    def __init__(self, service: DialoService, accounts: Accounts, grants: ShareStore | None = None,
                 private: PrivateStore | None = None) -> None:
        self.service, self.accounts = service, accounts
        self.grants = grants or ShareStore(accounts.settings.data_dir / "dialo.db")
        self.private = private or PrivateStore(accounts.settings.data_dir / "dialo.db")
        self.privacy = Privacy(self.private, self.grants, service.store)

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
        user = current_user(request)
        return self._resolve(user, self.own(request), meeting_id, write)

    def _resolve(self, user, own: EngineClient, meeting_id: int, write: bool) -> tuple[EngineClient, dict]:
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
            if self._may_write(user, own, row) if write else self._may_read(user, own, row):
                return other, row
            raise

    def can_read(self, user, meeting_id: int) -> bool:
        """Whether another person may open this meeting (for mentions and notifications)."""
        if not user.active or not user.engine_key:
            return False
        try:
            self._resolve(user, self.accounts.engine_for(user), int(meeting_id), write=False)
        except (EngineError, RuntimeError):
            return False
        return True

    def _is_private(self, row: dict) -> bool:
        return row.get("id") is not None and self.private.is_private(int(row["id"]))

    def _participant(self, user, own: EngineClient, row: dict) -> bool:
        """Part of the meeting by facts the person doesn't control (the owner path is checked earlier)."""
        return ((user.vouched and invited(row, user.email))
                or (row.get("id") is not None and self.grants.granted(int(row["id"]), user.id))
                or self._bot_was_in(own, own.meetings(limit=ENGINE_PAGE), row))

    def _may_write(self, user, own: EngineClient, row: dict) -> bool:
        return user.can("users.manage") and (not self._is_private(row) or self._participant(user, own, row))

    @staticmethod
    def _bot_was_in(engine: EngineClient, my_rows: list[dict], theirs: dict) -> bool:
        """One of the person's own notetakers was admitted to `theirs`. The meeting list leaves the history
        out, so each candidate is read in full."""
        for row in my_rows:
            if not could_show(row, theirs):
                continue
            try:
                full = row if "status_transition" in (row.get("data") or {}) else engine.meeting(int(row["id"]))
            except (EngineError, KeyError, TypeError, ValueError):
                continue
            if was_in([full], theirs):
                return True
        return False

    def _may_read(self, user, own: EngineClient, row: dict) -> bool:
        if user.can("team.read") and not self._is_private(row):
            return True
        return self._participant(user, own, row)

    def shared_with(self, own_rows: list[dict], user) -> list[dict]:
        """Colleagues' recordings of meetings this person was in (and didn't record themselves)."""
        engine_user_id = user.engine_user_id
        mine = {r.get("id") for r in own_rows}
        by_invite = self.service.store.recorded_for_invitee(user.email, engine_user_id) if user.vouched else []
        found: dict[int, dict] = {r["id"]: r for r in by_invite if r["id"] not in mine and invited(r, user.email)}
        granted = self.service.store.meeting_rows(self.grants.meetings_for(user.id))
        found.update({row_id: row for row_id, row in granted.items() if row_id not in mine})
        own = None
        for row in own_rows:
            key = meeting_key(row)
            if key is None or meeting_time(row) is None or not bot_row(row):
                continue                                 # only the person's own notetakers can show they were there
            for theirs in self.service.store.recorded_by_others(*key, engine_user_id):
                if theirs["id"] in mine or theirs["id"] in found:
                    continue
                own = own or self.accounts.engine_for(user)
                if self._bot_was_in(own, [row], theirs):
                    found[theirs["id"]] = theirs
        return list(found.values())


def _recorded_by(accounts: Accounts, row: dict, user) -> str:
    """Who recorded a colleague's meeting ('' for your own)."""
    owner = row.get("user_id")
    if owner in (None, user.engine_user_id):
        return ""
    colleague = accounts.users.by_engine_account(owner)
    return colleague.display_name if colleague else "a colleague"


def recording_media_type(engine_type: str | None, kind: str, fmt: str | None) -> str:
    """The Content-Type a recording is served with: only ever audio/* or video/*. A generic or other
    type from the engine becomes the expected one for this recording's kind and format."""
    given = (engine_type or "").strip()
    if given.lower().startswith(("audio/", "video/")):
        return given
    top = "video" if kind == "video" else "audio"
    sub = {"webm": "webm", "mp4": "mp4", "wav": "wav", "ogg": "ogg", "m4a": "mp4"}.get((fmt or "").lower(), "webm")
    return f"{top}/{sub}"


def _problem(page: Pages, request: Request, error: EngineError):
    return page(request, "error.html", status_code=404 if error.refused else 502,
                problem=NOT_FOUND if error.refused else str(error), retry=not error.refused)


def _people(row: dict, lines) -> dict:
    """Who was invited (this meeting's calendar invite) and who was heard (its transcript), never merged."""
    invited = [{"name": a.get("name") or None, "email": a.get("email") or None,
                "response_status": wording.invite_answer(a.get("partstat"))}
               for a in (row.get("data") or {}).get("attendees") or [] if isinstance(a, dict)]
    return {"invited": invited, "heard": sorted({line.speaker for line in lines if line.speaker})}


def _history(row: dict) -> list[dict]:
    steps = (row.get("data") or {}).get("status_transition") or []
    return [{"to": wording.timeline_step(s.get("to"), row), "at": parse_time(s.get("timestamp"))}
            for s in steps if isinstance(s, dict) and s.get("to")]


def _own_rows(service: DialoService, access: MeetingAccess, request: Request,
              wanted: int) -> tuple[list[dict], list[dict], bool, str]:
    """Your newest rows (as many as the list's page needs), your planned meetings, whether the engine has older
    rows, and what went wrong reading them ('' when nothing did)."""
    rows, planned, more = [], [], False
    try:
        own = access.own(request)
        rows, more = listing.read_runs(own, wanted, counts=lambda row: bool(_recorded([row])))
        service.store.remember_meetings(rows)
        planned = own.planned_meetings()
    except EngineError as error:
        return rows, planned, more, str(error)
    return rows, planned, more, ""


def _recorded(rows: list[dict]) -> list[dict]:
    return [r for r in rows if r.get("id") is not None and (r.get("status") or "").lower() not in UPCOMING_STATES]


def _past_rows(service: DialoService, access: MeetingAccess, planner: RecordingPlanner, user, rows: list[dict],
               planned: list[dict], team: bool, wanted: int) -> tuple[list[dict], bool]:
    """Everything the list can show, newest first: your recordings, colleagues' recordings of meetings you were in,
    calendar meetings nobody recorded and, on Team, colleagues' recordings from Dialo's table (never one engine
    call per person); and whether that table holds older ones."""
    recorded, more = _recorded(rows) + _recorded(access.shared_with(rows + planned, user)), False
    if team:
        owners = listing.colleague_accounts(access.accounts.users.all(), user)
        others, more = listing.team_rows(service.store, access.privacy, user, owners, wanted, UPCOMING_STATES)
        recorded = list({r["id"]: r for r in recorded + _recorded(others)}.values())
    past = recorded + _missed(user, recorded, planner, datetime.now(timezone.utc))
    return sorted(past, key=lambda r: meeting_time(r) or EARLIEST, reverse=True), more


def _list_page(service: DialoService, past: list[dict], at: int, filters: tuple[str, str, str], team: bool,
               unread: bool) -> tuple[list[dict], list[dict], listing.Paging]:
    """The rows matching the search box and filters (every row when there are none), and page `at` of them."""
    q, platform, status = filters
    searching = bool(q or platform or status)
    titles = service.store.ai_titles(r["id"] for r in past if r.get("id")) if searching else {}
    found = listing.search(past, q, platform, status, titles) if searching else past
    chunk, paging = listing.one_page(found, at, unread and not searching, listing.page_link(team, *filters),
                                     capped=searching and unread)
    return found, chunk, paging


def _page_entries(service: DialoService, accounts: Accounts, user, chunk: list[dict], tz=None) -> list[dict]:
    """One page's rows as list entries, with repeat runs of a meeting folded into the newest. `tz`: the reader's
    zone, for an untitled meeting's date."""
    now = datetime.now(timezone.utc)
    analyses = service.store.get_many(r["id"] for r in chunk if not r.get("dialo_reason"))
    return [{**e, "send_again": e["link"] and extras.can_send_again(e["row"], now)}
            for e in extras.group_runs([_entry(service, accounts, r, user, analyses, tz) for r in chunk])]


def _planned(rows: list[dict]) -> list[dict]:
    return [r for r in rows if r.get("id") is not None and (r.get("status") or "").lower() in UPCOMING_STATES]


def _missed(user, recorded: list[dict], planner: RecordingPlanner, now: datetime) -> list[dict]:
    """Calendar meetings of the last two weeks that nobody recorded, with Dialo's reason. Built from
    Dialo's own decisions: the engine deletes a one-off meeting's row, and moves a recurring one on."""
    out = []
    for d in planner.plans.history(user.id, now - MISSED_FOR, now - GRACE):
        if not d["native_id"]:
            continue                                     # no meeting link: nothing a notetaker could join
        row = {"id": d["row_id"], "user_id": user.engine_user_id, "platform": d["platform"],
               "native_meeting_id": d["native_id"], "status": "scheduled", "start_time": None, "end_time": None,
               "data": {"scheduled_at": d["at"], "title": d["title"], "calendar_managed": True}}
        if not any(same_meeting(row, rec) for rec in recorded):
            out.append({**row, "dialo_reason": NOT_SENT if d["record"] else d["reason"]})
    return out


def _entry(service: DialoService, accounts: Accounts, row: dict, user, analyses: dict, tz=None) -> dict:
    missed = row.get("dialo_reason")
    ref = meeting_ref(row)
    if missed:       # a past calendar occurrence: its row id may belong to a later recording now
        when = meeting_time(row)
        return {"row": row, "ref": ref, "when": when, "analysis": None, "busy": False, "by": "",
                "status": "not_recorded", "reason": missed, "link": False, "title": ref.title or view.untitled_label(ref.platform, when, tz),
                "named": bool(ref.title)}
    when = ref.started_at or meeting_time(row)
    analysis = analyses.get(str(row["id"]))
    ai_title = analysis.analysis.ai_title if analysis is not None else ""
    return {"row": row, "ref": ref, "when": when, "analysis": analysis,
            "busy": service.is_busy(int(row["id"])), "by": _recorded_by(accounts, row, user),
            "status": view.display_status(row), "reason": view.not_recorded(row) or "", "link": True,
            "title": view.display_title(ref.title, ref.platform, when, ai_title, tz), "named": bool(ref.title),
            "ai_titled": not ref.title and bool(ai_title)}


def _chosen_scope(request: Request, settings: Settings, user, asked: str) -> tuple[str, bool]:
    """(the scope to show, whether it was asked for in the URL): an explicit ?scope= wins, else the one this
    person last chose here, else Mine. Team is only ever shown to people who may read the team's meetings."""
    asked = asked.strip().lower()
    stored = request.cookies.get(scope_cookie(settings, user), "")
    scope = asked if asked in SCOPES else stored if stored in SCOPES else "mine"
    shown = "team" if scope == "team" and user.can("team.read") else "mine"
    return shown, asked in SCOPES and shown == asked


def _meeting_extras(engine: EngineClient, row: dict, meeting_id: int, user, notes: NotesStore, can_act: bool) -> dict:
    """The meeting chat, the other runs of this meeting, your note, and whether Send again applies."""
    ref = meeting_ref(row)
    try:
        fetched = engine.meeting_chat(ref.platform, ref.native_id) if ref.platform and ref.native_id else []
    except EngineError:
        fetched = []
    try:
        runs = extras.other_runs(engine.meetings(limit=ENGINE_PAGE), row)
    except EngineError:
        runs = []
    return {"chat": extras.chat_lines(row, fetched), "my_note": notes.get(meeting_id, user.id),
            "other_runs": [{"id": r.get("id"), "when": meeting_time(r), "status": r.get("status") or ""} for r in runs],
            "send_again": can_act and extras.can_send_again(row, datetime.now(timezone.utc)),
            "send_again_note": extras.send_again_note(row)}


def _notes_context(stored, meeting_id: int, can_act: bool) -> dict:
    """What the AI notes add to the page: the At a glance strip, linked recommended actions, suggested questions."""
    if stored is None:
        return {"glance": None, "rec_actions": [], "suggested": []}
    a = stored.analysis
    return {"glance": view.glance(a), "rec_actions": view.recommended_actions(a, meeting_id, can_act),
            "suggested": view.suggested_questions(a)}


def _coming_up(items: list[dict]) -> list[dict]:
    return [{**m, "manual": extras.is_manual_plan(m["row"]), "link": extras.meeting_link(m["row"])} for m in items]


def meetings_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                    access: MeetingAccess, planner: RecordingPlanner, *, resender: Resender | None = None) -> APIRouter:
    router = APIRouter()
    notes = NotesStore(settings.data_dir / "dialo.db")
    resender = resender or bell_resender(settings.data_dir)      # the app passes its one shared Resender
    followups = FollowUpStore(settings.data_dir / "dialo.db")    # action items people ticked off

    @router.get("/", response_class=HTMLResponse)
    def index(request: Request, q: str = "", platform: str = "", status: str = "", scope: str = "",
              page_asked: str = Query("", alias="page")):
        user = current_user(request)
        q, platform, status = q.strip()[:100], platform.strip().lower()[:20], status.strip().lower()[:30]
        scope, chose = _chosen_scope(request, settings, user, scope)
        team, searching, at = scope == "team", bool(q or platform or status), listing.page_number(page_asked)
        wanted = listing.rows_wanted(at, searching)
        rows, planned, more, problem = _own_rows(service, access, request, wanted)
        planned = list({r["id"]: r for r in _planned(rows) + _planned(planned)}.values())
        past, team_more = _past_rows(service, access, planner, user, rows, planned, team, wanted)
        unread = more or team_more                       # older recordings exist that weren't read for this page
        found, chunk, paging = _list_page(service, past, at, (q, platform, status), team, unread)
        entries, now = _page_entries(service, accounts, user, chunk, request_zone(request)), datetime.now(timezone.utc)
        response = page(request, "index.html", meetings=view.fold_failed(entries), problem=problem,
                        total=len(past) if searching else paging.total,          # a search reads "3 of 40"
                        shown_count=len(found) if searching else paging.total, paging=paging,   # None: not all read
                        coming_up=_coming_up(with_plans(upcoming(planned, now), planner, accounts)[:COMING_UP]),
                        bot_name=settings.bot_name, hubspot_live=bool(settings.hubspot_token), join_languages=JOIN_LANGUAGES,
                        q=q, platform=platform, status=status, team=team, can_team=user.can("team.read"),
                        platforms=sorted({(r.get("platform") or "").lower() for r in past if r.get("platform")}),
                        statuses=sorted({s for s in map(listing.shown_status, past) if s}))
        if chose:                       # remember it for next time (a member's refused Team is no choice)
            response.set_cookie(scope_cookie(settings, user), "team" if team else "mine", max_age=SCOPE_KEPT_FOR,
                                httponly=True, samesite="lax", secure=settings.cookie_secure, path="/")
        return response

    @router.post("/join")
    def join(request: Request, meeting_url: str = Form(...), language: str = Form("en"), passcode: str = Form(""),
             anyway: str = Form(""), override: str = Form("")):
        url = clean_meeting_url(meeting_url)
        if url is None:
            return go("/", error="That is not a Teams, Google Meet, Zoom or Jitsi meeting link.")
        if language not in {code for code, _ in JOIN_LANGUAGES}:
            return go("/", error="Pick a language from the list.")
        code = passcode.strip()
        if code and not PASSCODE.fullmatch(code):
            return go("/", error="A passcode is letters, digits, dot, dash or underscore.")
        user, engine = current_user(request), access.own(request)
        if held := link_refusal(request, page, settings, accounts.users, engine, url, back="/", action="/join",
                                override=override, fields={"meeting_url": url, "language": language, "passcode": code,
                                                           "anyway": anyway}):
            return held                                  # a calendar meeting the company recording policy excludes
        if full := capacity.refusal(accounts, settings):     # DIALO_MAX_LIVE_NOTETAKERS
            return go("/", error=full)
        if anyway != "1":                                # one notetaker per meeting: ask before sending a second
            colleague = ask_before_sending(accounts, service.store, user, user, url, access.can_read)
            if colleague is not None:
                return page(request, "join_confirm.html", colleague=colleague, bot_name=settings.bot_name,
                            action="/join", back="/",
                            fields={"meeting_url": url, "language": language, "passcode": code})
        try:
            engine.send_bot(url, settings.bot_name, language=language or None, passcode=code or None)
        except EngineError as error:
            outcome = (after_conflict(engine, url, settings.bot_name, user.id, resender, language=language or None,
                                      passcode=code or None) if error.status == 409 else None)
            if outcome is None:
                return go("/", error=error_text.for_send(error, engine))
            return go(outcome.path, message=outcome.message, error=outcome.error)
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
        # a long live meeting shows its latest lines (the real-time stream adds to the end); afterwards, the start
        shown = (lines[-MAX_TRANSCRIPT_LINES_ON_PAGE:] if status in LIVE_STATES
                 else lines[:MAX_TRANSCRIPT_LINES_ON_PAGE])
        named = speaker_page(service, accounts, row, lines, user)      # speaker chips, and which speaker is the owner
        stats = call_stats(lines, source, rep=named["owner_speaker"])
        if is_settled(row):                      # keep finished meetings' talk numbers for the dashboard
            for listener in getattr(service, "analysis_listeners", ()):
                listener(meeting_id, source, lines)
        mine = row.get("user_id") in (None, user.engine_user_id)
        can_act = mine or user.can("users.manage")
        stored = edited(service, service.store.get(meeting_id))      # with people's edits to the notes
        audit_log.record_read(accounts.users, user, audit_log.VIEWED_MEETING, meeting_id)
        return page(request, "meeting.html", recorded_by=_recorded_by(accounts, row, user),
                    **_meeting_extras(engine, row, meeting_id, user, notes, can_act),
                    blocks=view.transcript_blocks(shown, source), facts=view.facts(row, lines),
                    stats=stats, clock=clock, title=view.page_title(row, stored, request_zone(request)), **named,
                    people=_people(row, lines), history=_history(row), formats=tuple(FORMATS),
                    questions=service.store.questions(user.id, f"meeting:{meeting_id}", limit=5), ref=meeting_ref(row), stored=stored, source=source,
                    **_notes_context(stored, meeting_id, can_act),
                    status=status, live=status in LIVE_STATES, recording=recording,
                    can_act=can_act, lines=lines,
                    transcript_text=render_for_prompt(shown), transcript_cut=len(lines) > len(shown),
                    busy=service.is_busy(meeting_id), failure=error_text.analysis_failure(service, meeting_id),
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
        media_type = recording_media_type(headers.get("content-type"), found.get("kind", "audio"), found.get("format"))
        headers = {k: v for k, v in headers.items() if k.lower() != "content-type"}
        audit_log.record_read(accounts.users, current_user(request), audit_log.DOWNLOADED_RECORDING if download
                              else audit_log.STREAMED_RECORDING, meeting_id)
        if download:
            extension = "".join(ch for ch in found.get("format", "webm") if ch.isalnum())[:5] or "webm"
            headers = {**headers, "Content-Disposition": f'attachment; filename="dialo-meeting-{meeting_id}.{extension}"'}
        return StreamingResponse(relay_bytes(body), status_code=status, headers=headers, media_type=media_type)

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
            engine, row = access(request, meeting_id, write=True)
        except EngineError as error:
            return go(f"/meetings/{meeting_id}", error=NOT_FOUND if error.refused else str(error))
        if (row.get("status") or "").lower() in LIVE_STATES:      # notes from part of a call would stick
            return go(f"/meetings/{meeting_id}", error="The call is still going. Notes are written when it ends.")
        if service.is_busy(meeting_id):
            return go(f"/meetings/{meeting_id}", message="Already analysing this meeting.")
        service.analyze_in_background(engine, meeting_id)
        return go(f"/meetings/{meeting_id}", message="Dialo AI is writing the notes: this takes about a minute.")

    router.add_api_route("/meetings/{meeting_id}/hubspot", _hubspot_route(service, settings, access),
                         methods=["POST"])

    @router.post("/hubspot/setup")
    def hubspot_setup(request: Request):
        admin = require(request, "hubspot.setup")
        try:
            results = service.hubspot_setup()
        except RuntimeError as error:
            return go("/connections", error=str(error))
        audit_log.record(accounts.users, admin, "set up the HubSpot fields", target="HubSpot",
                         detail=f"{sum(bool(r.get('ok')) for r in results)} of {len(results)} fields")
        if any(not r.get("ok") for r in results):
            return go("/connections", error="HubSpot setup failed; see the Dialo log.")
        return go("/connections", message="Dialo fields are set up in HubSpot.")

    @router.get("/digest", response_class=HTMLResponse)
    def digest(request: Request, scope: str = "mine"):
        user = current_user(request)
        team = scope == "team" and user.can("team.read")
        analyses = edited_all(service, access.privacy.analyses(user, service.store.all()) if team
                              else service.store.all(owner_id=user.engine_user_id))
        done = followups.done_keys(build_digest(analyses).action_keys())
        digest = build_digest(analyses, done=done)
        return page(request, "digest.html", digest=digest, team=team, can_team=user.can("team.read"),
                    groups=digest.grouped_actions(mine=user.display_name, zone=request_zone(request)))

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

