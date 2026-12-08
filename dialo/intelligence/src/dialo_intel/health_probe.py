"""Read-only probes for System health: is each engine service up, what it reports about its capabilities
(transcription, storage), which bot image the engine runs, and calendar errors with any link removed.

Nothing here writes. Every probe has a short time limit, so one stuck service can't hang the page.
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

DEFAULT_MEETING_API_URL = "http://127.0.0.1:18080"      # the engine's meeting service on this machine
SAFE_ENV_KEYS = ("BROWSER_IMAGE", "VEXA_VIDEO_RECORDING")
URL = re.compile(r"(?:https?|webcal)://\S+", re.I)


@dataclass(frozen=True)
class Probe:
    ok: bool
    ms: int
    status: int | None
    body: dict
    error: str                     # the error class only, never a message that could carry a link


def probe(url: str, timeout_s: float = 2.0, transport: httpx.BaseTransport | None = None) -> Probe:
    started = time.monotonic()
    try:
        with httpx.Client(timeout=timeout_s, transport=transport, follow_redirects=False) as client:
            response = client.get(url)
    except httpx.HTTPError as error:
        return Probe(False, int((time.monotonic() - started) * 1000), None, {}, error.__class__.__name__)
    ms = int((time.monotonic() - started) * 1000)
    try:
        body = response.json()
    except ValueError:
        body = {}
    return Probe(response.status_code < 400, ms, response.status_code, body if isinstance(body, dict) else {}, "")


def meeting_api_url(settings) -> str:
    return (os.environ.get("DIALO_ENGINE_MEETING_API_URL", "").strip()
            or getattr(settings, "engine_meeting_api_url", "") or DEFAULT_MEETING_API_URL)


def capabilities(body: dict) -> list[dict]:
    """[{name, state, probe_ok}] from the meeting service's /health (no secrets are in it)."""
    found = body.get("capabilities") if isinstance(body.get("capabilities"), dict) else {}
    out = []
    for name, value in sorted(found.items()):
        value = value if isinstance(value, dict) else {}
        check = value.get("probe") if isinstance(value.get("probe"), dict) else None
        out.append({"name": str(name), "state": str(value.get("state") or "unknown"),
                    "probe_ok": None if check is None else bool(check.get("ok"))})
    return out


def engine_env(path) -> dict[str, str]:
    """Only BROWSER_IMAGE and VEXA_VIDEO_RECORDING from the engine's compose .env (it holds secrets too)."""
    if not path:
        return {}
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return {}
    found = {}
    for line in lines:
        key, sep, value = line.strip().partition("=")
        if sep and key.strip() in SAFE_ENV_KEYS:
            found[key.strip()] = value.strip().strip("'\"")
    return found


def redact(text) -> str:
    """Remove links (a calendar feed link is a secret) and cut to a short line."""
    return URL.sub("[link]", str(text or ""))[:200]
