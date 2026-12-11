"""Shared outbound call: bounded timeouts, retry with backoff on 429/5xx only, provider status mapping.

Nothing here logs or returns provider message text. Failures carry the provider name, its HTTP status
and (when it is a short identifier) its machine error code, nothing more.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from ..config import Settings
from ..errors import AdapterError
from ..logsafe import log_event, safe_code

logger = logging.getLogger("stt_adapter.provider")

Sleep = Callable[[float], Awaitable[None]]
RETRY_AFTER_CAP_S = 2.0  # never wait longer than this between attempts
CLIENT_RETRY_AFTER_CAP_S = 30


def _retryable(status: int) -> bool:
    return status == 429 or status >= 500


def _retry_after(response: httpx.Response) -> int | None:
    raw = response.headers.get("retry-after", "").strip()
    return int(raw) if raw.isdigit() else None


def provider_code(response: httpx.Response) -> str | None:
    """A short machine code from the provider's JSON error body (Deepgram err_code, ElevenLabs detail.status)."""
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    detail = body.get("detail")
    holders = [body] + ([detail] if isinstance(detail, dict) else [])
    for holder in holders:
        for key in ("err_code", "code", "error_code", "status"):
            code = safe_code(holder.get(key))
            if code:
                return code
    return None


def bad_response(provider: str) -> AdapterError:
    return AdapterError(
        502, "provider_bad_response", "The hosted provider returned a response the adapter cannot read.",
        error_type="provider_error", extra={"provider": provider},
    )


def _timeout(provider: str) -> AdapterError:
    return AdapterError(
        504, "provider_timeout", "The hosted provider did not answer in time.",
        error_type="provider_error", extra={"provider": provider},
    )


def _error_for_status(provider: str, response: httpx.Response) -> AdapterError:
    status = response.status_code
    extra: dict[str, Any] = {"provider": provider, "provider_status": status}
    code = provider_code(response)
    if code:
        extra["provider_code"] = code
    if status == 402:
        return AdapterError(402, "provider_payment_required", "The hosted provider reports the account is out of credit.",
                            error_type="provider_error", extra=extra)
    if status in (401, 403):
        return AdapterError(502, "provider_auth_failed", "The hosted provider rejected the adapter's API key.",
                            error_type="provider_error", extra=extra)
    if status == 429:
        wait = min(max(_retry_after(response) or 1, 1), CLIENT_RETRY_AFTER_CAP_S)
        return AdapterError(429, "provider_rate_limited", "The hosted provider is rate limiting requests.",
                            error_type="provider_error", retry_after=wait, extra=extra)
    if status >= 500:
        return AdapterError(502, "provider_unavailable", "The hosted provider reported a server error.",
                            error_type="provider_error", extra=extra)
    if status >= 300 and status < 400:
        return bad_response(provider)
    return AdapterError(400, "provider_rejected_request", "The hosted provider rejected the audio or request.",
                        error_type="provider_error", extra=extra)


async def call_provider(
    client: httpx.AsyncClient,
    url: str,
    *,
    provider: str,
    settings: Settings,
    sleep: Sleep,
    build: Callable[[], dict[str, Any]],
    clock: Callable[[], float] = time.monotonic,
) -> httpx.Response:
    """POST until success; raise AdapterError otherwise. `build` makes fresh request kwargs per attempt."""
    deadline = clock() + settings.total_timeout_seconds
    attempt = 0
    while True:
        attempt += 1
        per_attempt = min(settings.provider_timeout_seconds, deadline - clock())
        if per_attempt <= 0:
            raise _timeout(provider)
        try:
            async with asyncio.timeout(per_attempt):
                response = await client.post(url, timeout=per_attempt, **build())
        except (TimeoutError, httpx.TimeoutException) as exc:
            log_event(logger, logging.WARNING, "provider_timeout", provider=provider, error=type(exc).__name__, attempt=attempt)
            raise _timeout(provider) from None
        except httpx.HTTPError as exc:
            log_event(logger, logging.WARNING, "provider_unreachable", provider=provider, error=type(exc).__name__, attempt=attempt)
            raise AdapterError(
                502, "provider_unreachable", "The adapter could not reach the hosted provider.",
                error_type="provider_error", extra={"provider": provider},
            ) from None

        status = response.status_code
        if status < 300:
            return response
        if _retryable(status) and attempt <= settings.max_retries:
            delay = settings.retry_backoff_seconds * (2 ** (attempt - 1)) * (1 + 0.25 * random.random())
            hinted = _retry_after(response)
            if hinted is not None:
                delay = max(delay, min(hinted, RETRY_AFTER_CAP_S))
            if delay < deadline - clock():
                log_event(logger, logging.WARNING, "provider_retry", provider=provider, provider_status=status,
                          attempt=attempt, delay_ms=int(delay * 1000))
                await sleep(delay)
                continue
        error = _error_for_status(provider, response)
        log_event(logger, logging.WARNING, "provider_error", provider=provider, provider_status=status,
                  provider_code=error.extra.get("provider_code") or "-", attempts=attempt, code=error.code)
        raise error


def json_object(response: httpx.Response, provider: str) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError:
        raise bad_response(provider) from None
    if not isinstance(data, dict):
        raise bad_response(provider)
    return data


def number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None
