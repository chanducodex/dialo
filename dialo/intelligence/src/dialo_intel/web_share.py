"""Share a meeting: read grants to colleagues, expiring links (password, transcript or recording, named
people only), clips, and the public /s/<token> page.

The public page shows the title, date, the recording (when the link allows it), the speaker timeline and
the transcript: never the AI notes, scores, HubSpot or attendees' emails. It needs no session, but it is
rate-limited, honours expiry and revocation at every request, streams the recording through Dialo with
the owner's engine key, and counts each open. Link tokens never appear in Dialo's logs.

A clip link's recording is its own file, cut on the server to only the clip (share_clips.py): the link
serves that file and nothing else, and shows "Preparing the clip…" until it is ready.
"""
from __future__ import annotations

import hashlib
import logging
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urlencode

from fastapi import APIRouter, Form, Request
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response,
                               StreamingResponse)

from dialo_intel import audit_log
from dialo_intel import meeting_view as view
from dialo_intel.accounts import Accounts
from dialo_intel.call_stats import call_stats, clock
from dialo_intel.config import Settings
from dialo_intel.engine_client import EngineError, meeting_ref
from dialo_intel.models import Line
from dialo_intel.notifications_store import NotificationStore
from dialo_intel.service import DialoService, is_settled
from dialo_intel.share_clips import ClipService
from dialo_intel.share_store import EXPIRY_DAYS, Link, LinkOptions, ShareError, ShareStore, clean_restriction, viewer_allowed
from dialo_intel.transcript_export import export
from dialo_intel.web_auth import LoginLimiter
from dialo_intel.web_common import Pages, current_user, go, relay_bytes
from dialo_intel.web_meetings import MAX_TRANSCRIPT_LINES_ON_PAGE, NOT_FOUND, MeetingAccess, recording_media_type

log = logging.getLogger("dialo.share")
VIEWS = LoginLimiter(attempts=120, window_s=600)        # public page views, per address and per link
MEDIA = LoginLimiter(attempts=1500, window_s=600)       # recording range requests (seeking makes many)
PASSWORDS = LoginLimiter(attempts=8, window_s=900)      # password tries, per address and per link
FLASH_TTL_S = 300
UNLOCK_MAX_AGE_S = 12 * 3600
GONE = "This link is no longer available. Ask the person who shared it for a new one."
PUBLIC_HEADERS = {"X-Robots-Tag": "noindex, nofollow, noarchive"}
_TOKEN_IN_TEXT = re.compile(r"(/s/|%2[Ff]s%2[Ff])[A-Za-z0-9_-]+")


class RedactShareTokens(logging.Filter):
    """Keep link tokens out of access logs (paths and ?next= values)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_TOKEN_IN_TEXT.sub(r"\1…", a) if isinstance(a, str) else a for a in record.args)
        if isinstance(record.msg, str):
            record.msg = _TOKEN_IN_TEXT.sub(r"\1…", record.msg)
        return True


_REDACT = RedactShareTokens()


class _Flash:
    """A new link's token, shown once to the person who made it, then forgotten (never in a URL)."""

    def __init__(self) -> None:
        self._items: dict[str, tuple[str, int, int, float]] = {}
        self._lock = threading.Lock()

    def put(self, token: str, user_id: int, meeting_id: int) -> str:
        nonce = secrets.token_urlsafe(16)
        with self._lock:
            now = time.monotonic()
            self._items = {k: v for k, v in self._items.items() if v[3] > now}
            self._items[nonce] = (token, user_id, meeting_id, now + FLASH_TTL_S)
        return nonce

    def take(self, nonce: str, user_id: int, meeting_id: int) -> str | None:
        with self._lock:
            item = self._items.pop(nonce, None) if nonce else None
        if item is None or item[1:3] != (user_id, meeting_id) or item[3] < time.monotonic():
            return None
        return item[0]


def _address(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _seconds(value: str) -> float | None:
    text = (value or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError as error:
        raise ShareError("Clip times are seconds into the recording, such as 95.5.") from error


def link_options(days: str, password: str, show_recording: str, allow_download: str, restrict: str,
                 clip_start: str, clip_end: str) -> LinkOptions:
    try:
        chosen = int(days)
    except ValueError as error:
        raise ShareError("Choose how long the link works: 1, 7, 30 or 90 days.") from error
    start, end = _seconds(clip_start), _seconds(clip_end)
    is_clip = start is not None and end is not None
    return LinkOptions(days=chosen, password=(password or "")[:200], show_recording=show_recording == "on",
                       # a clip shares a moment, never files: no downloads, whatever was ticked
                       allow_download=allow_download == "on" and not is_clip, restrict_to=clean_restriction(restrict),
                       clip_start=start, clip_end=end)


def clip_lines(lines: list[Line], source: str, link: Link) -> list[Line]:
    """The lines inside a clip, re-timed to the recording (so seeking lands in the right place)."""
    origin = 0 if source == "whisper" or not lines else lines[0].start_ms
    timed = [Line(speaker=l.speaker, text=l.text, start_ms=l.start_ms - origin) for l in lines]
    if not link.is_clip:
        return timed
    return [l for l in timed if link.clip_start <= l.start_ms / 1000 <= link.clip_end]


def from_clip_start(lines: list[Line], link: Link) -> list[Line]:
    """A clip's lines timed from the clip's own start, as its cut file plays them."""
    offset = int(round(link.clip_start * 1000))
    return [Line(speaker=l.speaker, text=l.text, start_ms=max(0, l.start_ms - offset)) for l in lines]


def share_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                 access: MeetingAccess, clips: ClipService | None = None) -> APIRouter:
    router, store, flash = APIRouter(), access.grants, _Flash()
    clips = clips or ClipService.for_app(store, accounts, settings)
    clips.resume()                                       # clips a restart interrupted are cut again
    if _REDACT not in logging.getLogger("uvicorn.access").filters:
        logging.getLogger("uvicorn.access").addFilter(_REDACT)
    _owner_routes(router, service, accounts, settings, page, access, store, flash, clips)
    _public_routes(router, service, accounts, settings, page, store, clips)
    return router


# ---- the owner's side ------------------------------------------------------------------------------------
def _owner_routes(router: APIRouter, service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                  access: MeetingAccess, store: ShareStore, flash: _Flash, clips: ClipService) -> None:
    def owned(request: Request, meeting_id: int) -> dict:
        _engine, row = access(request, meeting_id)
        user = current_user(request)
        if row.get("user_id") not in (None, user.engine_user_id) and not user.can("users.manage"):
            raise EngineError(NOT_FOUND, 404)
        return row

    def manage_page(request: Request, row: dict, token: str | None = None, error: str = "", status_code: int = 200):
        user, meeting_id = current_user(request), int(row["id"])
        owner_id = row.get("user_id") or user.engine_user_id
        grants = [{**g, "user": accounts.users.by_id(g["user_id"])} for g in store.grants_for(meeting_id)]
        taken = {g["user_id"] for g in grants}
        candidates = [u for u in accounts.users.all()
                      if u.active and u.id not in taken and u.engine_user_id != owner_id]
        return page(request, "share_manage.html", status_code=status_code, error=error, ref=meeting_ref(row),
                    grants=grants, candidates=candidates, links=store.links_for(meeting_id),
                    now=datetime.now(timezone.utc), expiry_days=EXPIRY_DAYS, clock=clock,
                    new_link=f"{settings.public_url}/s/{token}" if token else "")

    @router.get("/meetings/{meeting_id}/share", response_class=HTMLResponse)
    def manage(request: Request, meeting_id: int, created: str = ""):
        try:
            row = owned(request, meeting_id)
        except EngineError as error:
            return page(request, "error.html", status_code=404 if error.refused else 502,
                        problem=NOT_FOUND if error.refused else str(error))
        return manage_page(request, row, token=flash.take(created, current_user(request).id, meeting_id))

    @router.post("/meetings/{meeting_id}/share/grant")
    def grant(request: Request, meeting_id: int, user_id: int = Form(...)):
        here, user = f"/meetings/{meeting_id}/share", current_user(request)
        try:
            row = owned(request, meeting_id)
        except EngineError:
            return Response(NOT_FOUND, status_code=404)
        target, owner_id = accounts.users.by_id(user_id), row.get("user_id") or user.engine_user_id
        if target is None or not target.active or target.engine_user_id == owner_id:
            return go(here, error="Pick an active colleague other than the person who recorded it.")
        service.store.remember_meetings([row])           # so the colleague's reads find the owner
        store.grant(meeting_id, user_id=target.id, owner_id=owner_id, granted_by=user.id, now=datetime.now(timezone.utc))
        accounts.users.log(user.email, "shared a meeting", f"meeting {meeting_id}", f"with {target.email}")
        title = (row.get("data") or {}).get("title") or "a meeting"
        NotificationStore(settings.data_dir / "dialo.db").add(target.id, "shared", f"{user.display_name} shared {title} "
                                                               "with you", actor_id=user.id, meeting_id=meeting_id)
        return go(here, message=f"{target.display_name} can now open this meeting.")

    @router.post("/meetings/{meeting_id}/share/grant/{user_id}/revoke")
    def revoke_grant(request: Request, meeting_id: int, user_id: int):
        try:
            owned(request, meeting_id)
        except EngineError:
            return Response(NOT_FOUND, status_code=404)
        store.revoke_grant(meeting_id, user_id)
        accounts.users.log(current_user(request).email, "unshared a meeting", f"meeting {meeting_id}", f"user {user_id}")
        return go(f"/meetings/{meeting_id}/share", message="Access removed.")

    @router.post("/meetings/{meeting_id}/share/link")
    def create_link(request: Request, meeting_id: int, days: str = Form("7"), password: str = Form(""),
                    show_recording: str = Form(""), allow_download: str = Form(""), restrict: str = Form(""),
                    clip_start: str = Form(""), clip_end: str = Form(""), confirm_private: str = Form("")):
        user = current_user(request)
        try:
            row = owned(request, meeting_id)
        except EngineError:
            return Response(NOT_FOUND, status_code=404)
        if access.private.is_private(meeting_id):        # a private meeting leaves Dialo only on purpose
            if row.get("user_id") not in (None, user.engine_user_id):
                return manage_page(request, row, error="Only the person who recorded a private meeting can create a "
                                                       "link to it.", status_code=403)
            if confirm_private != "yes":
                return manage_page(request, row, error="This meeting is private. Tick \"Share this private meeting "
                                                       "by link\" to create a link anyway.", status_code=400)
        try:
            options = link_options(days, password, show_recording, allow_download, restrict, clip_start, clip_end)
            cut = options.show_recording and (options.clip_start is not None or options.clip_end is not None)
            with clips.reserved(cut, user.id) as start_cut:   # a clip's recording is cut to only the clip
                token, link = store.create_link(meeting_id, owner_id=row.get("user_id") or user.engine_user_id,
                                                created_by=user.id, options=options, now=datetime.now(timezone.utc))
                start_cut(link)
        except ShareError as error:
            return manage_page(request, row, error=str(error), status_code=400)
        accounts.users.log(user.email, "created a share link", f"meeting {meeting_id}",
                           f"link {link.id}, {options.days} days{', clip' if link.is_clip else ''}")
        nonce = flash.put(token, user.id, meeting_id)
        return RedirectResponse(f"/meetings/{meeting_id}/share?created={nonce}#new-link", status_code=303)

    @router.post("/meetings/{meeting_id}/share/link/{link_id}/revoke")
    def revoke_link(request: Request, meeting_id: int, link_id: int):
        try:
            owned(request, meeting_id)
        except EngineError:
            return Response(NOT_FOUND, status_code=404)
        done = store.revoke_link(link_id, meeting_id=meeting_id, now=datetime.now(timezone.utc))
        accounts.users.log(current_user(request).email, "revoked a share link", f"meeting {meeting_id}", f"link {link_id}")
        return go(f"/meetings/{meeting_id}/share", message="Link turned off." if done else "That link was already off.")


# ---- the public side -------------------------------------------------------------------------------------
def _public_routes(router: APIRouter, service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                   store: ShareStore, clips: ClipService) -> None:
    def render(request: Request, mode: str, status_code: int = 200, **context) -> HTMLResponse:
        response = page.templates.TemplateResponse(request, "public_meeting.html", {"mode": mode, **context},
                                                   status_code=status_code)
        response.headers.update(PUBLIC_HEADERS)
        return response

    def resolve(request: Request, token: str, limiter: LoginLimiter | None = None):
        """(link, None) when this request may see the link, else (None, the response to send)."""
        token_key = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
        if not (limiter or VIEWS).allow(f"ip:{_address(request)}", f"link:{token_key}"):
            return None, render(request, "gone", 429, message="Too many requests. Try again in a few minutes.")
        link = store.find(token, datetime.now(timezone.utc))
        if link is None:
            return None, render(request, "gone", 404, message=GONE)
        user = getattr(request.state, "user", None)
        if link.restrict_to and user is None:
            return None, RedirectResponse("/login?" + urlencode({"next": f"/s/{token}"}), status_code=303)
        if not viewer_allowed(link.restrict_to, getattr(user, "email", None)):
            return None, render(request, "gone", 403, message="This link is only for the people it was shared with.")
        return link, None

    def unlocked(request: Request, link: Link) -> bool:
        return store.unlocked(link, request.cookies.get(f"dialo_share_{link.id}", ""))

    def load(link: Link):
        """(engine, row) for the shared meeting, or None when it is gone (which also turns the link off)."""
        engine = accounts.engine_for_account(link.owner_id)
        if engine is None:
            return None
        try:
            return engine, engine.meeting(link.meeting_id)
        except EngineError as error:
            if error.refused:
                store.revoke_link(link.id, meeting_id=link.meeting_id, now=datetime.now(timezone.utc))
                return None
            raise

    @router.get("/s/{token}", response_class=HTMLResponse)
    def public_meeting(request: Request, token: str):
        link, stop = resolve(request, token)
        if stop is not None:
            return stop
        if not unlocked(request, link):
            return render(request, "password", token=token)
        try:
            loaded = load(link)
            if loaded is None:
                return render(request, "gone", 404, message=GONE)
            engine, row = loaded
            source, lines = service.transcript(engine, link.meeting_id, settled=is_settled(row))
            if link.is_clip:                         # only the clip's own cut, never the meeting's recording
                recording = {"kind": link.clip_kind} if clips.ready_file(link) else None
            else:
                recording = engine.recording_for(link.meeting_id) if link.show_recording else None
        except EngineError:
            return render(request, "gone", 502, message="The meeting can't be loaded right now. Try again shortly.")
        shown = clip_lines(lines, source, link)
        shown = (from_clip_start(shown, link) if link.is_clip and recording else shown)[:MAX_TRANSCRIPT_LINES_ON_PAGE]
        user = getattr(request.state, "user", None)
        store.opened(link, _address(request), viewer_user_id=getattr(user, "id", None), now=datetime.now(timezone.utc))
        audit_log.record_read(accounts.users, user, audit_log.OPENED_SHARE_LINK, link.meeting_id, f"link {link.id}")
        ref = meeting_ref(row)
        clip = clips.state(link) if link.is_clip and link.show_recording else ""
        return render(request, "meeting", token=token, link=link, ref=ref, recording=recording, clip=clip,
                      blocks=view.transcript_blocks(shown, "whisper"), clock=clock,
                      stats=None if link.is_clip else call_stats(lines, source),
                      duration=view.duration(ref.started_at, ref.ended_at))

    @router.post("/s/{token}", response_class=HTMLResponse)
    def unlock(request: Request, token: str, password: str = Form("")):
        link, stop = resolve(request, token)
        if stop is not None:
            return stop
        if not PASSWORDS.allow(f"ip:{_address(request)}", f"link:{link.id}"):
            return render(request, "password", 429, token=token, error="Too many tries. Wait 15 minutes and try again.")
        if not store.check_password(link, password[:200]):
            return render(request, "password", 401, token=token, error="That password is incorrect.")
        remaining = int((datetime.fromisoformat(link.expires_at) - datetime.now(timezone.utc)).total_seconds())
        response = RedirectResponse(f"/s/{token}", status_code=303)
        response.set_cookie(f"dialo_share_{link.id}", store.unlock_value(link), max_age=max(60, min(UNLOCK_MAX_AGE_S, remaining)),
                            httponly=True, samesite="lax", secure=getattr(settings, "cookie_secure", False), path="/s/")
        return response

    @router.get("/s/{token}/recording")
    def public_recording(request: Request, token: str, download: str = ""):
        link, stop = resolve(request, token, limiter=MEDIA)
        if stop is not None:
            return stop
        if not unlocked(request, link):
            return Response("Enter the link's password first.", status_code=403)
        if not link.show_recording:
            return Response("This link doesn't include the recording.", status_code=404)
        wants_file = download not in ("", "0", "false")
        if wants_file and (not link.allow_download or link.is_clip):
            return Response("Downloads are off for this link.", status_code=403)
        audit_log.record_read(accounts.users, getattr(request.state, "user", None), audit_log.DOWNLOADED_SHARED_RECORDING
                              if wants_file else audit_log.STREAMED_SHARED_RECORDING, link.meeting_id, f"link {link.id}")
        if link.is_clip:
            return clip_recording(link)
        try:
            loaded = load(link)
            found = loaded[0].recording_for(link.meeting_id) if loaded else None
            if not found:
                return Response("No recording.", status_code=404)
            status, headers, body = loaded[0].media(found["id"], found["media_id"], request.headers.get("range"))
        except EngineError:
            return Response("The recording isn't available right now.", status_code=502)
        media_type = recording_media_type(headers.get("content-type"), found.get("kind", "audio"), found.get("format"))
        headers = {**{k: v for k, v in headers.items() if k.lower() != "content-type"}, **PUBLIC_HEADERS}
        if wants_file:
            extension = "".join(ch for ch in found.get("format", "webm") if ch.isalnum())[:5] or "webm"
            headers = {**headers, "Content-Disposition": f'attachment; filename="shared-meeting.{extension}"'}
        return StreamingResponse(relay_bytes(body), status_code=status, headers=headers, media_type=media_type)

    def clip_recording(link: Link) -> Response:
        """A clip link plays its own cut file (Range-capable), or nothing: never the meeting's recording."""
        try:
            if load(link) is None:                  # the meeting is gone, and with it the link
                return Response(GONE, status_code=404)
        except EngineError:
            return Response("The recording isn't available right now.", status_code=502)
        path = clips.ready_file(link)
        if path is None:
            return Response("This clip's recording isn't ready.", status_code=404)
        kind = "video" if link.clip_kind == "video" else "audio"
        return FileResponse(path, media_type=f"{kind}/webm", headers=PUBLIC_HEADERS)

    @router.get("/s/{token}/clip")
    def public_clip_state(request: Request, token: str):
        """Whether a clip's recording is still being cut (the page asks while it says "Preparing the clip")."""
        link, stop = resolve(request, token, limiter=MEDIA)
        if stop is not None:
            return stop
        if not unlocked(request, link):
            return Response("Enter the link's password first.", status_code=403)
        if not (link.is_clip and link.show_recording):
            return Response("This link has no clip recording.", status_code=404)
        return JSONResponse({"state": clips.state(link)}, headers=PUBLIC_HEADERS)

    @router.get("/s/{token}/transcript.txt")
    def public_transcript(request: Request, token: str):
        link, stop = resolve(request, token)
        if stop is not None:
            return stop
        if not unlocked(request, link) or not link.allow_download:
            return Response("Downloads are off for this link.", status_code=403)
        try:
            loaded = load(link)
            if loaded is None:
                return Response(GONE, status_code=404)
            source, lines = service.transcript(loaded[0], link.meeting_id, settled=is_settled(loaded[1]))
        except EngineError:
            return Response("The transcript isn't available right now.", status_code=502)
        text = export("txt", meeting_ref(loaded[1]), clip_lines(lines, source, link), "whisper")
        audit_log.record(accounts.users, getattr(request.state, "user", None), audit_log.DOWNLOADED_SHARED_TRANSCRIPT,
                         link.meeting_id, f"link {link.id}")
        return PlainTextResponse(text, headers={**PUBLIC_HEADERS,
                                                "Content-Disposition": 'attachment; filename="shared-meeting.txt"'})
