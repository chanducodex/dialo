"""POST /ai/write: the writing help behind the sparkles button on Dialo's text boxes (see writing.py).

Signed-in people only and same-origin (the app's guard does both for every POST), a fixed list of actions per kind
of box, at most 8,000 characters (and a 64 KB body), one suggestion per person at a time, a few at once overall and
40 per person in ten minutes, and an answer within 60 seconds. The person's text and Claude's suggestion are never
logged, and neither is an error's own message (a back end may quote its input or output in one): only the action,
the kind of box, the lengths, the outcome and a fixed name for what went wrong.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from concurrent.futures import Future
from typing import Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from dialo_intel.accounts import Accounts
from dialo_intel.config import Settings
from dialo_intel.llm import LlmError
from dialo_intel.service import DialoService
from dialo_intel.web_common import Pages, current_user
from dialo_intel.writing import Refused, Suggestion, WriteRequest, capped, parse_request, rewrite

log = logging.getLogger("dialo.writing")
WRITE_AT_ONCE = 3                  # suggestions being written at once, for everyone together
WRITE_TIMEOUT_S = 60
BACKEND_MARGIN_S = 5               # Claude's own call ends this much sooner, so its slot is free when the page hears
PER_PERSON, PER_WINDOW_S = 40, 600  # each suggestion is a Claude call: at most 40 per person in 10 minutes
MAX_BODY = 64_000                  # 8,000 characters of any script, as JSON, with room to spare
BUSY_YOU = "Dialo is still writing your last suggestion. Wait for it, then try again."
BUSY_ALL = "Dialo is helping other people write right now. Try again in a moment."
TOO_MANY = "That's a lot of writing help in a few minutes. Try again in a little while."
FAILED = "Dialo couldn't write that just now. Try again in a minute."
TOO_SLOW = "Dialo took too long to write that. Try again, or pick a shorter piece of text."
UNREADABLE = "Dialo couldn't read that request. Reload the page and try again."
TOO_BIG = "That's too much text for writing help. Select a part of it and try again."
NO_STORE = {"Cache-Control": "no-store"}
REASONS = {BUSY_YOU: "own", BUSY_ALL: "everyone", TOO_MANY: "rate"}
# What went wrong, by the fixed start of the back ends' own messages (llm.py, llm_api.py, writing.py). Only these
# names are logged: the rest of a message may quote the CLI's output, which can hold the person's text.
FAILURES = (
    ("Claude CLI timed out", "timeout"), ("Claude took too long", "timeout"),
    ("Claude CLI not found", "cli missing"), ("Only a claude.cmd", "cli missing"), ("DIALO_CLAUDE_BIN", "cli missing"),
    ("Claude CLI failed", "cli exit"), ("Claude CLI returned", "unusable answer"),
    ("Claude returned no structured", "unusable answer"), ("Claude's answer was not", "unusable answer"),
    ("Claude reported an error", "claude error"), ("Claude declined", "declined"), ("Claude's answer was cut off", "cut off"),
    ("The Anthropic API is rate limiting", "rate limited"), ("The Anthropic API key", "api key"),
    ("This Anthropic API key", "api key"), ("No Anthropic API key", "api key"), ("The Claude model", "model unavailable"),
    ("Dialo can't reach the Anthropic API", "api unreachable"), ("The Anthropic API refused", "api refused"),
    ("The Anthropic API failed", "api error"), ("The Anthropic API call failed", "api error"),
    ("Claude returned an empty suggestion", "empty answer"), ("Claude's suggestion was far too long", "runaway answer"),
)


def failure_kind(error: BaseException) -> str:
    """A fixed name for what went wrong; never any of the error's own words."""
    if isinstance(error, LlmError):
        message = str(error)
        return next((kind for start, kind in FAILURES if message.startswith(start)), "other")
    return "unexpected"


class WritingGate:
    """One suggestion per person at a time, only a few at once overall, and a cap per person over ten minutes; a busy
    gate answers at once.

    A slot is held until Claude's call really ends, even after the page has been told it took too long, so calls
    that outlive the time limit can never pile up behind the gate."""

    def __init__(self, at_once: int = WRITE_AT_ONCE, per_person: int = PER_PERSON, window_s: float = PER_WINDOW_S,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._at_once, self._writing = at_once, frozenset()
        self._per_person, self._window_s, self._clock = per_person, window_s, clock
        self._recent: dict[int, tuple[float, ...]] = {}
        self._lock = threading.Lock()

    def enter(self, user_id: int) -> str | None:
        """None when the person may go ahead (they now hold a slot), else why not."""
        with self._lock:
            now = self._clock()
            recent = tuple(t for t in self._recent.get(user_id, ()) if now - t < self._window_s)
            if user_id in self._writing:
                return BUSY_YOU
            if len(recent) >= self._per_person:
                return TOO_MANY
            if len(self._writing) >= self._at_once:
                return BUSY_ALL
            self._writing = self._writing | {user_id}
            self._recent = {**{k: v for k, v in self._recent.items() if v and now - v[-1] < self._window_s},
                            user_id: (*recent, now)}
            return None

    def leave(self, user_id: int) -> None:
        with self._lock:
            self._writing = self._writing - {user_id}

    def busy(self) -> int:
        with self._lock:
            return len(self._writing)


def _in_background(work: Callable[[], Suggestion], done: Callable[[], None]) -> Future:
    """Run `work` on its own thread. `done` runs when it ends, however it ends, and before the result is handed
    over, so the person's next request never finds their own slot still taken."""
    future: Future = Future()

    def run() -> None:
        result, failure = None, None
        try:
            if not future.set_running_or_notify_cancel():
                return
            try:
                result = work()
            except BaseException as error:          # handed to the waiting request, never lost
                failure = error
        finally:
            done()
        if failure is not None:
            future.set_exception(failure)
        else:
            future.set_result(result)

    threading.Thread(target=run, daemon=True, name="dialo-writing").start()
    return future


def _error(message: str, status: int) -> JSONResponse:
    body = {"error": message, **({"reason": REASONS[message]} if message in REASONS else {})}
    return JSONResponse(body, status_code=status, headers=NO_STORE)


async def _payload(request: Request):
    """The request's JSON, read no further than MAX_BODY bytes. Raises Refused (status, message) when it can't be."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY:
        raise Refused(TOO_BIG)
    body = b""
    async for chunk in request.stream():
        body = body + chunk
        if len(body) > MAX_BODY:
            raise Refused(TOO_BIG)
    try:
        return json.loads(body)
    except ValueError as error:                       # not JSON, or not UTF-8
        raise Refused(UNREADABLE) from error


def writing_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages, access,
                   gate: WritingGate | None = None, timeout_s: float = WRITE_TIMEOUT_S) -> APIRouter:
    router = APIRouter()
    gate = gate or WritingGate()
    backend_s = max(1, int(timeout_s) - BACKEND_MARGIN_S)

    async def suggest(user_id: int, request: WriteRequest) -> Suggestion:
        try:
            llm = capped(service.ask_llm, backend_s)
            future = _in_background(lambda: rewrite(llm, request), lambda: gate.leave(user_id))
        except BaseException:                         # the call never started: its slot must not stay taken
            gate.leave(user_id)
            raise
        # On time-out the wait is cancelled; the call itself runs on and frees the slot when it really ends
        return await asyncio.wait_for(asyncio.wrap_future(future), timeout_s)

    @router.post("/ai/write")
    async def write(request: Request):
        user = current_user(request)
        try:
            asked = parse_request(await _payload(request))
        except Refused as problem:
            return _error(str(problem), 413 if str(problem) == TOO_BIG else 400)
        busy = gate.enter(user.id)
        if busy is not None:
            log.info("writing help refused for user %s: %s", user.id, REASONS.get(busy, "busy"))
            return _error(busy, 429)
        started, what = time.monotonic(), f"writing help {asked.action} on {asked.field_kind} ({len(asked.text)} chars)"
        try:
            suggestion = await suggest(user.id, asked)
        except asyncio.TimeoutError:
            log.warning("%s timed out after %ss", what, timeout_s)
            return _error(TOO_SLOW, 504)
        except Exception as error:                    # noqa: BLE001 - every failure gets the same plain answer
            kind = failure_kind(error)
            log.warning("%s failed: %s (%s)", what, error.__class__.__name__, kind)
            return _error(TOO_SLOW, 504) if kind == "timeout" else _error(FAILED, 502)
        log.info("%s: %d chars out, %d to check, %.1fs", what, len(suggestion.text), len(suggestion.check),
                 time.monotonic() - started)
        return JSONResponse({"text": suggestion.text, "check": list(suggestion.check)}, headers=NO_STORE)

    return router
