"""Enhance my notes: 'Improve with Dialo AI' on a person's own private notes, and their earlier versions.

Notes are private, so both routes work only on the signed-in person's own note, on a meeting they may open. The
page's Improve button sends the text in the box with it (so nothing typed is lost), Dialo saves that first, then
puts Dialo AI's version in its place and keeps the person's text as an earlier version. One Claude call per person
at a time (the shared Dialo AI gate).
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Form, Request

from dialo_intel.ask_queue import ASK_BUSY
from dialo_intel.config import Settings
from dialo_intel.engine_client import EngineError, meeting_ref
from dialo_intel.log_redact import describe_error
from dialo_intel.notes_enhance import FROM_CALL, enhance_notes
from dialo_intel.notes_store import MAX_NOTE, NotesStore, clean_note
from dialo_intel.service import is_settled
from dialo_intel.web_common import Pages, current_user, go
from dialo_intel.web_meeting_tools import ASK_GATE
from dialo_intel.web_meetings import NOT_FOUND
from dialo_intel.web_notes_edit import NotesEdits

log = logging.getLogger("dialo.web")
MY_NOTE = "#my-note"
NO_NOTE = "Write some notes first: Dialo AI improves your own notes with what was said in the call."
NO_TRANSCRIPT = "This meeting has no transcript yet, so there is nothing to improve your notes with."
FAILED = "Dialo AI couldn't improve your notes just now. Your notes are unchanged: try again in a minute."
IMPROVED = (f"Dialo AI improved your notes. Lines ending {FROM_CALL} came from the transcript; your own version is "
            "under Earlier versions.")


def _improve_route(router: APIRouter, edits: NotesEdits, notes: NotesStore) -> None:
    service = edits.service

    @router.post("/meetings/{meeting_id}/notes/enhance")
    def improve(request: Request, meeting_id: int, body: str | None = Form(None)):
        here, user = f"/meetings/{meeting_id}", current_user(request)
        try:
            engine, row = edits.access(request, meeting_id)           # your own notes, on a meeting you may read
            _source, lines = service.transcript(engine, meeting_id, settled=is_settled(row))
        except EngineError as error:
            return go(here, error=NOT_FOUND if error.refused else str(error))
        if body is not None:
            if len(clean_note(body)) > MAX_NOTE:
                return go(here, error=f"Notes can be up to {MAX_NOTE:,} characters. Shorten them first.",
                          anchor=MY_NOTE)
            notes.save(meeting_id, user.id, body)
        note = notes.get(meeting_id, user.id)
        if note is None:
            return go(here, error=NO_NOTE, anchor=MY_NOTE)
        if not lines:
            return go(here, error=NO_TRANSCRIPT, anchor=MY_NOTE)
        try:
            with ASK_GATE.turn(user.id):
                better = enhance_notes(service.ask_llm, note.body, meeting_ref(row).title or "Meeting", lines)
        except (RuntimeError, ValueError) as error:
            log.warning("Enhance my notes on meeting %s failed: %s", meeting_id, describe_error(error))
            return go(here, error=ASK_BUSY if str(error) == ASK_BUSY else FAILED, anchor=MY_NOTE)
        notes.replace(meeting_id, user.id, better, "before-ai")
        return go(here, message=IMPROVED, anchor=MY_NOTE)


def _restore_route(router: APIRouter, edits: NotesEdits, notes: NotesStore) -> None:
    @router.post("/meetings/{meeting_id}/notes/versions/{version_id}/restore")
    def restore(request: Request, meeting_id: int, version_id: int):
        here, user = f"/meetings/{meeting_id}", current_user(request)
        try:
            edits.access(request, meeting_id)
        except EngineError as error:
            return go(here, error=NOT_FOUND if error.refused else str(error))
        version = notes.version(meeting_id, user.id, version_id)
        if version is None:
            return go(here, error="That version of your notes doesn't exist.", anchor=MY_NOTE)
        notes.replace(meeting_id, user.id, version.body, "before-restore")
        return go(here, message="Restored. The notes it replaced are under Earlier versions.", anchor=MY_NOTE)


def notes_enhance_router(edits: NotesEdits, settings: Settings, page: Pages) -> APIRouter:
    router = APIRouter()
    notes = NotesStore(settings.data_dir / "dialo.db")
    _improve_route(router, edits, notes)
    _restore_route(router, edits, notes)

    def versions(meeting_id, user) -> list:
        """The person's own earlier versions of their note (for the meeting page's My notes)."""
        return notes.versions(int(meeting_id), user.id) if user is not None else []

    page.templates.env.globals["note_versions"] = versions
    return router
