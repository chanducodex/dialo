"""Speech to text for dictation in Chat: the same transcription service the meetings use.

The meeting engine has no public transcription route (its gateway doesn't proxy one), so Dialo calls
the service directly, the way the engine's own portal did for dictation: server-side, with the
service's token, only for a signed-in person. The service is OpenAI-compatible
(`/v1/audio/transcriptions`): the bundled one on this machine, or Groq / OpenAI on a server.

Settings, read from the environment:
- DIALO_STT_URL: the service, as a base URL or the full endpoint
- DIALO_STT_TOKEN, or DIALO_STT_TOKEN_FILE: its bearer token (optional for a local service)
- DIALO_STT_MODEL: the model id the service expects (empty means "whisper-1")
- otherwise the engine's own TRANSCRIPTION_SERVICE_* lines from DIALO_ENGINE_ENV_FILE
"""
from __future__ import annotations

import logging
import os
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping

import httpx

STT_PATH = "/v1/audio/transcriptions"
DEFAULT_MODEL = "whisper-1"                     # what OpenAI-compatible services take when none is set
EXTENSIONS = {"audio/webm": "webm", "audio/ogg": "ogg", "audio/mp4": "m4a", "audio/wav": "wav", "audio/x-wav": "wav"}
TIMEOUT_S = 60
ENGINE_KEYS = ("TRANSCRIPTION_SERVICE_URL", "TRANSCRIPTION_SERVICE_TOKEN", "TRANSCRIPTION_MODEL")
log = logging.getLogger("dialo.dictation")


class DictationError(RuntimeError):
    """A failure to show the person, with the HTTP status Dialo answers with."""

    def __init__(self, message: str, status: int = 502) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class SttConfig:
    endpoint: str
    token: str = field(repr=False)
    model: str


def stt_endpoint(configured: str) -> str:
    """The full endpoint from a base URL or the endpoint itself (appending blindly would double the path)."""
    base = (configured or "").strip().rstrip("/")
    if not base:
        return ""
    return base if base.endswith(STT_PATH) else base + STT_PATH


def media_type(header: str | None) -> str | None:
    """The audio type of an upload ('audio/webm;codecs=opus' -> 'audio/webm'), or None when it isn't one we take."""
    kind = (header or "").split(";", 1)[0].strip().lower()
    return kind if kind in EXTENSIONS else None


def _env_file(path: str) -> dict[str, str]:
    """The engine's .env: plain KEY=value lines (quotes stripped); only the transcription keys are kept."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return {}
    found: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and key.strip() in ENGINE_KEYS:
            found[key.strip()] = value.strip().strip("'\"")
    return found


def _token(env: Mapping[str, str]) -> str:
    if env.get("DIALO_STT_TOKEN"):
        return env["DIALO_STT_TOKEN"].strip()
    path = env.get("DIALO_STT_TOKEN_FILE")
    if path:
        try:
            return Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            log.warning("DIALO_STT_TOKEN_FILE can't be read")
    return ""


def config_from_env(env: Mapping[str, str] | None = None) -> SttConfig | None:
    """Dialo's own settings first, then the engine's; None when neither names a service."""
    env = os.environ if env is None else env
    if env.get("DIALO_STT_URL"):
        return SttConfig(stt_endpoint(env["DIALO_STT_URL"]), _token(env), (env.get("DIALO_STT_MODEL") or "").strip())
    engine = _env_file(env["DIALO_ENGINE_ENV_FILE"]) if env.get("DIALO_ENGINE_ENV_FILE") else {}
    url = engine.get("TRANSCRIPTION_SERVICE_URL", "")
    if not url:
        return None
    # the engine's containers reach this machine as host.docker.internal; Dialo runs on the machine itself
    url = url.replace("://host.docker.internal", "://127.0.0.1")
    return SttConfig(stt_endpoint(url), engine.get("TRANSCRIPTION_SERVICE_TOKEN", ""),
                     engine.get("TRANSCRIPTION_MODEL", ""))


class SttClient:
    def __init__(self, config: SttConfig, client: httpx.Client | None = None) -> None:
        self.config = config
        self._client = client or httpx.Client(timeout=TIMEOUT_S)

    def transcribe(self, audio: bytes, content_type: str) -> str:
        """The words in the recording. Never logs them; failures become a DictationError."""
        headers = {"Authorization": f"Bearer {self.config.token}"} if self.config.token else {}
        files = {"file": (f"dictation.{EXTENSIONS.get(content_type, 'webm')}", audio, content_type)}
        data = {"model": self.config.model or DEFAULT_MODEL, "response_format": "json"}
        try:
            response = self._client.post(self.config.endpoint, headers=headers, files=files, data=data)
        except httpx.TimeoutException as error:
            raise DictationError("The transcription service took too long. Try a shorter recording.", 504) from error
        except httpx.HTTPError as error:
            log.warning("dictation: transcription service unreachable (%s)", error.__class__.__name__)
            raise DictationError("The transcription service can't be reached right now.", 502) from error
        if response.status_code >= 400:
            log.warning("dictation: transcription service answered %s", response.status_code)
            raise DictationError(_failure(response.status_code), 502)
        try:
            return str(response.json().get("text") or "").strip()
        except ValueError as error:
            raise DictationError("The transcription service sent back something that isn't text.", 502) from error


def _failure(status: int) -> str:
    if status in (401, 403):
        return ("The transcription service refused Dialo's credentials. Ask an admin to check the transcription "
                "settings.")
    if status == 413:
        return "That recording is too long for the transcription service."
    return f"Transcription failed ({status}). Try again in a moment."


class DictationLimiter:
    """At most `per_minute` and `per_hour` dictations per person (transcription costs money on a server)."""

    def __init__(self, per_minute: int = 6, per_hour: int = 60, clock: Callable[[], float] = time.monotonic) -> None:
        self.per_minute, self.per_hour, self._clock = per_minute, per_hour, clock
        self._seen: dict[int, deque] = {}
        self._lock = threading.Lock()

    def allow(self, user_id: int) -> bool:
        now = self._clock()
        with self._lock:
            times = self._seen.setdefault(user_id, deque())
            while times and now - times[0] > 3600:
                times.popleft()
            last_minute = sum(1 for t in times if now - t <= 60)
            if last_minute >= self.per_minute or len(times) >= self.per_hour:
                return False
            times.append(now)
            return True
