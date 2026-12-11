"""Settings come from the environment only. Secrets are never in code, never in repr, never in errors."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field

from .keyterms import split_setting

PROVIDERS = ("deepgram", "elevenlabs", "fake")
HOSTED = ("deepgram", "elevenlabs")
MIN_TOKEN_CHARS = 16
BODY_OVERHEAD_BYTES = 16 * 1024  # multipart framing and text fields around the audio


class ConfigError(Exception):
    """Refusal to start. Names variables, never their values."""


@dataclass(frozen=True)
class Settings:
    provider: str
    adapter_token: str = field(repr=False)
    deepgram_api_key: str = field(default="", repr=False)
    elevenlabs_api_key: str = field(default="", repr=False)
    deepgram_model: str = "nova-3"
    elevenlabs_model: str = "scribe_v2"
    language_mode: str = "pinned"  # pinned: use the request's language, detect when absent; detect: always detect
    text_style: str = "punctuated"  # plain: lower-case, no punctuation (only if confirmation stalls on formatting)
    max_audio_bytes: int = 2_000_000
    max_audio_seconds: float = 35.0
    max_concurrency: int = 8
    queue_wait_seconds: float = 5.0
    provider_timeout_seconds: float = 20.0
    total_timeout_seconds: float = 25.0  # all attempts together; the engine gives up after 30 s
    max_retries: int = 2
    retry_backoff_seconds: float = 0.3
    segment_pause_seconds: float = 0.8
    segment_max_seconds: float = 15.0
    host: str = "127.0.0.1"
    port: int = 8000
    keyterms: tuple[str, ...] = ()  # names the model should listen for (Deepgram Nova-3 `keyterm`)
    keyterms_file: str = ""  # one term per line, re-read when it changes

    @property
    def hosted(self) -> bool:
        return self.provider in HOSTED

    @property
    def max_body_bytes(self) -> int:
        return self.max_audio_bytes + BODY_OVERHEAD_BYTES

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Settings:
        provider = env.get("STT_PROVIDER", "").strip().lower()
        if not provider:
            raise ConfigError(
                "STT_PROVIDER is not set. Choose one of: deepgram, elevenlabs, fake. "
                "Hosted providers send audio off this machine; there is no default."
            )
        if provider not in PROVIDERS:
            raise ConfigError("STT_PROVIDER must be one of: deepgram, elevenlabs, fake.")

        token = env.get("STT_ADAPTER_TOKEN", "").strip()
        if not token:
            raise ConfigError("STT_ADAPTER_TOKEN is not set (the bearer token the engine presents).")
        if len(token) < MIN_TOKEN_CHARS:
            raise ConfigError(f"STT_ADAPTER_TOKEN must be at least {MIN_TOKEN_CHARS} characters.")

        dg_key = env.get("DEEPGRAM_API_KEY", "").strip()
        el_key = env.get("ELEVENLABS_API_KEY", "").strip()
        if provider == "deepgram" and not dg_key:
            raise ConfigError("STT_PROVIDER=deepgram but DEEPGRAM_API_KEY is empty.")
        if provider == "elevenlabs" and not el_key:
            raise ConfigError("STT_PROVIDER=elevenlabs but ELEVENLABS_API_KEY is empty.")

        settings = cls(
            provider=provider,
            adapter_token=token,
            deepgram_api_key=dg_key,
            elevenlabs_api_key=el_key,
            deepgram_model=env.get("STT_DEEPGRAM_MODEL", "").strip() or "nova-3",
            elevenlabs_model=env.get("STT_ELEVENLABS_MODEL", "").strip() or "scribe_v2",
            language_mode=_choice(env, "STT_LANGUAGE_MODE", ("pinned", "detect"), "pinned"),
            text_style=_choice(env, "STT_TEXT_STYLE", ("punctuated", "plain"), "punctuated"),
            max_audio_bytes=_number(env, "STT_MAX_AUDIO_BYTES", 2_000_000, int, minimum=1000),
            max_audio_seconds=_number(env, "STT_MAX_AUDIO_SECONDS", 35.0, float, minimum=0.1),
            max_concurrency=_number(env, "STT_MAX_CONCURRENCY", 8, int, minimum=1),
            queue_wait_seconds=_number(env, "STT_QUEUE_WAIT_S", 5.0, float, minimum=0.0),
            provider_timeout_seconds=_number(env, "STT_PROVIDER_TIMEOUT_S", 20.0, float, minimum=0.1),
            total_timeout_seconds=_number(env, "STT_TOTAL_TIMEOUT_S", 25.0, float, minimum=0.1),
            max_retries=_number(env, "STT_MAX_RETRIES", 2, int, minimum=0),
            retry_backoff_seconds=_number(env, "STT_RETRY_BACKOFF_S", 0.3, float, minimum=0.0),
            segment_pause_seconds=_number(env, "STT_SEGMENT_PAUSE_S", 0.8, float, minimum=0.0),
            segment_max_seconds=_number(env, "STT_SEGMENT_MAX_S", 15.0, float, minimum=1.0),
            host=env.get("STT_HOST", "").strip() or "127.0.0.1",
            port=_number(env, "STT_PORT", 8000, int, minimum=1, maximum=65535),
            keyterms=split_setting(env.get("STT_KEYTERMS", "")),
            keyterms_file=_keyterms_file(env),
        )
        if settings.total_timeout_seconds < settings.provider_timeout_seconds:
            raise ConfigError("STT_TOTAL_TIMEOUT_S must be at least STT_PROVIDER_TIMEOUT_S.")
        return settings


def _number(env: Mapping[str, str], name: str, default, kind, *, minimum, maximum=None):
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = kind(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number.") from None
    if value < minimum or (maximum is not None and value > maximum):
        bound = f"between {minimum} and {maximum}" if maximum is not None else f"at least {minimum}"
        raise ConfigError(f"{name} must be {bound}.")
    return value


def _keyterms_file(env: Mapping[str, str]) -> str:
    raw = env.get("STT_KEYTERMS_FILE", "").strip()
    if raw and not os.path.isabs(raw):
        raise ConfigError("STT_KEYTERMS_FILE must be an absolute path.")
    return raw


def _choice(env: Mapping[str, str], name: str, allowed: tuple[str, ...], default: str) -> str:
    raw = env.get(name, "").strip().lower()
    if not raw:
        return default
    if raw not in allowed:
        raise ConfigError(f"{name} must be one of: {', '.join(allowed)}.")
    return raw
