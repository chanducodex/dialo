"""A meeting's tools: rename, delete, transcript downloads, and Dialo AI (one meeting, or all you can see).

Reading tools (downloads, Dialo AI) work for anyone who may open the meeting. Changing tools (rename,
delete) need the meeting's owner or an admin, like the other actions.
"""
from __future__ import annotations

import logging
import threading
from contextlib import contextmanager

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, Response

from dialo_intel.comments_store import CommentStore
from dialo_intel.notes_store import NotesStore
from dialo_intel.notifications_store import NotificationStore
from dialo_intel.stats_store import StatsStore
from dialo_intel.accounts import Accounts
from dialo_intel.ask import (ask_across, ask_meeting, citation_number, clean_question, meeting_labels,
                             upgrade_stored)
from dialo_intel.engine_client import EngineError, meeting_ref
from dialo_intel.service import DialoService, is_settled
from dialo_intel.transcript_export import FORMATS, export
from dialo_intel.web_common import Pages, current_user, go
from dialo_intel.web_meetings import NOT_FOUND, MeetingAccess
from dialo_intel.web_skills import expand_question

log = logging.getLogger("dialo.web")
MAX_TITLE = 200
ASK_FAILED = "Claude couldn't answer just now. Try again in a minute."
ASK_BUSY = "Claude is answering other questions right now. Try again in a moment."
ASK_AT_ONCE = 2                    # Dialo AI holds a worker thread per question: never let them pile up


class AskGate:
    """One question per person at a time, and only a few at once overall; a busy gate fails fast."""

    def __init__(self, at_once: int = ASK_AT_ONCE) -> None:
        self._slots = threading.BoundedSemaphore(at_once)
        self._asking: set[int] = set()
        self._lock = threading.Lock()

    @contextmanager
    def turn(self, user_id: int):
        with self._lock:
            if user_id in self._asking or not self._slots.acquire(blocking=False):
                raise RuntimeError(ASK_BUSY)
            self._asking.add(user_id)
        try:
            yield
        finally:
            with self._lock:
                self._asking.discard(user_id)
            self._slots.release()


ASK_GATE = AskGate()               # shared by every page that asks Claude (meetings, accounts)


def visible_analyses(service: DialoService, access: MeetingAccess, request: Request) -> list:
    """Every meeting report this person may read: the team's for managers and admins (minus other people's
    private meetings they weren't part of), else their own plus the colleagues' recordings of meetings they
    were in."""
    user = current_user(request)
    if user.can("team.read"):
        return access.privacy.analyses(user, service.store.all())
    own = service.store.all(owner_id=user.engine_user_id)
    try:
        rows = access.rows_of(access.own(request))
    except EngineError:
        rows = []
    shared_ids = [r["id"] for r in access.shared_with(rows, user)]
    shared = list(service.store.get_many(shared_ids).values())
    return sorted(own + shared, key=lambda s: s.analyzed_at, reverse=True)


def meeting_forgetters(access: MeetingAccess) -> tuple:
    """What deleting a meeting clears besides the service's analysis, grants and the private flag: comments,
    notifications, everyone's personal notes and the talk stats (with speakers' names). Parts built elsewhere add
    their own to `service.forget_listeners` (live notes stop their loop and drop their quotes, people and
    companies). A new store that keeps anything about a meeting belongs in one of the two."""
    data = access.accounts.settings.data_dir / "dialo.db"
    return (CommentStore(data).forget_meeting, NotificationStore(data).forget_meeting,
            NotesStore(data).forget_meeting, StatsStore(data).forget)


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
            engine, row = access(request, meeting_id, write=True)
            ref = meeting_ref(row)
            engine.delete_meeting(meeting_id)
        except EngineError as error:
            if error.status == 409:
                return go(here, error="Stop the notetaker before deleting a meeting that's still going.")
            return go(here, error=NOT_FOUND if error.refused else str(error))
        service.forget(meeting_id)
        access.grants.forget_meeting(meeting_id)        # its colleague grants, share links and clip files end with it
        access.private.forget(meeting_id)
        left = forget_everywhere(meeting_id, (*forgetters, *getattr(service, "forget_listeners", ())))
        accounts.users.log(current_user(request).email, "deleted meeting", str(meeting_id), ref.title or ref.native_id)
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
            log.warning("Dialo AI on meeting %s failed: %s", meeting_id, error)
            return go(here, error=ASK_BUSY if str(error) == ASK_BUSY else ASK_FAILED, anchor="#ask")
        service.store.save_question(current_user(request).id, f"meeting:{meeting_id}", asked, answer.model_dump())
        return go(here, anchor="#ask")

    @router.get("/ask", response_class=HTMLResponse)
    def ask_page(request: Request):
        user = current_user(request)
        seen = visible_analyses(service, access, request)
        labels = meeting_labels(seen)            # answers saved before meetings were named get their names now
        history = [{**q, "answer": upgrade_stored(q["answer"], labels)} for q in service.store.questions(user.id, "all", limit=10)]
        return page(request, "ask.html", history=history, meeting_count=len(seen))

    @router.post("/ask")
    def ask_everything(request: Request, question: str = Form("")):
        asked = clean_question(question)
        if asked is None:
            return go("/ask", error="Type a question first.")
        if skills is not None:
            asked = expand_question(skills, current_user(request), asked)[:500]
        try:
            with gate.turn(current_user(request).id):
                answer, links = ask_across(service.ask_llm, asked, visible_analyses(service, access, request))
        except (RuntimeError, ValueError) as error:
            log.warning("Dialo AI across meetings failed: %s", error)
            return go("/ask", error=ASK_BUSY if str(error) == ASK_BUSY else ASK_FAILED)
        cited = [links.get(n) for n in (citation_number(c.where) for c in answer.citations)]
        service.store.save_question(current_user(request).id, "all", asked,
                                    {**answer.model_dump(), "meeting_ids": cited, "cites": sorted({i for i in cited if i})})
        return go("/ask")

    return router

