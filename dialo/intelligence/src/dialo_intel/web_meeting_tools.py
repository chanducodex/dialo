"""A meeting's tools: rename, delete, transcript downloads, and Dialo AI on one meeting (Quick ask is web_ask.py).

Reading tools (downloads, Dialo AI) work for anyone who may open the meeting. Changing tools (rename,
delete) need the meeting's owner or an admin, like the other actions.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Form, Request
from fastapi.responses import Response

from dialo_intel import audit_log
from dialo_intel.comments_store import CommentStore
from dialo_intel.followup_store import FollowUpStore
from dialo_intel.notes_overlay import edited_all
from dialo_intel.notes_overlay_store import NotesOverlayStore
from dialo_intel.notes_store import NotesStore
from dialo_intel.notifications_store import NotificationStore
from dialo_intel.stats_store import StatsStore
from dialo_intel.accounts import Accounts
from dialo_intel.ask import ask_meeting, clean_question
from dialo_intel.ask_queue import ASK_BUSY, AskQueue
from dialo_intel.engine_client import EngineError, meeting_ref
from dialo_intel.log_redact import describe_error
from dialo_intel.meeting_purge import MeetingTraces
from dialo_intel.retention import ON_HOLD, on_hold
from dialo_intel.service import DialoService, is_settled
from dialo_intel.transcript_export import FORMATS, export
from dialo_intel.web_common import Pages, current_user, go
from dialo_intel.web_meetings import NOT_FOUND, MeetingAccess
from dialo_intel.web_skills import expand_question

log = logging.getLogger("dialo.web")
MAX_TITLE = 200
ASK_FAILED = "Dialo AI couldn't answer just now. Try again in a minute."
AskGate = AskQueue                 # one question per person, a few at once, the rest wait in line (ask_queue.py)
ASK_GATE = AskQueue()              # shared by every page that asks Claude (meetings, accounts, chat, Quick ask)


def visible_analyses(service: DialoService, access: MeetingAccess, request: Request) -> list:
    """Every meeting report this person may read: the team's for managers and admins (minus other people's
    private meetings they weren't part of), else their own plus the colleagues' recordings of meetings they
    were in. Each with people's edits to its notes (notes_overlay)."""
    user = current_user(request)
    if user.can("team.read"):
        return edited_all(service, access.privacy.analyses(user, service.store.all()))
    own = service.store.all(owner_id=user.engine_user_id)
    try:
        rows = access.rows_of(access.own(request))
    except EngineError:
        rows = []
    shared_ids = [r["id"] for r in access.shared_with(rows, user)]
    shared = list(service.store.get_many(shared_ids).values())
    return edited_all(service, sorted(own + shared, key=lambda s: s.analyzed_at, reverse=True))


def meeting_forgetters(access: MeetingAccess) -> tuple:
    """What deleting a meeting clears besides the service's analysis, grants and the private flag: comments,
    notifications, everyone's personal notes, people's edits to the AI notes, the follow-up's sent mark and the talk
    stats (with speakers' names). Parts built elsewhere add their own to `service.forget_listeners` (live notes stop
    their loop and drop their quotes, people and companies). A new store that keeps anything about a meeting belongs
    in one of the two."""
    data = access.accounts.settings.data_dir / "dialo.db"
    return (CommentStore(data).forget_meeting, NotificationStore(data).forget_meeting,
            NotesStore(data).forget_meeting, NotesOverlayStore(data).forget_meeting,
            FollowUpStore(data).forget_meeting, StatsStore(data).forget,
            MeetingTraces.at(access.accounts.settings.data_dir).forget)   # chats, email subjects, planner, retention


def _cleared(forget, meeting_id: int) -> bool:
    try:
        forget(meeting_id)
        return True
    except Exception:                  # the engine's copy is already gone: clear every other store regardless
        log.exception("deleting meeting %s: %s failed", meeting_id, getattr(forget, "__qualname__", repr(forget)))
        return False


def forget_everywhere(meeting_id: int, forgetters) -> int:
    """Run every forget, even after one fails (each failure is logged). Returns how many failed."""
    return sum(not _cleared(forget, meeting_id) for forget in forgetters)


def forget_meeting_everywhere(service: DialoService, access: MeetingAccess, meeting_id: int, forgetters) -> int:
    """Everything Dialo keeps about a meeting the engine no longer has (the Delete button and the retention run).
    The traces made from its notes go first, while the notes are still there. Returns how many stores failed."""
    traces = MeetingTraces.at(access.accounts.settings.data_dir)
    made_from_notes = _cleared(lambda mid: traces.forget_first(mid, service.store.get(mid)), meeting_id)
    service.forget(meeting_id)
    access.grants.forget_meeting(meeting_id)        # its colleague grants, share links and clip files end with it
    access.private.forget(meeting_id)
    return int(not made_from_notes) + forget_everywhere(meeting_id, (*forgetters,
                                                                     *getattr(service, "forget_listeners", ())))


def meeting_tools_router(service: DialoService, accounts: Accounts, page: Pages, access: MeetingAccess,
                         skills=None) -> APIRouter:
    router = APIRouter()
    gate = ASK_GATE
    forgetters = meeting_forgetters(access)          # opened once, not a new database connection per delete

    @router.post("/meetings/{meeting_id}/rename")
    def rename(request: Request, meeting_id: int, title: str = Form("")):
        here, name = f"/meetings/{meeting_id}", " ".join(title.split())[:MAX_TITLE]
        if not name:
            return go(here, error="Give the meeting a name.")
        try:
            engine, _row = access(request, meeting_id, write=True)
            engine.rename(meeting_id, name)
        except EngineError as error:
            return go(here, error=NOT_FOUND if error.refused else str(error))
        return go(here, message="Renamed.")

    @router.post("/meetings/{meeting_id}/delete")
    def delete(request: Request, meeting_id: int, confirm: str = Form("")):
        here = f"/meetings/{meeting_id}"
        if confirm.strip().lower() != "delete":
            return go(here, error='Type "delete" to confirm. This removes the recording and transcript for good.')
        if service.is_busy(meeting_id):
            return go(here, error="Dialo is analysing this meeting. Delete it when the analysis is done.")
        try:
            engine, _row = access(request, meeting_id, write=True)
            if on_hold(access.accounts.settings.data_dir, meeting_id, _row):
                return go(here, error=ON_HOLD)
            engine.delete_meeting(meeting_id)
        except EngineError as error:
            if error.status == 409:
                return go(here, error="Stop the notetaker before deleting a meeting that's still going.")
            return go(here, error=NOT_FOUND if error.refused else str(error))
        left = forget_meeting_everywhere(service, access, meeting_id, forgetters)
        audit_log.record(accounts.users, current_user(request), "deleted meeting", meeting_id)     # never its title
        if left:
            return go("/", error="The meeting, its recording and its transcript are deleted, but some of Dialo's notes "
                                 "on it couldn't be cleared. Tell an admin: the server log says which.")
        return go("/", message="The meeting, its recording and its transcript are deleted.")

    @router.get("/meetings/{meeting_id}/transcript.{fmt}")
    def transcript_file(request: Request, meeting_id: int, fmt: str):
        if fmt not in FORMATS:
            return Response("Unknown format.", status_code=404)
        try:
            engine, row = access(request, meeting_id)
            source, lines = service.transcript(engine, meeting_id, settled=is_settled(row))
        except EngineError as error:
            return Response(NOT_FOUND if error.refused else str(error), status_code=404 if error.refused else 502)
        body = export(fmt, meeting_ref(row), lines, source)
        audit_log.record(accounts.users, current_user(request), audit_log.EXPORTED_TRANSCRIPT, meeting_id, detail=fmt)
        return Response(body, media_type=f"{FORMATS[fmt]}; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="dialo-meeting-{meeting_id}.{fmt}"'})

    @router.post("/meetings/{meeting_id}/ask")
    def ask_about_meeting(request: Request, meeting_id: int, question: str = Form("")):
        here, asked = f"/meetings/{meeting_id}", clean_question(question)
        if asked is None:
            return go(here, error="Type a question first.", anchor="#ask")
        try:
            engine, row = access(request, meeting_id)
            if skills is not None:          # "/deal-risk ..." runs that skill's prompt
                asked = expand_question(skills, current_user(request), asked,
                                        {"meeting": meeting_ref(row).title or "this meeting"})[:500]
            _source, lines = service.transcript(engine, meeting_id, settled=is_settled(row))
            with gate.turn(current_user(request).id):
                answer = ask_meeting(service.ask_llm, asked, meeting_ref(row), lines)
        except EngineError as error:
            return go(here, error=NOT_FOUND if error.refused else str(error), anchor="#ask")
        except (RuntimeError, ValueError) as error:
            log.warning("Dialo AI on meeting %s failed: %s", meeting_id, describe_error(error))
            return go(here, error=ASK_BUSY if str(error) == ASK_BUSY else ASK_FAILED, anchor="#ask")
        service.store.save_question(current_user(request).id, f"meeting:{meeting_id}", asked, answer.model_dump())
        return go(here, anchor="#ask")

    return router                        # Quick ask, across every meeting you can see, is web_ask.py

