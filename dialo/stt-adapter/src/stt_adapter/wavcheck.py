"""WAV validation without decoding: the engine always sends 16 kHz mono 16-bit PCM (float32ToWav)."""

from __future__ import annotations

import struct
from dataclasses import dataclass

from .errors import AdapterError

SAMPLE_RATE = 16000
EXPECTED = "16 kHz mono 16-bit PCM WAV"


@dataclass(frozen=True, slots=True)
class WavInfo:
    duration_s: float
    sample_rate: int
    data_offset: int
    data_bytes: int


def _unsupported(reason: str) -> AdapterError:
    return AdapterError(415, "unsupported_audio", f"{reason}; expected {EXPECTED}.")


def _parse(wav: bytes) -> WavInfo:
    if len(wav) < 12 or wav[:4] != b"RIFF" or wav[8:12] != b"WAVE":
        raise _unsupported("audio is not a RIFF/WAVE file")
    fmt: tuple | None = None
    pos = 12
    while pos + 8 <= len(wav):
        chunk_id = wav[pos : pos + 4]
        (size,) = struct.unpack_from("<I", wav, pos + 4)
        body = pos + 8
        if chunk_id == b"fmt ":
            if size < 16 or body + 16 > len(wav):
                raise _unsupported("fmt chunk is truncated")
            fmt = struct.unpack_from("<HHIIHH", wav, body)
        elif chunk_id == b"data":
            if fmt is None:
                raise _unsupported("data chunk before fmt chunk")
            audio_format, channels, rate, _byte_rate, _block, bits = fmt
            if (audio_format, channels, rate, bits) != (1, 1, SAMPLE_RATE, 16):
                raise _unsupported("audio format is not supported")
            # A streaming writer may leave the size at 0xFFFFFFFF or too large: trust the bytes we hold.
            available = len(wav) - body
            data_bytes = min(size, available) if size else available
            data_bytes -= data_bytes % 2
            return WavInfo(data_bytes / (2.0 * SAMPLE_RATE), rate, body, data_bytes)
        pos = body + size + (size & 1)
    raise _unsupported("no data chunk found")


def inspect_wav(wav: bytes, *, max_seconds: float) -> WavInfo:
    info = _parse(wav)
    if info.data_bytes == 0:
        raise AdapterError(400, "empty_audio", "The audio contains no samples.")
    if info.duration_s > max_seconds:
        raise AdapterError(
            413, "audio_too_long", f"Audio is longer than the {max_seconds:g} s limit for one request."
        )
    return info


def pcm_data(wav: bytes) -> bytes:
    """The raw PCM bytes of an already validated WAV."""
    info = _parse(wav)
    return wav[info.data_offset : info.data_offset + info.data_bytes]
