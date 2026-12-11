"""The provider contract: one stateless call per audio window."""

from __future__ import annotations

from typing import Protocol

from ..models import Transcript


class Provider(Protocol):
    name: str
    hosted: bool  # True when audio leaves this machine
    model: str

    async def transcribe(self, wav: bytes, *, language: str | None, duration_s: float) -> Transcript:
        """Transcribe one validated 16 kHz mono PCM16 WAV. Raise AdapterError for every failure."""
        ...
