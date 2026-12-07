"""A meeting's tools: rename, delete, transcript downloads, and Ask AI (one meeting, or all you can see).

Reading tools (downloads, Ask AI) work for anyone who may open the meeting. Changing tools (rename,
delete) need the meeting's owner or an admin, like the other actions.
"""
from __future__ import annotations

import logging
import threading
from contextlib import contextmanager

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, Response

from dialo_intel.accounts import Accounts
from dialo_intel.ask import ask_across, ask_meeting, citation_number, clean_question
from dialo_intel.engine_client import EngineError, meeting_ref
from dialo_intel.service import DialoService, is_settled
from dialo_intel.transcript_export import FORMATS, export
from dialo_intel.web_common import Pages, current_user, go
from dialo_intel.web_meetings import NOT_FOUND, MeetingAccess

log = logging.getLogger("dialo.web")
MAX_TITLE = 200
ASK_FAILED = "Claude couldn't answer just now. Try again in a minute."
ASK_BUSY = "Claude is answering other questions right now. Try again in a moment."
ASK_AT_ONCE = 2                    # Ask AI holds a worker thread per question: never let them pile up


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


def visible_analyses(service: DialoService, access: MeetingAccess, request: Request) -> list:
    """Every meeting report this person may read: the team's for managers and admins, else their own
    plus the colleagues' recordings of meetings they were in."""
    user = current_user(request)
    if user.can("team.read"):
        return service.store.all()
    own = service.store.all(owner_id=user.engine_user_id)
    try:
        rows = access.own(request).meetings(limit=200)
    except EngineError:
        rows = []
    shared_ids = [r["id"] for r in access.shared_with(rows, user)]
    shared = list(service.store.get_many(shared_ids).values())
    return sorted(own + shared, key=lambda s: s.analyzed_at, reverse=True)


def meeting_tools_router(service: DialoService, accounts: Accounts, page: Pages, access: MeetingAccess) -> APIRouter:
    router = APIRouter()
    gate = AskGate()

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
        accounts.users.log(current_user(request).email, "deleted meeting", str(meeting_id), ref.title or ref.native_id)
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
            _source, lines = service.transcript(engine, meeting_id, settled=is_settled(row))
            with gate.turn(current_user(request).id):
                answer = ask_meeting(service.ask_llm, asked, meeting_ref(row), lines)
        except EngineError as error:
            return go(here, error=NOT_FOUND if error.refused else str(error), anchor="#ask")
        except (RuntimeError, ValueError) as error:
            log.warning("Ask AI on meeting %s failed: %s", meeting_id, error)
            return go(here, error=ASK_BUSY if str(error) == ASK_BUSY else ASK_FAILED, anchor="#ask")
        service.store.save_question(current_user(request).id, f"meeting:{meeting_id}", asked, answer.model_dump())
        return go(here, anchor="#ask")

    @router.get("/ask", response_class=HTMLResponse)
    def ask_page(request: Request):
        user = current_user(request)
        return page(request, "ask.html", history=service.store.questions(user.id, "all", limit=10),
                    meeting_count=len(visible_analyses(service, access, request)))

    @router.post("/ask")
    def ask_everything(request: Request, question: str = Form("")):
        asked = clean_question(question)
        if asked is None:
            return go("/ask", error="Type a question first.")
        try:
            with gate.turn(current_user(request).id):
                answer, links = ask_across(service.ask_llm, asked, visible_analyses(service, access, request))
        except (RuntimeError, ValueError) as error:
            log.warning("Ask AI across meetings failed: %s", error)
            return go("/ask", error=ASK_BUSY if str(error) == ASK_BUSY else ASK_FAILED)
        cited = [links.get(n) for n in (citation_number(c.where) for c in answer.citations)]
        service.store.save_question(current_user(request).id, "all", asked,
                                    {**answer.model_dump(), "meeting_ids": cited, "cites": sorted({i for i in cited if i})})
        return go("/ask")

    return router

