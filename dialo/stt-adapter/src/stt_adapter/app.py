"""The engine-facing HTTP surface: POST /v1/audio/transcriptions and GET /health."""

from __future__ import annotations

import asyncio
import hmac
import logging
import re
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException

from .config import Settings
from .errors import AdapterError
from .logsafe import log_event, quiet_http_libraries
from .multipart import parse_upload
from .providers import Provider, build_provider
from .providers._http import Sleep
from .responses import build_verbose_json
from .wavcheck import inspect_wav

logger = logging.getLogger("stt_adapter")

PATH = "/v1/audio/transcriptions"
RESPONSE_FORMATS = ("json", "verbose_json", "text")
_LANGUAGE = re.compile(r"[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})?")
OUTER_TIMEOUT_MARGIN_S = 0.25
DRAIN_TIMEOUT_S = 2.0
HOSTED_NOTICE = "hosted transcription (demo): audio leaves this machine"


@dataclass
class Counters:
    """Usage totals for reading the billed-audio multiplier after a meeting. Mutable by nature."""

    requests: int = 0
    audio_seconds: float = 0.0
    errors: int = 0


def create_app(
    settings: Settings,
    *,
    provider: Provider | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    sleep: Sleep = asyncio.sleep,
) -> FastAPI:
    quiet_http_libraries()
    counters = Counters()
    slots = asyncio.Semaphore(settings.max_concurrency)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        client: httpx.AsyncClient | None = None
        if app.state.provider is None:
            client = httpx.AsyncClient(transport=transport, follow_redirects=False)
            app.state.provider = build_provider(settings, client, sleep=sleep)
        app.state.http_client = client
        active: Provider = app.state.provider
        if active.hosted:
            log_event(logger, logging.WARNING, HOSTED_NOTICE, provider=active.name, model=active.model)
        else:
            log_event(logger, logging.INFO, "local transcription: no audio leaves this machine", provider=active.name)
        try:
            yield
        finally:
            if client is not None:
                await client.aclose()

    app = FastAPI(title="Dialo STT adapter", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.http_client = None
    app.state.provider = provider
    if provider is None and not settings.hosted:
        app.state.provider = build_provider(settings, None)

    @app.exception_handler(AdapterError)
    async def adapter_error(_: Request, exc: AdapterError) -> JSONResponse:
        return JSONResponse(exc.body(), status_code=exc.status, headers=exc.headers())

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        codes = {404: "not_found", 405: "method_not_allowed"}
        error = AdapterError(exc.status_code, codes.get(exc.status_code, "http_error"), "Request not supported.")
        return JSONResponse(error.body(), status_code=exc.status_code, headers=dict(exc.headers or {}))

    @app.get("/health")
    async def health() -> dict[str, Any]:
        active: Provider = app.state.provider
        return {
            "status": "ok",
            "provider": active.name,
            "mode": "hosted-demo" if active.hosted else "local-fake",
            "notice": HOSTED_NOTICE if active.hosted else "no audio leaves this machine",
            "counters": {
                "requests": counters.requests,
                "audio_seconds": round(counters.audio_seconds, 3),
                "errors": counters.errors,
            },
        }

    @app.post(PATH)
    async def transcriptions(request: Request) -> Any:
        started = time.monotonic()
        request_id = uuid.uuid4().hex[:12]
        active: Provider = app.state.provider
        body = Body(request, settings.max_body_bytes)
        try:
            response, facts = await _handle(request, body, settings, active, slots, counters)
        except AdapterError as exc:
            await body.drain()
            if exc.extra.get("provider") or exc.status >= 500:
                counters.errors += 1
            level = logging.WARNING if exc.status >= 500 or exc.status == 429 else logging.INFO
            log_event(logger, level, "request_failed", request_id=request_id, provider=active.name, status=exc.status,
                      code=exc.code, ms=int((time.monotonic() - started) * 1000))
            raise
        except Exception as exc:  # never let a traceback (which may quote content) reach the log
            await body.drain()
            counters.errors += 1
            log_event(logger, logging.ERROR, "unhandled_error", request_id=request_id, provider=active.name,
                      error=type(exc).__name__, ms=int((time.monotonic() - started) * 1000))
            raise AdapterError(500, "internal_error", "The adapter failed unexpectedly.", error_type="server_error") from None
        log_event(logger, logging.INFO, "request_done", request_id=request_id, provider=active.name, status=200,
                  ms=int((time.monotonic() - started) * 1000), **facts)
        return response

    return app


def _authorized(request: Request, token: str) -> bool:
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    value = value.strip()
    return scheme.lower() == "bearer" and bool(value) and hmac.compare_digest(value.encode(), token.encode())


class Body:
    """The request body as a capped stream that can be drained.

    A reply sent before the body is read can be lost: the server closes a socket that still holds unread
    data and the client sees a connection reset instead of the error. So every early refusal drains first.
    """

    def __init__(self, request: Request, limit: int) -> None:
        self._stream = request.stream()
        self._limit = limit
        self._total = 0
        self.complete = False

    async def chunks(self) -> AsyncGenerator[bytes, None]:
        async for chunk in self._stream:
            self._total += len(chunk)
            if self._total > self._limit:
                raise _too_large()
            yield chunk
        self.complete = True

    async def drain(self) -> None:
        if self.complete:
            return
        try:
            async with asyncio.timeout(DRAIN_TIMEOUT_S):
                async for chunk in self._stream:
                    self._total += len(chunk)
                    if self._total > self._limit * 2:
                        return
        except Exception:  # best effort: the refusal itself still goes out
            return
        self.complete = True


def _too_large() -> AdapterError:
    return AdapterError(413, "payload_too_large", "The request is larger than this adapter accepts.")


def _language(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    value = raw.strip()
    if not _LANGUAGE.fullmatch(value):
        raise AdapterError(400, "invalid_language", "language must be an ISO code such as en or pt-BR.")
    primary, _, region = value.partition("-")
    return primary.lower() + (f"-{region.upper() if len(region) == 2 else region.lower()}" if region else "")


async def _handle(
    request: Request, body: Body, settings: Settings, provider: Provider, slots: asyncio.Semaphore, counters: Counters
) -> tuple[Any, dict[str, Any]]:
    if not _authorized(request, settings.adapter_token):
        raise AdapterError(401, "unauthorized", "Missing or invalid bearer token.", error_type="authentication_error")
    if not request.headers.get("content-type", "").lower().startswith("multipart/form-data"):
        raise AdapterError(415, "unsupported_media_type", "Send multipart/form-data with a file part.")
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > settings.max_body_bytes:
        raise _too_large()

    stream = body.chunks()
    try:
        form = await parse_upload(request.headers, stream)
    finally:
        await stream.aclose()

    upload = form.get("file")
    if not isinstance(upload, UploadFile):
        raise AdapterError(400, "missing_file", "The multipart body needs a file part named file.")
    fmt = str(form.get("response_format") or "json").strip().lower()
    if fmt not in RESPONSE_FORMATS:
        raise AdapterError(400, "unsupported_response_format", f"response_format must be one of: {', '.join(RESPONSE_FORMATS)}.")
    language = _language(form.get("language"))
    # model, prompt, timestamp_granularities and the rest are accepted and ignored: the prompt is never forwarded.

    wav = await upload.read()
    await form.close()
    if len(wav) > settings.max_audio_bytes:
        raise _too_large()
    info = inspect_wav(wav, max_seconds=settings.max_audio_seconds)

    try:
        await asyncio.wait_for(slots.acquire(), timeout=settings.queue_wait_seconds)
    except TimeoutError:
        raise AdapterError(429, "adapter_busy", "The adapter is at its concurrency limit.", error_type="rate_limit_error",
                           retry_after=1) from None
    try:
        counters.requests += 1
        counters.audio_seconds += info.duration_s
        try:
            async with asyncio.timeout(settings.total_timeout_seconds + OUTER_TIMEOUT_MARGIN_S):
                transcript = await provider.transcribe(wav, language=language, duration_s=info.duration_s)
        except TimeoutError:
            raise AdapterError(504, "provider_timeout", "The transcription provider did not answer in time.",
                               error_type="provider_error", extra={"provider": provider.name}) from None
    finally:
        slots.release()

    result = build_verbose_json(transcript, request_language=language, wav_duration_s=info.duration_s, settings=settings)
    facts = {"audio_bytes": len(wav), "audio_s": info.duration_s, "segments": len(result["segments"]),
             "words": len(transcript.words), "format": fmt}
    if fmt == "text":
        return PlainTextResponse(result["text"]), facts
    if fmt == "json":
        return JSONResponse({"text": result["text"]}), facts
    return JSONResponse(result), facts
