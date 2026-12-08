"""Working together on a meeting: comments pinned to moments of the recording, @mentions, replies, and
making a meeting private.

Anyone who may read a meeting may comment on it. People edit and delete their own comments; admins delete
any. Only the meeting's owner (or an admin who was part of it) makes a meeting private or visible again.
Making a meeting private ends its public links, and removes its notifications from people who weren't part
of it.
"""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Form, Request
from fastapi.responses import JSONResponse

from dialo_intel.accounts import Accounts
from dialo_intel.comment_view import moment, render_body
from dialo_intel.comments_store import CommentError, CommentStore, clean_seconds, find_mentions
from dialo_intel.config import Settings
from dialo_intel.engine_client import EngineError
from dialo_intel.service import DialoService
from dialo_intel.web_common import Pages, current_user, go
from dialo_intel.web_meetings import NOT_FOUND, MeetingAccess
from dialo_intel.web_notifications import Notifier, build_notifier

COLLEAGUES_LISTED = 500


def _back(meeting_id: int, comment_id: int | None = None, message: str = "", error: str = ""):
    """Back to the meeting, at the comment (the banner's query goes before the #anchor)."""
    return go(f"/meetings/{meeting_id}", message=message, error=error,
              anchor=f"#comment-{comment_id}" if comment_id else "#comments")


def _people(accounts: Accounts) -> list[tuple[int, str]]:
    return [(u.id, u.display_name) for u in accounts.users.all() if u.active]


def _install_globals(page: Pages, accounts: Accounts, comments: CommentStore, access: MeetingAccess) -> None:
    """What the meeting page, the lists and the header read (the meeting route itself stays unchanged)."""
    def names() -> dict[int, str]:
        return {u.id: u.display_name for u in accounts.users.all()}

    def rendered(comment) -> object:
        who = names()
        return render_body(comment.body, [who.get(i, "") for i in comment.mentions])

    page.templates.env.globals.update(
        comments_for=comments.thread, comment_count=comments.count, comment_names=names,
        render_comment=rendered, comment_moment=moment,
        is_private=access.private.is_private, private_ids=access.private.private_ids)


def comments_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                    access: MeetingAccess, notifier: Notifier | None = None) -> APIRouter:
    notifier = notifier or build_notifier(service, accounts, settings, access)
    comments = notifier.comments
    _install_globals(page, accounts, comments, access)
    router = APIRouter()

    def readable(request: Request, meeting_id: int) -> dict | None:
        try:
            return access(request, meeting_id)[1]
        except EngineError:
            return None

    _post_routes(router, accounts, comments, notifier, readable)
    _edit_routes(router, accounts, comments, notifier, readable)
    _private_route(router, accounts, access, notifier)
    return router


def _post_routes(router: APIRouter, accounts: Accounts, comments: CommentStore, notifier: Notifier, readable) -> None:
    @router.get("/colleagues.json")
    def colleagues(request: Request):
        """Names for @mention autocomplete: active Dialo users only."""
        current_user(request)
        people = [{"id": i, "name": n} for i, n in _people(accounts)][:COLLEAGUES_LISTED]
        return JSONResponse(people, headers={"Cache-Control": "no-store"})

    @router.post("/meetings/{meeting_id}/comments")
    def add_comment(request: Request, meeting_id: int, body: str = Form(""), at: str = Form(""),
                    parent_id: str = Form("")):
        user, row = current_user(request), readable(request, meeting_id)
        if row is None:
            return go("/", error=NOT_FOUND)
        parent = int(parent_id) if parent_id.isascii() and parent_id.isdigit() else None
        try:
            comment = comments.add(meeting_id, user.id, body, at_seconds=clean_seconds(at), parent_id=parent,
                                   mentions=find_mentions(body, _people(accounts)), now=datetime.now(timezone.utc))
        except CommentError as error:
            return _back(meeting_id, error=str(error))
        missed = notifier.comment_events(comment, row, user)
        if missed:
            return _back(meeting_id, comment.id, error=f"Posted, but {', '.join(missed)} can't open this meeting, "
                                                          "so wasn't notified. Share it with them first.")
        return _back(meeting_id, comment.id, message="Comment posted.")


def _edit_routes(router: APIRouter, accounts: Accounts, comments: CommentStore, notifier: Notifier, readable) -> None:
    @router.post("/meetings/{meeting_id}/comments/{comment_id}/edit")
    def edit_comment(request: Request, meeting_id: int, comment_id: int, body: str = Form("")):
        user, row = current_user(request), readable(request, meeting_id)
        found = comments.get(comment_id)
        if row is None or found is None or found.meeting_id != meeting_id:
            return go("/", error=NOT_FOUND)
        try:
            changed = comments.edit(comment_id, user.id, body, find_mentions(body, _people(accounts)))
        except CommentError as error:
            return _back(meeting_id, comment_id, error=str(error))
        if not changed:
            return _back(meeting_id, comment_id, error="You can only edit your own comments.")
        missed = notifier.comment_events(comments.get(comment_id), row, user)   # people newly mentioned
        note = f" {', '.join(missed)} can't open this meeting, so wasn't notified." if missed else ""
        return _back(meeting_id, comment_id, message="Comment updated." + note)

    @router.post("/meetings/{meeting_id}/comments/{comment_id}/delete")
    def delete_comment(request: Request, meeting_id: int, comment_id: int):
        user, row = current_user(request), readable(request, meeting_id)
        found = comments.get(comment_id)
        if row is None or found is None or found.meeting_id != meeting_id:
            return go("/", error=NOT_FOUND)
        if not comments.delete(comment_id, user.id, admin=user.can("users.manage")):
            return _back(meeting_id, comment_id, error="You can only delete your own comments.")
        if found.user_id != user.id:
            accounts.users.log(user.email, "deleted a comment", f"meeting {meeting_id}", f"comment {comment_id}")
        return _back(meeting_id, message="Comment deleted.")


def _private_route(router: APIRouter, accounts: Accounts, access: MeetingAccess, notifier: Notifier) -> None:
    @router.post("/meetings/{meeting_id}/private")
    def set_private(request: Request, meeting_id: int, private: str = Form("")):
        user = current_user(request)
        here = f"/meetings/{meeting_id}"
        try:
            _engine, row = access(request, meeting_id, write=True)
        except EngineError:
            return go("/", error=NOT_FOUND)
        owner = row.get("user_id")
        if owner not in (None, user.engine_user_id) and not user.can("users.manage"):
            return go(here, error="Only the person who recorded it, or an admin, can change that.")
        on, now = private == "on", datetime.now(timezone.utc)
        if not access.private.set_private(meeting_id, private=on, owner_engine_id=owner, by_user_id=user.id, now=now):
            return go(here, message="Nothing to change.")
        accounts.users.log(user.email, "made a meeting private" if on else "made a meeting visible to the team",
                           f"meeting {meeting_id}")
        if not on:
            return go(here, message="Visible to the team again: managers and admins can open it.")
        ended = sum(1 for link in access.grants.links_for(meeting_id)
                    if access.grants.revoke_link(link.id, meeting_id=meeting_id, now=now))
        keep = {u.id for u in accounts.users.all() if access.privacy.participant(u, meeting_id, owner, row)}
        notifier.store.forget_meeting(meeting_id, keep_users=keep or {-1})
        extra = f" {ended} share link{'' if ended == 1 else 's'} ended." if ended else ""
        return go(here, message="Private: only the people who were part of this meeting can open it." + extra)
