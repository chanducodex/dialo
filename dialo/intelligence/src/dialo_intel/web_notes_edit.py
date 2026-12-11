"""Editable AI notes: the summary and the action items edited, removed, added and restored on the meeting page, and
one route that ticks an action item off wherever it is shown (meeting page, Home, the digest).

Edits change the notes for everyone who can read the meeting, so they need the meeting's owner or an admin, like the
other actions (MeetingAccess with write=True). Ticking an item off needs only read access, as on the Account page.
Claude's analysis stays as it was saved; the edits are an overlay (notes_overlay_store) with who made them and when.
web_notes.py puts this together with the follow-up draft, the exports and Enhance my notes.
"""
from __future__ import annotations

import re

from fastapi import APIRouter, Form, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from dialo_intel import audit_log
from dialo_intel.accounts import Accounts
from dialo_intel.config import Settings
from dialo_intel.engine_client import EngineError
from dialo_intel.followup_store import FollowUpStore
from dialo_intel.notes_overlay import edited, item_key, item_rows, notes_state, part_of
from dialo_intel.notes_overlay_store import MAX_SUMMARY, EditError, Editor, NotesOverlayStore, clean_item, text_block
from dialo_intel.service import DialoService
from dialo_intel.web_common import Pages, current_user, go, safe_next
from dialo_intel.web_meeting_tools import visible_analyses
from dialo_intel.web_meetings import NOT_FOUND, MeetingAccess

NO_NOTES = "This meeting has no notes yet."
NO_ITEM = "That action item isn't on this meeting."
EDITED = "edited the meeting notes"              # the audit action; the detail names the part, never its words
KEY = re.compile(r"[0-9a-f]{16}")
REF = re.compile(r"[0-9a-f]{16}|added-\d{1,4}")
DONE_VALUES = {"1", "on", "true", "yes"}
ITEMS, SUMMARY = "#sec-action-items", "#sec-summary"


def overlay_for(service: DialoService, settings: Settings) -> NotesOverlayStore:
    """The one overlay store, on the service so the recap email and HubSpot read the same edits."""
    if getattr(service, "notes_overlay", None) is None:
        service.notes_overlay = NotesOverlayStore(settings.data_dir / "dialo.db")
    return service.notes_overlay


def editor_of(request: Request) -> Editor:
    user = current_user(request)
    return Editor(user.id, user.display_name)


def back_to(next_path: str, fallback: str) -> tuple[str, str]:
    """(path, anchor) for a form's `next`: same-site paths only."""
    path, _, fragment = (next_path or "").partition("#")
    target = safe_next(path) if path else fallback
    return target, (f"#{fragment}" if fragment and re.fullmatch(r"[\w-]{1,60}", fragment) else "")


class NotesEdits:
    """The routes' shared steps: who may edit, the report as Claude wrote it, and the audit row."""

    def __init__(self, service: DialoService, accounts: Accounts, access: MeetingAccess, overlay: NotesOverlayStore,
                 followups: FollowUpStore) -> None:
        self.service, self.accounts, self.access = service, accounts, access
        self.overlay, self.followups = overlay, followups

    def acting(self, request: Request, meeting_id: int):
        """(Claude's report, None) for the owner or an admin, else (None, a redirect saying why)."""
        here = f"/meetings/{meeting_id}"
        try:
            self.access(request, meeting_id, write=True)
        except EngineError as error:
            return None, go(here, error=NOT_FOUND if error.refused else str(error))
        stored = self.service.store.get(meeting_id)
        return (stored, None) if stored is not None else (None, go(here, error=NO_NOTES))

    def record(self, request: Request, meeting_id: int, detail: str) -> None:
        audit_log.record(self.accounts.users, current_user(request), EDITED, meeting_id, detail=detail)

    def shown_key(self, stored, part: str) -> str | None:
        shown, _removed = item_rows(stored, self.overlay.get(stored.meeting.meeting_id))
        row = next((r for r in shown if r.part == part), None)
        return item_key(stored, row.item) if row else None

    def carry_done(self, old_key: str | None, new_key: str | None, user_id: int) -> None:
        """An item ticked off stays ticked off when its words change (its key follows the words)."""
        if old_key and new_key and old_key != new_key and old_key in self.followups.done_keys([old_key]):
            self.followups.set_done(new_key, user_id, True)
            self.followups.set_done(old_key, user_id, False)


def _summary_route(router: APIRouter, edits: NotesEdits) -> None:
    @router.post("/meetings/{meeting_id}/notes/summary")
    def summary(request: Request, meeting_id: int, summary: str = Form(""), action: str = Form("save")):
        stored, refused = edits.acting(request, meeting_id)
        if refused is not None:
            return refused
        here = f"/meetings/{meeting_id}"
        try:
            text = "" if action == "restore" else text_block(summary, MAX_SUMMARY, "summary")
            if action == "restore" or text == stored.analysis.summary.strip():
                edits.overlay.restore(meeting_id, "summary")
                edits.record(request, meeting_id, "summary: restore")
                return go(here, message="Dialo's summary is back.", anchor=SUMMARY)
            edits.overlay.save_summary(meeting_id, text, editor_of(request))
        except EditError as error:
            return go(here, error=str(error), anchor=SUMMARY)
        edits.record(request, meeting_id, "summary: save")
        return go(here, message="Summary saved.", anchor=SUMMARY)


def _change_item(edits: NotesEdits, request: Request, stored, row, action: str, fields: dict) -> str:
    """Apply one change to one item; returns the banner. Raises EditError."""
    meeting_id, part = stored.meeting.meeting_id, row.part
    if action == "remove":
        edits.overlay.remove_item(meeting_id, part, editor_of(request))
        return "Action item removed."
    if action == "restore" or (row.original is not None and clean_item(fields) == {
            "task": row.original.task, "owner": row.original.owner, "due": row.original.due}):
        edits.overlay.restore(meeting_id, part)
        return "Dialo's action item is back."
    edits.overlay.save_item(meeting_id, part, fields, editor_of(request))
    return "Action item saved."


def _item_routes(router: APIRouter, edits: NotesEdits) -> None:
    @router.post("/meetings/{meeting_id}/notes/items/{ref}")
    def item(request: Request, meeting_id: int, ref: str, task: str = Form(""), owner: str = Form(""),
             due: str = Form(""), action: str = Form("save")):
        stored, refused = edits.acting(request, meeting_id)
        if refused is not None:
            return refused
        here = f"/meetings/{meeting_id}"
        shown, removed = item_rows(stored, edits.overlay.get(meeting_id))
        part = part_of(ref) if REF.fullmatch(ref or "") else ""
        row = next((r for r in (*shown, *removed) if r.part == part), None)
        if row is None:
            return go(here, error=NO_ITEM, anchor=ITEMS)
        old_key = edits.shown_key(stored, part)
        try:
            banner = _change_item(edits, request, stored, row, action, {"task": task, "owner": owner, "due": due})
        except EditError as error:
            return go(here, error=str(error), anchor=ITEMS)
        edits.carry_done(old_key, edits.shown_key(stored, part), current_user(request).id)
        edits.record(request, meeting_id, f"action item: {action if action in ('remove', 'restore') else 'save'}")
        return go(here, message=banner, anchor=ITEMS)

    @router.post("/meetings/{meeting_id}/notes/items")
    def add(request: Request, meeting_id: int, task: str = Form(""), owner: str = Form(""), due: str = Form("")):
        stored, refused = edits.acting(request, meeting_id)
        if refused is not None:
            return refused
        here = f"/meetings/{meeting_id}"
        try:
            edits.overlay.add_item(meeting_id, {"task": task, "owner": owner, "due": due}, editor_of(request))
        except EditError as error:
            return go(here, error=str(error), anchor=ITEMS)
        edits.record(request, meeting_id, "action item: add")
        return go(here, message="Action item added.", anchor=ITEMS)


def _done_route(router: APIRouter, edits: NotesEdits) -> None:
    def item_meeting(request: Request, meeting: str, key: str):
        """The report holding this item, among the meetings the person may read; None when it isn't one."""
        if meeting.isascii() and meeting.isdigit() and len(meeting) < 19:
            try:
                edits.access(request, int(meeting))
            except EngineError:
                return None
            candidates = [edited(edits.service, edits.service.store.get(int(meeting)))]
        else:
            candidates = visible_analyses(edits.service, edits.access, request)
        return next((s for s in candidates if s is not None
                     and any(item_key(s, i) == key for i in s.analysis.action_items)), None)

    @router.post("/actions/{key}/done")
    def mark_done(request: Request, key: str, meeting: str = Form(""), done: str = Form(""), next: str = Form("")):
        in_place = request.headers.get("x-requested-with") == "fetch"
        stored = item_meeting(request, meeting.strip(), key) if KEY.fullmatch(key or "") else None
        if stored is None:
            if in_place:
                return PlainTextResponse(NO_ITEM, status_code=404)
            return go(back_to(next, "/home")[0], error=NO_ITEM)
        finished = done.strip().lower() in DONE_VALUES
        edits.followups.set_done(key, current_user(request).id, finished)
        if in_place:
            return JSONResponse({"done": finished})
        path, anchor = back_to(next, f"/meetings/{stored.meeting.meeting_id}")
        return go(path, anchor=anchor or (ITEMS if path.startswith("/meetings/") else ""))


def _install_globals(page: Pages, service: DialoService, overlay: NotesOverlayStore,
                     followups: FollowUpStore) -> None:
    """For the meeting page, Home and the digest (each route has already checked the person may read the meeting)."""
    def state(meeting_id):
        stored = service.store.get(int(meeting_id)) if meeting_id is not None else None
        return notes_state(stored, overlay.get(int(meeting_id)), followups.done_keys) if stored else None

    page.templates.env.globals.update(notes_state=state, action_item_key=item_key)


def notes_edit_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                      access: MeetingAccess) -> tuple[APIRouter, NotesEdits]:
    overlay = overlay_for(service, settings)
    followups = FollowUpStore(settings.data_dir / "dialo.db")
    edits = NotesEdits(service, accounts, access, overlay, followups)
    router = APIRouter()
    _summary_route(router, edits)
    _item_routes(router, edits)
    _done_route(router, edits)
    _install_globals(page, service, overlay, followups)
    return router, edits
