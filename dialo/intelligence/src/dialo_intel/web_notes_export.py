"""Export a meeting's notes: a Markdown file, and a print-friendly page (print it, or save it as PDF from the
browser). Anyone who may open the meeting may export its notes; each export is on the audit log."""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import Response

from dialo_intel import audit_log
from dialo_intel.engine_client import EngineError
from dialo_intel.notes_export import build_export, to_markdown
from dialo_intel.user_tz import request_zone
from dialo_intel.web_common import Pages, current_user
from dialo_intel.web_meetings import NOT_FOUND
from dialo_intel.web_notes_edit import NO_NOTES, NotesEdits

EXPORTED_NOTES = "exported the notes"


def notes_export_router(edits: NotesEdits, page: Pages) -> APIRouter:
    router = APIRouter()
    service = edits.service

    def export_of(request: Request, meeting_id: int, fmt: str):
        """(the notes to export, None) or (None, the error response)."""
        try:
            edits.access(request, meeting_id)
        except EngineError as error:
            return None, Response(NOT_FOUND if error.refused else str(error), status_code=404 if error.refused else 502)
        stored = service.store.get(meeting_id)
        if stored is None:
            return None, Response(NO_NOTES, status_code=404)
        audit_log.record(edits.accounts.users, current_user(request), EXPORTED_NOTES, meeting_id, detail=fmt)
        return build_export(stored, edits.overlay.get(meeting_id), edits.followups.done_keys,
                            request_zone(request)), None

    @router.get("/meetings/{meeting_id}/notes.md")
    def markdown(request: Request, meeting_id: int):
        notes, problem = export_of(request, meeting_id, "md")
        if problem is not None:
            return problem
        return Response(to_markdown(notes), media_type="text/markdown; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="dialo-notes-{meeting_id}.md"'})

    @router.get("/meetings/{meeting_id}/notes/print")
    def printable(request: Request, meeting_id: int):
        notes, problem = export_of(request, meeting_id, "print")
        if problem is not None:
            return problem
        return page(request, "notes_print.html", notes=notes, meeting_id=meeting_id)

    return router
