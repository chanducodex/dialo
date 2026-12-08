"""POST /chat/dictate: a recording from the Chat microphone button in, the words out.

The audio is held in memory only for the call: it is never stored, and neither it nor the text is logged.
The browser sends the raw recording (audio/webm, audio/ogg or audio/mp4) as the request body; the
person reviews the text in the question box before sending it.
"""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from dialo_intel.stt_client import DictationError, DictationLimiter, SttClient, SttConfig, config_from_env, media_type
from dialo_intel.web_common import current_user

MAX_BYTES = 10 * 1024 * 1024          # about 10 minutes of Opus; the button stops at 2
MIN_BYTES = 100
NO_STORE = {"Cache-Control": "no-store"}


def _error(message: str, status: int) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status, headers=NO_STORE)


async def _read_limited(request: Request, max_bytes: int) -> bytes | None:
    """The body, or None as soon as it passes the limit (without reading the rest into memory)."""
    declared = request.headers.get("content-length", "")
    if declared.isascii() and declared.isdigit() and int(declared) > max_bytes:
        return None
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > max_bytes:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def dictate_router(service, accounts, settings, page, access, *, config: SttConfig | None | str = "env",
                   stt=None, max_bytes: int = MAX_BYTES, limiter: DictationLimiter | None = None) -> APIRouter:
    """`config="env"` reads the transcription settings from the environment (see stt_client)."""
    router = APIRouter()
    settings_now = config_from_env() if config == "env" else config
    client = stt or (SttClient(settings_now) if settings_now is not None else None)
    gate = limiter or DictationLimiter()

    @router.post("/chat/dictate")
    async def dictate(request: Request):
        user = current_user(request)
        if client is None:
            return _error("Dictation isn't set up: Dialo has no transcription service settings. Ask an admin.", 503)
        kind = media_type(request.headers.get("content-type"))
        if kind is None:
            return _error("That isn't a recording Dialo can read (WebM, Ogg or MP4 audio).", 415)
        if not gate.allow(user.id):
            return _error("That's a lot of dictation in a short time. Wait a minute and try again.", 429)
        audio = await _read_limited(request, max_bytes)
        if audio is None:
            return _error("That recording is too long. Keep dictation under two minutes.", 413)
        if len(audio) < MIN_BYTES:
            return _error("That recording is empty. Check the microphone and try again.", 400)
        try:
            text = await run_in_threadpool(client.transcribe, audio, kind)
        except DictationError as error:
            return _error(str(error), error.status)
        if not text:
            return _error("No words were heard in that recording.", 422)
        return JSONResponse({"text": text}, headers=NO_STORE)

    return router
