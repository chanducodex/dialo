"""The customer follow-up on a meeting: Claude's draft edited and kept (as part of the notes overlay), 'Mark as sent'
(and Undo), and 'Dismiss' for Home's nudge. The draft itself goes out from the rep's own mail app ('Open in email',
or Copy): Dialo never emails a customer.

Changing the draft or its mark needs the meeting's owner or an admin (MeetingAccess with write=True).
"""
from __future__ import annotations

from fastapi import APIRouter, Form, Request

from dialo_intel import audit_log
from dialo_intel.accounts_view import own_domains
from dialo_intel.agenda import _organizer as invite_organizer     # the host's address, wherever the invite keeps it
from dialo_intel.config import Settings
from dialo_intel.followup_store import DISMISSED, SENT
from dialo_intel.followup_view import FollowUpDraft, external_invitees
from dialo_intel.notes_overlay import edited
from dialo_intel.notes_overlay_store import MAX_BODY, MAX_SUBJECT, EditError, one_line, text_block
from dialo_intel.web_common import Pages, current_user, go
from dialo_intel.web_notes_edit import NotesEdits, back_to, editor_of

FOLLOW_UP = "#sec-followup"
MARKED_SENT = "marked a follow-up as sent"
DISMISSED_FOLLOW_UP = "dismissed a follow-up"
REOPENED = "reopened a follow-up"


def _back(next_path: str, meeting_id: int, **banner):
    path, anchor = back_to(next_path, f"/meetings/{meeting_id}")
    return go(path, anchor=anchor or (FOLLOW_UP if path.startswith("/meetings/") else ""), **banner)


def _restore_draft(edits: NotesEdits, request: Request, meeting_id: int) -> str:
    edits.overlay.restore(meeting_id, "followup")
    edits.record(request, meeting_id, "follow-up draft: restore")
    return "Dialo's draft is back."


def _keep_draft(edits: NotesEdits, request: Request, meeting_id: int, stored, subject: str, body: str) -> str:
    """Keep the draft as typed; returns the banner, '' when that is already what is kept. Typed back to Dialo's own
    draft, the edit is dropped. Raises EditError."""
    ai, kept = stored.analysis.follow_up_email, edits.overlay.get(meeting_id).followup
    typed = (one_line(subject, MAX_SUBJECT, "subject"), text_block(body, MAX_BODY, "email"))
    if typed == (ai.subject.strip(), ai.body.strip()):
        return _restore_draft(edits, request, meeting_id) if kept is not None else ""
    if kept is not None and typed == (kept.value.get("subject"), kept.value.get("body")):
        return ""
    edits.overlay.save_followup(meeting_id, *typed, editor_of(request))
    edits.record(request, meeting_id, "follow-up draft: save")
    return "Draft saved."


def _draft_route(router: APIRouter, edits: NotesEdits) -> None:
    @router.post("/meetings/{meeting_id}/follow-up")
    def save_draft(request: Request, meeting_id: int, subject: str = Form(""), body: str = Form(""),
                   action: str = Form("save"), next: str = Form("")):
        stored, refused = edits.acting(request, meeting_id)
        if refused is not None:
            return refused
        if action == "restore":
            return _back(next, meeting_id, message=_restore_draft(edits, request, meeting_id))
        try:
            banner = _keep_draft(edits, request, meeting_id, stored, subject, body)
        except EditError as error:
            return _back(next, meeting_id, error=str(error))
        return _back(next, meeting_id, message=banner or "Draft saved.")


def _mark_routes(router: APIRouter, edits: NotesEdits) -> None:
    @router.post("/meetings/{meeting_id}/follow-up/sent")
    def mark_sent(request: Request, meeting_id: int, action: str = Form("mark"), next: str = Form(""),
                  draft: str = Form(""), subject: str = Form(""), body: str = Form("")):
        """Mark as sent. From the draft's form (`draft`) it also keeps the draft as it was sent, typed or not saved."""
        stored, refused = edits.acting(request, meeting_id)
        if refused is not None:
            return refused
        user = current_user(request)
        if action == "undo":
            edits.followups.clear_follow_up(meeting_id)
            audit_log.record(edits.accounts.users, user, REOPENED, meeting_id)
            return _back(next, meeting_id, message="The follow-up is open again.")
        problem = ""
        if draft == "1":
            try:
                _keep_draft(edits, request, meeting_id, stored, subject, body)
            except EditError as error:
                problem = f"The draft wasn't saved: {error}"
        edits.followups.mark_follow_up(meeting_id, SENT, user.id)
        audit_log.record(edits.accounts.users, user, MARKED_SENT, meeting_id)
        return _back(next, meeting_id, message="Marked as sent. Home won't remind you about it.", error=problem)

    @router.post("/meetings/{meeting_id}/follow-up/dismiss")
    def dismiss(request: Request, meeting_id: int, next: str = Form("")):
        _stored, refused = edits.acting(request, meeting_id)
        if refused is not None:
            return refused
        user = current_user(request)
        edits.followups.mark_follow_up(meeting_id, DISMISSED, user.id)
        audit_log.record(edits.accounts.users, user, DISMISSED_FOLLOW_UP, meeting_id)
        return _back(next, meeting_id, message="Dismissed. Home won't remind you about this follow-up.")


def _install_global(page: Pages, edits: NotesEdits, settings: Settings) -> None:
    """`followup_state(meeting_id, invited)` for the meeting page and the email preview (each route has already
    checked the person may open the meeting). `invited`: the page's invite list; else Dialo's copy of the invite."""
    service, users = edits.service, edits.accounts.users

    def state(meeting_id, invited=None) -> FollowUpDraft | None:
        mid = int(meeting_id)
        stored = edited(service, service.store.get(mid))
        if stored is None:
            return None
        row = service.store.meeting_rows([mid]).get(mid) or {}
        guests = ((row.get("data") or {}).get("attendees") or []) if invited is None else invited
        own = own_domains(settings.allowed_email_domains, [u.email for u in users.all()])
        mark = edits.followups.follow_up_mark(mid)
        who = users.by_id(mark.user_id) if mark else None
        mail = stored.analysis.follow_up_email
        return FollowUpDraft(mid, mail.subject, mail.body, edits.overlay.get(mid).followup,
                             external_invitees(guests, own, invite_organizer(row)), mark,
                             who.display_name if who else "")

    page.templates.env.globals["followup_state"] = state


def followup_router(edits: NotesEdits, settings: Settings, page: Pages) -> APIRouter:
    router = APIRouter()
    _draft_route(router, edits)
    _mark_routes(router, edits)
    _install_global(page, edits, settings)
    return router
