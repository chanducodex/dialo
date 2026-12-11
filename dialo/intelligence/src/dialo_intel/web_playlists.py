"""Playlists: a call library for onboarding and coaching.

Anyone may make playlists of whole meetings and moments they can open, each with a note, and add to them from a
meeting page or the clip form. A playlist is private (its owner and the colleagues it is shared with by name) or open
to the team. Only its owner changes it. Readers see an item only when they may open its meeting themselves
(playlists_view), and a private meeting never stays in a team playlist: it can't be added to one, and it is taken out
whenever a team playlist is read or a playlist is opened to the team. Changes are in the audit log, by id.
"""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from dialo_intel import audit_log
from dialo_intel import playlists_view as shown
from dialo_intel.accounts import Accounts
from dialo_intel.config import Settings
from dialo_intel.engine_client import EngineError
from dialo_intel.playlists_store import (MAX_NOTE, PRIVATE, TEAM, Playlist, PlaylistError, PlaylistStore, clean_moment,
                                         clean_text)
from dialo_intel.service import DialoService
from dialo_intel.user_tz import request_zone
from dialo_intel.web_common import Pages, current_user, go
from dialo_intel.web_meetings import NOT_FOUND, MeetingAccess

HOME = "/playlists"
NOT_YOURS = "That playlist doesn't exist, or it isn't shared with you."
PRIVATE_IN_TEAM = "This meeting is private, so it can't go in a team playlist. Pick one of your private playlists."
BAD_TIME = "Times are seconds into the recording, such as 95.5."
VISIBILITY_LABELS = {PRIVATE: "Only you and people you share it with", TEAM: "Everyone on the team"}
CREATED, CHANGED, DELETED = "created a playlist", "changed a playlist", "deleted a playlist"
SHARED, UNSHARED = "shared a playlist", "unshared a playlist"
ADDED, REMOVED = "added to a playlist", "removed from a playlist"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _seconds(text: str) -> float | None:
    value = (text or "").strip()
    if not value:
        return None
    try:
        return float(value)
    except ValueError as error:
        raise PlaylistError(BAD_TIME) from error


def _taken_out(count: int) -> str:
    if not count:
        return ""
    return f" {count} item{'' if count == 1 else 's'} from private meetings {'was' if count == 1 else 'were'} taken out."


def playlists_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                     access: MeetingAccess, store: PlaylistStore | None = None) -> APIRouter:
    store = store or PlaylistStore(settings.data_dir / "dialo.db")
    page.templates.env.globals["playlists_for"] = lambda user, meeting_id=None: _choices(store, access, user, meeting_id)
    service.forget_listeners = (*getattr(service, "forget_listeners", ()), store.forget_meeting)   # a deleted meeting
    router = APIRouter()
    _reading_routes(router, service, accounts, page, access, store)
    _owner_routes(router, accounts, access, store)
    _sharing_routes(router, accounts, store)
    _adding_route(router, service, accounts, access, store)
    _item_routes(router, accounts, store)
    return router


def _choices(store: PlaylistStore, access: MeetingAccess, user, meeting_id: int | None = None) -> list[Playlist]:
    """The person's own playlists a meeting may go in: only the private ones for a private meeting."""
    if user is None:
        return []
    owned = store.owned_by(user.id)
    if meeting_id is not None and access.private.is_private(meeting_id):
        return [p for p in owned if not p.team]
    return owned


def _owned(store: PlaylistStore, user, playlist_id: int) -> Playlist | None:
    found = store.get(playlist_id)
    return found if found is not None and found.owner_id == user.id else None


# ---- reading -----------------------------------------------------------------------------------------------------------
def _reading_routes(router: APIRouter, service: DialoService, accounts: Accounts, page: Pages, access: MeetingAccess,
                    store: PlaylistStore) -> None:
    recent = shown.RecentAccess()                    # each reader's access answers, kept for a minute between views

    def names() -> dict[int, str]:
        return {u.id: u.display_name for u in accounts.users.all()}

    @router.get(HOME, response_class=HTMLResponse)
    def playlists(request: Request):
        user = current_user(request)
        store.drop_private_from_team(access.private.private_ids())
        mine, shared = store.owned_by(user.id), store.shared_with(user.id)
        team = [p for p in store.team(user.id) if p.id not in {s.id for s in shared}]
        return page(request, "playlists.html", mine=mine, shared=shared, team=team, owners=names(),
                    counts=store.item_counts(p.id for p in mine + shared + team), visibilities=VISIBILITY_LABELS)

    @router.get(HOME + "/{playlist_id}", response_class=HTMLResponse)
    def playlist(request: Request, playlist_id: int):
        user = current_user(request)
        found = store.get(playlist_id)
        if found is None or not store.can_view(found, user.id):
            return page(request, "error.html", status_code=404, problem=NOT_YOURS)
        if found.team:
            store.drop_private_from_team(access.private.private_ids(), found.id)
        people = names()
        items = shown.entries(store.items(found.id), user, access, service.store, people, request_zone(request),
                              recent=recent)
        return page(request, "playlist.html", playlist=found, entries=items, owner=found.owner_id == user.id,
                    owner_name=people.get(found.owner_id, "a colleague"), visibilities=VISIBILITY_LABELS,
                    **_sharing_context(accounts, store, found, user))


def _sharing_context(accounts: Accounts, store: PlaylistStore, playlist: Playlist, user) -> dict:
    """Who the owner shared the playlist with, and who else they could share it with."""
    if playlist.owner_id != user.id:
        return {"shared_with": [], "candidates": []}
    ids = store.shares(playlist.id)
    shared_with = [u for u in (accounts.users.by_id(i) for i in ids) if u is not None]
    candidates = [u for u in accounts.users.all() if u.active and u.id != user.id and u.id not in ids]
    return {"shared_with": shared_with, "candidates": candidates}


# ---- the owner's changes ---------------------------------------------------------------------------------------------
def _owner_routes(router: APIRouter, accounts: Accounts, access: MeetingAccess, store: PlaylistStore) -> None:
    @router.post(HOME)
    def create(request: Request, name: str = Form(""), about: str = Form(""), visibility: str = Form(PRIVATE)):
        user = current_user(request)
        try:
            made = store.create(owner_id=user.id, name=name, about=about, visibility=visibility, now=_now())
        except PlaylistError as error:
            return go(HOME, error=str(error))
        audit_log.record(accounts.users, user, CREATED, target=f"playlist {made.id}", detail=made.visibility)
        return go(f"{HOME}/{made.id}", message="Playlist made. Add meetings and moments from any meeting page.")

    @router.post(HOME + "/{playlist_id}/edit")
    def edit(request: Request, playlist_id: int, name: str = Form(""), about: str = Form(""),
             visibility: str = Form(PRIVATE)):
        user, here = current_user(request), f"{HOME}/{playlist_id}"
        if _owned(store, user, playlist_id) is None:
            return go(HOME, error=NOT_YOURS)
        try:
            changed = store.update(playlist_id, name=name, about=about, visibility=visibility, now=_now())
        except PlaylistError as error:
            return go(here, error=str(error))
        dropped = store.drop_private_from_team(access.private.private_ids(), playlist_id) if changed.team else 0
        audit_log.record(accounts.users, user, CHANGED, target=f"playlist {playlist_id}", detail=changed.visibility)
        return go(here, message="Playlist saved." + _taken_out(dropped))

    @router.post(HOME + "/{playlist_id}/delete")
    def delete(request: Request, playlist_id: int):
        user = current_user(request)
        if _owned(store, user, playlist_id) is None:
            return go(HOME, error=NOT_YOURS)
        store.delete(playlist_id)
        audit_log.record(accounts.users, user, DELETED, target=f"playlist {playlist_id}")
        return go(HOME, message="Playlist deleted. The meetings in it are unchanged.")


def _sharing_routes(router: APIRouter, accounts: Accounts, store: PlaylistStore) -> None:
    @router.post(HOME + "/{playlist_id}/share")
    def share(request: Request, playlist_id: int, user_id: int = Form(...)):
        user, here = current_user(request), f"{HOME}/{playlist_id}"
        if _owned(store, user, playlist_id) is None:
            return go(HOME, error=NOT_YOURS)
        target = accounts.users.by_id(user_id)
        if target is None or not target.active or target.id == user.id:
            return go(here, error="Pick an active colleague.")
        store.share(playlist_id, target.id, by=user.id, now=_now())
        audit_log.record(accounts.users, user, SHARED, target=f"playlist {playlist_id}", detail=f"with {target.email}")
        return go(here, message=f"{target.display_name} can now open this playlist. They see each meeting in it only "
                                "if they can already open that meeting.")

    @router.post(HOME + "/{playlist_id}/share/{user_id}/remove")
    def unshare(request: Request, playlist_id: int, user_id: int):
        user = current_user(request)
        if _owned(store, user, playlist_id) is None:
            return go(HOME, error=NOT_YOURS)
        if store.unshare(playlist_id, user_id):
            audit_log.record(accounts.users, user, UNSHARED, target=f"playlist {playlist_id}", detail=f"user {user_id}")
        return go(f"{HOME}/{playlist_id}", message="Removed from the playlist's people.")


# ---- items -------------------------------------------------------------------------------------------------------------
def _target(store: PlaylistStore, user, playlist_id: str, new_name: str) -> tuple[Playlist, bool]:
    """The playlist an item goes into: one of the person's own, or a new private one named `new_name` (True)."""
    chosen = (playlist_id or "").strip()
    if chosen in ("", "new"):
        return store.create(owner_id=user.id, name=new_name, about="", visibility=PRIVATE, now=_now()), True
    found = _owned(store, user, int(chosen)) if chosen.isdecimal() and len(chosen) < 19 else None
    if found is None:
        raise PlaylistError(NOT_YOURS)
    return found, False


def _adding_route(router: APIRouter, service: DialoService, accounts: Accounts, access: MeetingAccess,
                  store: PlaylistStore) -> None:
    @router.post(HOME + "/add")
    def add(request: Request, meeting_id: int = Form(...), playlist_id: str = Form(""), new_name: str = Form(""),
            clip_start: str = Form(""), clip_end: str = Form(""), note: str = Form("")):
        user, back = current_user(request), f"/meetings/{meeting_id}"
        try:
            _engine, row = access(request, meeting_id)
        except EngineError as error:
            return go("/", error=NOT_FOUND if error.refused else str(error))
        try:
            start, end = clean_moment(_seconds(clip_start), _seconds(clip_end))
            text = clean_text(note, MAX_NOTE, "A note")
            target, made = _target(store, user, playlist_id, new_name)   # a new one is private: any meeting may go in
            if made:
                audit_log.record(accounts.users, user, CREATED, target=f"playlist {target.id}", detail=target.visibility)
            if target.team and access.private.is_private(meeting_id):
                raise PlaylistError(PRIVATE_IN_TEAM)
            item = store.add_item(target.id, meeting_id=meeting_id, start_s=start, end_s=end, note=text,
                                  added_by=user.id, now=_now())
        except PlaylistError as error:
            return go(back, error=str(error), anchor="#add-to-playlist")
        service.store.remember_meetings([row])           # so colleagues' access checks find the meeting's owner
        audit_log.record(accounts.users, user, ADDED, meeting_id, target=f"playlist {target.id}", detail=item.kind)
        return go(back, message=f"Added to {target.name}.")


def _item_routes(router: APIRouter, accounts: Accounts, store: PlaylistStore) -> None:
    def item_of(request: Request, playlist_id: int, item_id: int):
        found = _owned(store, current_user(request), playlist_id)
        return next((i for i in store.items(playlist_id) if i.id == item_id), None) if found is not None else None

    @router.post(HOME + "/{playlist_id}/items/{item_id}/note")
    def note(request: Request, playlist_id: int, item_id: int, note: str = Form("")):
        here = f"{HOME}/{playlist_id}"
        if item_of(request, playlist_id, item_id) is None:
            return go(HOME, error=NOT_YOURS)
        try:
            store.set_note(playlist_id, item_id, note)
        except PlaylistError as error:
            return go(here, error=str(error))
        return go(here, message="Note saved.", anchor=f"#item-{item_id}")

    @router.post(HOME + "/{playlist_id}/items/{item_id}/move")
    def move(request: Request, playlist_id: int, item_id: int, direction: str = Form("")):
        if item_of(request, playlist_id, item_id) is None:
            return go(HOME, error=NOT_YOURS)
        store.move(playlist_id, item_id, direction)
        return go(f"{HOME}/{playlist_id}", anchor=f"#item-{item_id}")

    @router.post(HOME + "/{playlist_id}/items/{item_id}/remove")
    def remove(request: Request, playlist_id: int, item_id: int):
        found = item_of(request, playlist_id, item_id)
        if found is None:
            return go(HOME, error=NOT_YOURS)
        store.remove_item(playlist_id, item_id)
        audit_log.record(accounts.users, current_user(request), REMOVED, found.meeting_id,
                         target=f"playlist {playlist_id}", detail=found.kind)
        return go(f"{HOME}/{playlist_id}", message="Removed from the playlist.")
