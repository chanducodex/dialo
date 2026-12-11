"""GET /meetings/{id}/live/stream: the meeting's transcript in real time, as server-sent events.

Who may watch is decided exactly like who may open the meeting page. Dialo opens the engine's live feed with the
engine key on the server and relays only this meeting's frames; when the feed can't be used the page is told to fall
back to its regular updates. The rep whose notetaker is in the call also gets `cue` events: the cue cards of the
trackers their confirmed lines mention (cue_cards.py); nobody else watching gets them."""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response, StreamingResponse
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import WebSocketException

from dialo_intel.cue_cards import CueCards, CueWatch
from dialo_intel.engine_client import EngineError, meeting_ref
from dialo_intel.live_feed import StreamSlots, backfill, events, last_start, sse
from dialo_intel.trackers_store import TrackerStore
from dialo_intel.web_common import current_user
from dialo_intel.web_meetings import LIVE_STATES, MeetingAccess

log = logging.getLogger("dialo.live_feed")
KEEPALIVE_S = 15                    # a comment line this often keeps proxies from closing a quiet stream
MAX_STREAM_S = 4 * 3600             # the browser reconnects after this; no stream lives for ever
RECHECK_S = 60                      # the session and the right to open the meeting are checked again this often
MAX_FRAME_BYTES = 1 << 20
HEADERS = {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}


def live_feed_router(access: MeetingAccess, *, connect: Callable | None = None,
                     slots: StreamSlots | None = None, cues: CueCards | None = None) -> APIRouter:
    router = APIRouter()
    open_socket = connect or ws_connect
    slots = slots or StreamSlots()
    cues = cues or CueCards(TrackerStore(access.accounts.settings.data_dir / "dialo.db"))

    @router.get("/meetings/{meeting_id}/live/stream")
    async def live_stream(request: Request, meeting_id: int, after: str = ""):
        user = current_user(request)
        try:
            engine, row = await run_in_threadpool(access, request, meeting_id)
        except EngineError as error:
            return Response(status_code=404 if error.refused else 503)
        if (row.get("status") or "").lower() not in LIVE_STATES:
            return Response(status_code=204)               # nothing live: the browser stops asking
        url, key = engine.live_feed()
        ref = meeting_ref(row)
        token = request.cookies.get(access.accounts.settings.session_cookie, "")

        since = max(_ms(after), _ms(request.headers.get("last-event-id", "")))

        def missed() -> list[dict]:
            """The engine's confirmed lines from where the page (or the last event it saw) got to."""
            return backfill(engine.segments(meeting_id), since)

        def still_allowed() -> bool:
            """Signed in as the same person, still active, and still allowed to open this meeting (a grant can be
            revoked, the meeting made private, the person turned off while the stream runs)."""
            now = access.accounts.user_for_session(token) if token else None
            return now is not None and now.id == user.id and access.can_read(now, meeting_id)

        started = ref.started_at.timestamp() if ref.started_at else None
        rep = ref.owner_id is not None and ref.owner_id == user.engine_user_id     # cue cards are for the rep only
        watch = (lambda: cues.watch(meeting_id, user.id)) if rep else None
        return StreamingResponse(_relay(open_socket, slots, user.id, url, key, ref.platform, ref.native_id, meeting_id,
                                        still_allowed, missed, started, watch),
                                 media_type="text/event-stream", headers=HEADERS)

    return router


def _ms(value: str) -> int:
    """A start time in ms from the query or Last-Event-ID; anything else (negative, text, huge) counts as 0."""
    text = (value or "").strip()
    return int(text) if text.isdigit() and len(text) <= 12 else 0


async def _open_cues(make: Callable[[], CueWatch] | None) -> CueWatch | None:
    """This stream's cue watch (it reads the trackers and the cards already shown), or None: no cues for this viewer,
    or they couldn't be read (the transcript streams on regardless)."""
    if make is None:
        return None
    try:
        return await run_in_threadpool(make)
    except Exception:
        log.warning("cue cards are unavailable for this stream", exc_info=True)
        return None


async def _cue_events(watch: CueWatch | None, data: dict, event: str = "segments") -> list[str]:
    """The cue events one segments event sets off (other events set off none)."""
    if watch is None or event != "segments":
        return []
    try:
        found = await run_in_threadpool(watch.cues, data.get("segments") or [])
    except Exception:
        log.warning("cue cards for meeting %s failed", watch.meeting_id, exc_info=True)
        return []
    return [sse("cue", cue) for cue in found]


async def _relay(open_socket: Callable, slots: StreamSlots, person_id: int, url: str, key: str, platform: str,
                 native_id: str, meeting_id: int, still_allowed: Callable[[], bool],
                 missed: Callable[[], list[dict]], meeting_start: float | None = None,
                 cue_watch: Callable[[], CueWatch] | None = None) -> AsyncIterator[str]:
    if not slots.acquire(person_id):
        yield sse("busy", {})
        return
    try:
        yield "retry: 5000\n\n"
        async with open_socket(url, additional_headers={"X-API-Key": key}, open_timeout=10, ping_interval=20,
                               ping_timeout=20, close_timeout=2, max_size=MAX_FRAME_BYTES) as socket:
            await socket.send(json.dumps({"action": "subscribe",
                                          "meetings": [{"platform": platform, "native_id": native_id}]}))
            yield sse("ready", {})
            watch = await _open_cues(cue_watch)
            # subscribed first, then read what was already confirmed: nothing falls in between (repeats are dropped)
            try:
                for batch in await run_in_threadpool(missed):
                    yield sse("segments", batch, last_start(batch))
                    for cue in await _cue_events(watch, batch):
                        yield cue
            except Exception:                            # the stream still works without the catch-up
                log.warning("live feed backfill for meeting %s failed", meeting_id, exc_info=True)
            loop = asyncio.get_running_loop()
            last_write = loop.time()
            stop_at, check_at = loop.time() + MAX_STREAM_S, loop.time() + RECHECK_S
            while loop.time() < stop_at:
                if loop.time() >= check_at:
                    if not await run_in_threadpool(still_allowed):
                        yield sse("unavailable", {"reason": "access"})
                        return
                    check_at = loop.time() + RECHECK_S
                try:
                    raw = await asyncio.wait_for(socket.recv(), timeout=KEEPALIVE_S)
                except TimeoutError:
                    raw = None
                found = events(raw, meeting_id, meeting_start) if raw is not None else []
                if not found and loop.time() - last_write >= KEEPALIVE_S:
                    yield ": keepalive\n\n"                  # also when only other meetings' frames arrive
                    last_write = loop.time()
                for name, data in found:
                    yield sse(name, data, last_start(data) if name == "segments" else None)
                    last_write = loop.time()
                    for cue in await _cue_events(watch, data, name):
                        yield cue
                    if name == "unavailable" or (name == "status" and data["ended"]):
                        return
    except (OSError, WebSocketException, TimeoutError) as error:
        log.warning("live feed for meeting %s ended: %s", meeting_id, type(error).__name__)
        yield sse("unavailable", {"reason": "engine"})
    finally:
        slots.release(person_id)
