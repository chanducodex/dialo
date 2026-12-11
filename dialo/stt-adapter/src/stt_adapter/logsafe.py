"""Structured log lines that cannot carry content.

The only way the adapter logs is `log_event`: a fixed set of field names whose values are numbers,
booleans or short identifier-like strings. Anything else (a transcript, a prompt, a key, bytes) is
replaced by "?". Audio, text, prompts and keys therefore cannot reach a log line by construction.
"""

from __future__ import annotations

import logging
import re
from typing import Any

ALLOWED_FIELDS = frozenset(
    {
        "provider", "model", "mode", "status", "provider_status", "provider_code", "code", "audio_bytes", "audio_s",
        "ms", "attempt", "attempts", "delay_ms", "segments", "words", "request_id", "error", "retry_after",
        "concurrency", "format", "ok",
    }
)
_SAFE_STRING = re.compile(r"[A-Za-z0-9_.:-]{0,64}")


def _render(name: str, value: Any) -> str:
    if name not in ALLOWED_FIELDS:
        return "?"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return f"{value:.3f}".rstrip("0").rstrip(".") or "0"
    if isinstance(value, str) and _SAFE_STRING.fullmatch(value):
        return value or "-"
    return "?"


def log_event(logger: logging.Logger, level: int, event: str, **fields: Any) -> None:
    rendered = " ".join(f"{name}={_render(name, value)}" for name, value in fields.items())
    logger.log(level, "%s %s", event, rendered)


def safe_code(value: Any) -> str | None:
    """A provider-supplied machine code, or None if it is not a short identifier."""
    if isinstance(value, str) and value and _SAFE_STRING.fullmatch(value):
        return value
    return None


def quiet_http_libraries() -> None:
    """httpx/httpcore log request lines and traces; keep them at WARNING."""
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
