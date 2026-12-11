"""Quick ask: one question across every meeting the person may see, answered in the background.

The answer reads the reports and transcript moments that match the question (ask_retrieval) and says how many
meetings that was. The question waits its turn in Dialo AI's line (ask_queue) and is answered on a thread of its own,
so no web worker waits on Claude: when the answer comes quickly the page shows it at once; otherwise the page shows
the question and its place in the line, and its script (static/ask-queue.js) reloads the page when the answer is in.
The answer is kept with the question, so it is there even if the person left the page; a failed answer is reported
once, on the next visit. GET /ai/queue tells any page where the person's question is, for the pages that wait.
"""
from __future__ import annotations

import asyncio
import logging
import threading

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from dialo_intel.ask import ask_retrieved, clean_question, meeting_labels, upgrade_stored
from dialo_intel.ask_queue import AskBusy, capacity_for
from dialo_intel.ask_retrieval import MAX_REPORTS, Retrieved, Retriever
from dialo_intel.skills_store import SkillStore
from dialo_intel.web_common import Pages, current_user, go
from dialo_intel.web_meeting_tools import ASK_BUSY, ASK_FAILED, ASK_GATE, visible_analyses
from dialo_intel.web_skills import expand_question

log = logging.getLogger("dialo.ask")
ANSWER_WAIT_S = 8.0               # a question answered within this shows on the page it was asked from
ASK_YOURS = "Dialo is still answering your last question. Wait for it, then ask again."
NO_STORE = {"Cache-Control": "no-store"}


def place_text(place: tuple[bool, int] | None) -> str:
    """Where a question is, in words: being answered, next, or how many are ahead of it."""
    if place is None:
        return ""
    running, ahead = place
    if running:
        return "Dialo is reading your meetings…"
    if ahead == 0:
        return "In line for Dialo AI. You're next."
    return f"In line for Dialo AI. {ahead} question{'' if ahead == 1 else 's'} ahead of yours."


class Failures:
    """What went wrong with each person's last background answer, until they have been told."""

    def __init__(self) -> None:
        self._found: dict[int, str] = {}
        self._lock = threading.Lock()

    def note(self, user_id: int, message: str) -> None:
        with self._lock:
            self._found = {**self._found, user_id: message}

    def take(self, user_id: int) -> str:
        with self._lock:
            message = self._found.get(user_id, "")
            self._found = {k: v for k, v in self._found.items() if k != user_id}
            return message


def ask_router(service, accounts, settings, page: Pages, access) -> APIRouter:
    router = APIRouter()
    skills = SkillStore(settings.data_dir / "dialo.db")
    retriever = Retriever(service, accounts, settings, access)
    failures = Failures()
    ASK_GATE.set_at_once(capacity_for(service))         # the API back end answers more at once than the CLI

    def answer_and_keep(user_id: int, asked: str, found: Retrieved) -> None:
        answer = ask_retrieved(service.ask_llm, asked, list(found.reports), list(found.moments))
        cited = [c.meeting_id for c in answer.citations]
        service.store.save_question(user_id, "all", asked, {**answer.model_dump(), "meeting_ids": cited,
                                                            "cites": sorted({i for i in cited if i}),
                                                            "scope": found.scope()})

    def settled(user_id: int, future) -> None:
        error = future.exception()
        if error is not None:                 # the class only: an error's words may quote the question or the answer
            log.warning("Dialo AI across meetings failed: %s", error.__class__.__name__)
            failures.note(user_id, ASK_BUSY if isinstance(error, AskBusy) else ASK_FAILED)

    def prepare(request: Request, user, typed: str) -> tuple[str, Retrieved]:
        """(the question Claude answers, what it reads). A skill ('/deal-risk Acme') becomes the skill's prompt; the
        meetings are found by the person's own words first, then the prompt's."""
        asked = expand_question(skills, user, typed)[:500]
        return asked, retriever.for_question(request, typed, context=asked if asked != typed else "")

    def pending_of(user_id: int) -> dict | None:
        ticket = ASK_GATE.ticket_of(user_id)
        if ticket is None or ticket.kind != "ask":
            return None
        return {"question": ticket.label, "status": place_text(ASK_GATE.place(user_id))}

    @router.get("/ask", response_class=HTMLResponse)
    def ask_page(request: Request):
        user = current_user(request)
        seen = visible_analyses(service, access, request)
        labels = meeting_labels(seen)            # answers saved before meetings were named get their names now
        history = [{**q, "answer": upgrade_stored(q["answer"], labels)}
                   for q in service.store.questions(user.id, "all", limit=10)]
        failed = failures.take(user.id)
        return page(request, "ask.html", history=history, meeting_count=len(seen), pending=pending_of(user.id),
                    max_reports=MAX_REPORTS, **({"error": failed} if failed else {}))

    @router.get("/ask/pending")
    def ask_pending(request: Request):
        place = ASK_GATE.place(current_user(request).id) if pending_of(current_user(request).id) else None
        return JSONResponse({"pending": place is not None, "running": bool(place and place[0]),
                             "ahead": place[1] if place else 0, "status": place_text(place)}, headers=NO_STORE)

    @router.get("/ai/queue")
    def queue_place(request: Request):
        place = ASK_GATE.place(current_user(request).id)
        return JSONResponse({"waiting": bool(place and not place[0]), "running": bool(place and place[0]),
                             "ahead": place[1] if place else 0, "status": place_text(place)}, headers=NO_STORE)

    @router.post("/ask")
    async def ask_everything(request: Request, question: str = Form("")):
        user, typed = current_user(request), clean_question(question)
        if typed is None:
            return go("/ask", error="Type a question first.")
        if ASK_GATE.ticket_of(user.id) is not None:
            return go("/ask", error=ASK_YOURS)
        asked, found = await run_in_threadpool(prepare, request, user, typed)
        try:
            _ticket, future = ASK_GATE.submit(user.id, lambda: answer_and_keep(user.id, asked, found), kind="ask",
                                              label=asked)
        except AskBusy:
            return go("/ask", error=ASK_YOURS if ASK_GATE.ticket_of(user.id) else ASK_BUSY)
        future.add_done_callback(lambda done: settled(user.id, done))
        place = ASK_GATE.place(user.id)
        if place is None or place[0]:            # being answered (or done already): it may well be quick
            try:
                await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(future)), ANSWER_WAIT_S)
            except Exception:                    # noqa: BLE001 - too slow, or failed: the page says which
                pass
        failed = failures.take(user.id) if future.done() else ""
        return go("/ask", error=failed) if failed else go("/ask")

    return router
