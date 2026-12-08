"""Meeting extras: search inside transcripts, personal notes, meetings planned by hand, and the
"Send now" / "Send again" / "Cancel" actions.

Every engine call uses the right key: a person's own key for their meetings, the owner's key for a
colleague's meeting they may read (search) or, for admins, act on (MeetingAccess with write=True).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from dialo_intel import meeting_extras_view as extras
from dialo_intel.accounts import Accounts
from dialo_intel.config import Settings
from dialo_intel.send_guard import Resender, after_conflict, ask_before_sending, bell_resender
from dialo_intel.engine_client import SEARCH_QUERY_CAP, EngineClient, EngineError, meeting_ref
from dialo_intel.meeting_search import MeetingResult, group_hits, query_terms
from dialo_intel.notes_store import MAX_NOTE, NotesStore, clean_note
from dialo_intel.service import DialoService
from dialo_intel.search_answer import ask_moments, moments_of
from dialo_intel.sharing import meeting_time
from dialo_intel.web_common import Pages, current_user, go
from dialo_intel.web_meeting_tools import ASK_BUSY, ASK_FAILED, ASK_GATE
from dialo_intel.web_meetings import NOT_FOUND, MeetingAccess, clean_meeting_url

log = logging.getLogger("dialo.web")
OWN_HITS = 50
SHARED_MEETINGS_SEARCHED = 25
HITS_PER_SHARED_MEETING = 5
TEAM_HITS_PER_PERSON = 20
UNKNOWN_ROWS_FETCHED = 20
MAX_TITLE = 200
MAX_OFFSET_MIN = 14 * 60
PLAN_HORIZON = timedelta(days=366)
PAST_SLACK = timedelta(minutes=5)
BAD_LINK = "That is not a Teams, Google Meet, Zoom or Jitsi meeting link."


def parse_local(when: str, tz_offset: str) -> datetime | None:
    """A datetime-local value ("2026-12-09T10:30") in the browser's time zone, as UTC. `tz_offset` is the
    browser's getTimezoneOffset() (minutes behind UTC); without a sane one, the server's zone is used."""
    try:
        naive = datetime.strptime((when or "").strip(), "%Y-%m-%dT%H:%M")
    except ValueError:
        return None
    try:
        minutes = int(tz_offset)
    except (TypeError, ValueError):
        minutes = None
    if minutes is not None and -MAX_OFFSET_MIN <= minutes <= MAX_OFFSET_MIN:
        return naive.replace(tzinfo=timezone(timedelta(minutes=-minutes))).astimezone(timezone.utc)
    return naive.astimezone().astimezone(timezone.utc)


def plan_fields(title: str, when: str, tz_offset: str, meeting_url: str, now: datetime) -> dict | str:
    """The checked plan ({title, scheduled_at, meeting_url}), or what's wrong with it."""
    name = (title or "").strip()
    if not name:
        return "Give the meeting a title."
    if len(name) > MAX_TITLE:
        return f"Keep the title under {MAX_TITLE} characters."
    at = parse_local(when, tz_offset)
    if at is None:
        return "Pick a date and time."
    if at < now - PAST_SLACK:
        return "That time has already passed."
    if at > now + PLAN_HORIZON:
        return "Pick a time within the next year."
    link = clean_meeting_url(meeting_url or "")
    if link is None:
        return BAD_LINK
    return {"title": name, "scheduled_at": at.isoformat(), "meeting_url": link}


class TranscriptSearch:
    """Search the person's own transcripts, the colleagues' meetings they may read, and (for managers who
    ask) the team's."""

    def __init__(self, accounts: Accounts, access: MeetingAccess) -> None:
        self.accounts, self.access = accounts, access

    def recorded_by(self, user):
        def label(row: dict) -> str:
            owner = row.get("user_id")
            if owner in (None, user.engine_user_id):
                return ""
            colleague = self.accounts.users.by_engine_account(owner)
            return colleague.display_name if colleague else "a colleague"
        return label

    @staticmethod
    def _rows_for(engine: EngineClient, hits: list[dict], known: dict[int, dict]) -> dict[int, dict]:
        """The engine rows behind the hits: the known ones, plus up to a few fetched (the engine searched
        only that account's own transcripts, so these are its meetings)."""
        rows = dict(known)
        missing = [h.get("meeting_db_id") for h in hits if h.get("meeting_db_id") not in rows]
        for meeting_id in list(dict.fromkeys(missing))[:UNKNOWN_ROWS_FETCHED]:
            try:
                rows[int(meeting_id)] = engine.meeting(int(meeting_id))
            except (EngineError, TypeError, ValueError):
                continue
        return rows

    def own(self, request: Request, query: str, terms, user) -> tuple[list[MeetingResult], list[dict]]:
        engine = self.access.own(request)
        own_rows = self.access.rows_of(engine)
        hits = engine.search_transcripts(query, limit=OWN_HITS)
        rows = self._rows_for(engine, hits, {r["id"]: r for r in own_rows if r.get("id") is not None})
        return group_hits(hits, rows, terms, self.recorded_by(user)), own_rows

    def shared(self, own_rows: list[dict], query: str, terms, user) -> list[MeetingResult]:
        results = []
        for row in self.access.shared_with(own_rows, user)[:SHARED_MEETINGS_SEARCHED]:
            engine = self.accounts.engine_for_account(row.get("user_id")) if row.get("user_id") is not None else None
            if engine is None:
                continue
            try:     # the owner's key, limited to this one meeting the person may read
                hits = engine.search_transcripts(query, limit=HITS_PER_SHARED_MEETING, meeting_id=int(row["id"]))
            except (EngineError, KeyError, TypeError, ValueError):
                continue
            results += group_hits(hits, {int(row["id"]): row}, terms, self.recorded_by(user))
        return results

    def team(self, query: str, terms, user, seen: set[int]) -> list[MeetingResult]:
        results = []
        for colleague in self.accounts.users.all():
            if colleague.id == user.id or not colleague.active or not colleague.engine_key:
                continue
            try:
                engine = self.accounts.engine_for(colleague)
                hits = [h for h in engine.search_transcripts(query, limit=TEAM_HITS_PER_PERSON)
                        if h.get("meeting_db_id") not in seen]
                rows = self._rows_for(engine, hits, {})
            except EngineError:
                continue
            hits = [h for h in hits if not self.access.privacy.hides(       # never another person's private meeting
                user, h.get("meeting_db_id"), colleague.engine_user_id, rows.get(h.get("meeting_db_id")))]
            results += group_hits(hits, rows, terms, self.recorded_by(user))
        return results


def _find(searcher: TranscriptSearch, request: Request, query: str, team: bool) -> tuple[list[MeetingResult], str]:
    """The search's results (one per meeting) and, when the engine can't be reached, what went wrong."""
    user, terms = current_user(request), query_terms(query)
    try:
        results, own_rows = searcher.own(request, query, terms, user)
    except EngineError as error:
        return [], str(error)
    results = [*results, *searcher.shared(own_rows, query, terms, user)]
    if team:
        results = [*results, *searcher.team(query, terms, user, {r.meeting_id for r in results})]
    return list({r.meeting_id: r for r in results}.values()), ""


def _search_router(router: APIRouter, page: Pages, searcher: TranscriptSearch, service: DialoService) -> None:
    def team_scope(request: Request, scope: str) -> bool:
        return scope == "team" and current_user(request).can("team.read")

    def search_page(request: Request, query: str, team: bool, results: list, problem: str = "", **more):
        used = moments_of(results)
        return page(request, "transcript_search.html", q=query, team=team, can_team=current_user(request).can("team.read"),
                    results=results, problem=problem, search_answer=True, moments=len(used), **more)

    @router.get("/search", response_class=HTMLResponse)
    def search(request: Request, q: str = "", scope: str = ""):
        query = q.strip()[:SEARCH_QUERY_CAP]
        team = team_scope(request, scope)
        if not query:
            return search_page(request, query, team, [])
        results, problem = _find(searcher, request, query, team)
        return search_page(request, query, team, results, problem)

    @router.post("/search/answer")
    def answer_from_moments(request: Request, q: str = Form(""), scope: str = Form("")):
        """Answer the search from its top moments. The moments come from a fresh search for this person (never from
        the browser), so they can only be from meetings this person may read. The page's script asks for the
        answer alone (X-Requested-With: fetch); a plain form post gets the results page back with the answer in it."""
        in_place = request.headers.get("x-requested-with") == "fetch"
        query, team = q.strip()[:SEARCH_QUERY_CAP], team_scope(request, scope)

        def refuse(text: str, status: int):
            if in_place:
                return PlainTextResponse(text, status_code=status)
            return search_page(request, query, team, results, text)

        results: list = []
        if not query:
            return refuse("Type words to search for first.", 400)
        results, problem = _find(searcher, request, query, team)
        if problem:
            return refuse(problem, 502)
        moments = moments_of(results)
        try:
            with ASK_GATE.turn(current_user(request).id):
                found = ask_moments(service.ask_llm, query, moments)
        except (RuntimeError, ValueError) as error:
            log.warning("Dialo AI on search moments failed: %s", error)
            busy = str(error) == ASK_BUSY
            return refuse(ASK_BUSY if busy else ASK_FAILED, 429 if busy else 502)
        if in_place:
            return page.templates.TemplateResponse(request, "_search_answer.html", {"found": found, "used": len(moments)})
        return search_page(request, query, team, results, found=found, used=len(moments))


def _notes_router(router: APIRouter, access: MeetingAccess, notes: NotesStore) -> None:
    @router.post("/meetings/{meeting_id}/notes")
    def save_note(request: Request, meeting_id: int, body: str = Form("")):
        """Save your note. The page's autosave asks for JSON (Accept: application/json); the plain form gets the
        meeting page back with a banner."""
        wants_json = "application/json" in request.headers.get("accept", "")
        try:
            access(request, meeting_id)                   # you may only keep notes on meetings you may read
        except EngineError as error:
            problem = NOT_FOUND if error.refused else str(error)
            if wants_json:
                return JSONResponse({"error": problem}, status_code=404 if error.refused else 502,
                                    headers={"Cache-Control": "no-store"})
            return go("/", error=problem)
        if wants_json and len(clean_note(body)) > MAX_NOTE:     # autosave never cuts a note short behind your back
            return JSONResponse({"error": f"Notes can be up to {MAX_NOTE:,} characters. Shorten it to save."},
                                status_code=413, headers={"Cache-Control": "no-store"})
        saved = notes.save(meeting_id, current_user(request).id, body)
        if wants_json:
            return JSONResponse({"saved": saved is not None,
                                 "updated_at": saved.updated_at.isoformat() if saved and saved.updated_at else None},
                                headers={"Cache-Control": "no-store"})
        return go(f"/meetings/{meeting_id}", message="Your note is saved." if saved else "Your note is cleared.",
                  anchor="#my-note")


def _acted_on(request: Request, access: MeetingAccess, meeting_id: int):
    """(engine, row) for the owner or an admin, or an error redirect."""
    try:
        return access(request, meeting_id, write=True), None
    except EngineError as error:
        return None, go("/", error=NOT_FOUND if error.refused else str(error))


def _plan_routes(router: APIRouter, settings: Settings, page: Pages, access: MeetingAccess) -> None:
    @router.get("/plan", response_class=HTMLResponse)
    def plan_form(request: Request):
        return page(request, "plan_meeting.html", plan=None, bot_name=settings.bot_name)

    @router.post("/plan")
    def plan(request: Request, title: str = Form(""), when: str = Form(""), tz_offset: str = Form(""),
             meeting_url: str = Form("")):
        fields = plan_fields(title, when, tz_offset, meeting_url, datetime.now(timezone.utc))
        if isinstance(fields, str):
            return go("/plan", error=fields)
        try:
            access.own(request).plan_meeting(**fields)
        except EngineError as error:
            return go("/plan", error=str(error))
        return go("/", message=f"Planned. {settings.bot_name} joins it when it starts.")


def _plan_edit_routes(router: APIRouter, settings: Settings, page: Pages, access: MeetingAccess) -> None:
    @router.get("/meetings/{meeting_id}/plan", response_class=HTMLResponse)
    def edit_form(request: Request, meeting_id: int):
        found, refused = _acted_on(request, access, meeting_id)
        if refused:
            return refused
        _engine, row = found
        if not extras.is_manual_plan(row):
            return go("/", error="Only a meeting you planned here can be edited here.")
        return page(request, "plan_meeting.html", bot_name=settings.bot_name,
                    plan={"id": meeting_id, "title": meeting_ref(row).title or "", "at": meeting_time(row),
                          "meeting_url": extras.meeting_link(row) or ""})

    @router.post("/meetings/{meeting_id}/plan")
    def edit(request: Request, meeting_id: int, title: str = Form(""), when: str = Form(""),
             tz_offset: str = Form(""), meeting_url: str = Form("")):
        found, refused = _acted_on(request, access, meeting_id)
        if refused:
            return refused
        engine, row = found
        if not extras.is_manual_plan(row):
            return go("/", error="Only a meeting you planned here can be edited here.")
        fields = plan_fields(title, when, tz_offset, meeting_url, datetime.now(timezone.utc))
        if isinstance(fields, str):
            return go(f"/meetings/{meeting_id}/plan", error=fields)
        try:
            engine.update_plan(meeting_id, **fields)
        except EngineError as error:
            return go(f"/meetings/{meeting_id}/plan", error=str(error))
        return go("/", message="The plan is updated.")


def _cancel_route(router: APIRouter, access: MeetingAccess) -> None:
    @router.post("/meetings/{meeting_id}/plan/cancel")
    def cancel(request: Request, meeting_id: int):
        found, refused = _acted_on(request, access, meeting_id)
        if refused:
            return refused
        engine, row = found
        if not extras.is_planned(row):
            return go("/", error="Only a meeting that hasn't started can be cancelled.")
        if not extras.is_manual_plan(row):
            return go("/", error="This meeting comes from your calendar: switch it off under Coming up, "
                                 "or decline it in Outlook.")
        try:
            engine.delete_meeting(meeting_id)
        except EngineError as error:
            return go("/", error=str(error))
        return go("/", message="The planned meeting is cancelled.")


def _send_refused(error: EngineError, engine, link: str, settings: Settings, request: Request, resender: Resender,
                  back: str):
    """A refused send: an earlier run for that meeting is already there (go to it) or stuck (clear it, resend)."""
    outcome = (after_conflict(engine, link, settings.bot_name, current_user(request).id, resender, back=back)
               if error.status == 409 else None)
    if outcome is None:
        return go(back, error=str(error))
    return go(outcome.path, message=outcome.message, error=outcome.error)


def _send_routes(router: APIRouter, settings: Settings, page: Pages, access: MeetingAccess,
                 resender: Resender | None = None) -> None:
    resender = resender or bell_resender(settings.data_dir)      # the app passes its one shared Resender

    def ask_first(request: Request, row: dict, link: str, action: str, back: str):
        """The "a colleague's notetaker is already in this meeting" page, or None when nobody else's is. The new
        notetaker goes from the meeting owner's account, so that account's own runs aren't a colleague's."""
        viewer = current_user(request)
        owner = row.get("user_id")
        sender = (access.accounts.users.by_engine_account(owner) if isinstance(owner, int) else None) or viewer
        colleague = ask_before_sending(access.accounts, access.service.store, sender, viewer, link, access.can_read)
        if colleague is None:
            return None
        return page(request, "join_confirm.html", colleague=colleague, bot_name=settings.bot_name, action=action,
                    back=back, fields={})

    @router.post("/meetings/{meeting_id}/send-now")
    def send_now(request: Request, meeting_id: int, anyway: str = Form("")):
        found, refused = _acted_on(request, access, meeting_id)
        if refused:
            return refused
        engine, row = found
        link = clean_meeting_url(extras.meeting_link(row) or "")
        if not extras.is_planned(row) or link is None:
            return go("/", error="Only a planned meeting with a Teams, Google Meet, Zoom or Jitsi link can be sent now.")
        asked = None if anyway == "1" else ask_first(request, row, link, f"/meetings/{meeting_id}/send-now", "/")
        if asked is not None:
            return asked
        try:
            engine.send_bot(link, settings.bot_name)
        except EngineError as error:
            return _send_refused(error, engine, link, settings, request, resender, "/")
        return go("/", message=f"{settings.bot_name} is on its way. Admit it from the lobby.")

    @router.post("/meetings/{meeting_id}/send-again")
    def send_again(request: Request, meeting_id: int, anyway: str = Form("")):
        found, refused = _acted_on(request, access, meeting_id)
        if refused:
            return refused
        engine, row = found
        link = clean_meeting_url(extras.meeting_link(row) or "")
        if link is None or not extras.can_send_again(row, datetime.now(timezone.utc)):
            return go(f"/meetings/{meeting_id}", error="This meeting can't be sent again: the notetaker only goes back "
                                                       "to a meeting it couldn't record, within three hours.")
        back = f"/meetings/{meeting_id}"
        asked = None if anyway == "1" else ask_first(request, row, link, f"{back}/send-again", back)
        if asked is not None:
            return asked
        try:
            engine.send_bot(link, settings.bot_name)
        except EngineError as error:
            return _send_refused(error, engine, link, settings, request, resender, f"/meetings/{meeting_id}")
        return go(f"/meetings/{meeting_id}", message=f"{settings.bot_name} is going back in. Admit it from the lobby.")


def meeting_extras_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                          access: MeetingAccess, *, resender: Resender | None = None) -> APIRouter:
    router = APIRouter()
    notes = NotesStore(settings.data_dir / "dialo.db")
    _search_router(router, page, TranscriptSearch(accounts, access), service)
    _notes_router(router, access, notes)
    _plan_routes(router, settings, page, access)
    _plan_edit_routes(router, settings, page, access)
    _cancel_route(router, access)
    _send_routes(router, settings, page, access, resender)
    return router
