"""Provider selection."""

from __future__ import annotations

import asyncio

import httpx

from ..config import Settings
from ._http import Sleep
from .base import Provider
from .deepgram import DeepgramProvider
from .elevenlabs import ElevenLabsProvider
from .fake import FakeProvider


def build_provider(settings: Settings, client: httpx.AsyncClient | None, *, sleep: Sleep = asyncio.sleep) -> Provider:
    if settings.provider == "fake":
        return FakeProvider()
    if client is None:
        raise ValueError("a hosted provider needs an HTTP client")
    if settings.provider == "deepgram":
        return DeepgramProvider(client, settings, sleep=sleep)
    return ElevenLabsProvider(client, settings, sleep=sleep)


__all__ = ["Provider", "build_provider"]
