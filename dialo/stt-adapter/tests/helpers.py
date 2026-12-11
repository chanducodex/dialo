"""Shared test helpers: synthetic audio, the engine's exact multipart layout, canned provider payloads."""

from __future__ import annotations

import dataclasses
import math
import random
import struct
from collections.abc import Callable, Sequence

import httpx

from stt_adapter.config import Settings

TOKEN = "adapter-token-" + "x" * 24
DG_KEY = "dg_test_KEY_0123456789abcdef"
EL_KEY = "el_test_KEY_0123456789abcdef"
SAMPLE_RATE = 16000
FRAME_SAMPLES = 6400  # 0.4 s, the fake provider's frame
FRAME_BYTES = FRAME_SAMPLES * 2
PATH = "/v1/audio/transcriptions"


# ---------------------------------------------------------------- settings


def settings_for(provider: str = "fake", **overrides) -> Settings:
    env = {
        "STT_PROVIDER": provider,
        "STT_ADAPTER_TOKEN": TOKEN,
        "DEEPGRAM_API_KEY": DG_KEY if provider == "deepgram" else "",
        "ELEVENLABS_API_KEY": EL_KEY if provider == "elevenlabs" else "",
    }
    return dataclasses.replace(Settings.from_env(env), **overrides)


# ---------------------------------------------------------------- audio


def make_wav(pcm: bytes, *, rate: int = SAMPLE_RATE, channels: int = 1, bits: int = 16, fmt: int = 1) -> bytes:
    """A canonical 44-byte-header WAV, the same layout as the engine's float32ToWav."""
    block = channels * bits // 8
    header = (
        b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVE"
        + b"fmt " + struct.pack("<IHHIIHH", 16, fmt, channels, rate, rate * block, block, bits)
        + b"data" + struct.pack("<I", len(pcm))
    )
    return header + pcm


def tone_pcm(seconds: float, freq: float = 440.0, amp: int = 8000) -> bytes:
    n = int(seconds * SAMPLE_RATE)
    return struct.pack(f"<{n}h", *(int(amp * math.sin(2 * math.pi * freq * i / SAMPLE_RATE)) for i in range(n)))


def silence_pcm(seconds: float) -> bytes:
    return b"\x00\x00" * int(seconds * SAMPLE_RATE)


def speech_frame(index: int) -> bytes:
    """0.4 s of deterministic non-silent noise; the content depends only on `index`."""
    rng = random.Random(index * 7919 + 13)
    return struct.pack(f"<{FRAME_SAMPLES}h", *(rng.randint(-3000, 3000) for _ in range(FRAME_SAMPLES)))


def silence_frame() -> bytes:
    return b"\x00\x00" * FRAME_SAMPLES


def script_frames(script: str) -> list[bytes]:
    """'S' = a speech frame (unique per position), '_' = a silent frame."""
    return [speech_frame(i) if ch == "S" else silence_frame() for i, ch in enumerate(script)]


def script_wav(script: str) -> bytes:
    return make_wav(b"".join(script_frames(script)))


# ---------------------------------------------------------------- the engine's request, byte for byte


def engine_multipart(
    wav: bytes,
    *,
    model: str = "whisper-1",
    response_format: str | None = "verbose_json",
    language: str | None = None,
    prompt: str | None = None,
    max_speech: float | None = None,
    min_silence: int | None = None,
    boundary: str = "----FormBoundarylx4k2m9",
) -> tuple[bytes, str]:
    """Reproduce `transcription-client.ts` sendRequest(): same parts, same order, same CRLFs."""

    def field(name: str, value: str) -> bytes:
        return f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()

    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="audio.wav"\r\n'
        f"Content-Type: audio/wav\r\n\r\n".encode(),
        wav,
        b"\r\n",
        field("model", model),
    ]
    if response_format is not None:
        parts.append(field("response_format", response_format))
    if language:
        parts.append(field("language", language))
    parts.append(field("timestamp_granularities", "word"))
    if max_speech is not None:
        parts.append(field("max_speech_duration_s", str(max_speech)))
    if min_silence is not None:
        parts.append(field("min_silence_duration_ms", str(min_silence)))
    if prompt:
        parts.append(field("prompt", prompt))
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def post_transcription(client, wav: bytes, *, token: str | None = TOKEN, headers: dict | None = None, **kw):
    body, ctype = engine_multipart(wav, **kw)
    hdrs = {"Content-Type": ctype}
    if token is not None:
        hdrs["Authorization"] = f"Bearer {token}"
    hdrs.update(headers or {})
    return client.post(PATH, content=body, headers=hdrs)


# ---------------------------------------------------------------- canned provider payloads


def deepgram_json(
    words: Sequence[tuple],
    *,
    duration: float | None = 2.0,
    detected_language: str | None = None,
    language_confidence: float | None = None,
    with_utterances: bool = True,
) -> dict:
    """words: (punctuated, start, end) or (punctuated, start, end, confidence)."""
    dg_words = []
    for w in words:
        confidence = w[3] if len(w) > 3 else 0.97
        dg_words.append(
            {"word": w[0].strip(".,?!").lower(), "punctuated_word": w[0], "start": w[1], "end": w[2], "confidence": confidence}
        )
    channel: dict = {
        "alternatives": [{"transcript": " ".join(w[0] for w in words), "confidence": 0.98, "words": dg_words}]
    }
    if detected_language:
        channel["detected_language"] = detected_language
    if language_confidence is not None:
        channel["language_confidence"] = language_confidence
    results: dict = {"channels": [channel]}
    if with_utterances and words:
        results["utterances"] = [
            {"start": words[0][1], "end": words[-1][2], "transcript": " ".join(w[0] for w in words), "words": dg_words}
        ]
    metadata: dict = {"request_id": "11111111-2222-3333-4444-555555555555"}
    if duration is not None:
        metadata["duration"] = duration
    return {"metadata": metadata, "results": results}


def elevenlabs_json(words: Sequence[tuple], *, language_code: str = "eng", language_probability: float = 0.99) -> dict:
    items: list[dict] = []
    for i, w in enumerate(words):
        if i:
            items.append({"text": " ", "start": words[i - 1][2], "end": w[1], "type": "spacing", "speaker_id": None})
        logprob = w[3] if len(w) > 3 else -0.02
        items.append({"text": w[0], "start": w[1], "end": w[2], "type": "word", "speaker_id": None, "logprob": logprob})
    if words:
        items.append({"text": "(laughter)", "start": words[-1][2], "end": words[-1][2] + 0.2, "type": "audio_event"})
    return {
        "language_code": language_code,
        "language_probability": language_probability,
        "text": " ".join(w[0] for w in words),
        "words": items,
    }


# ---------------------------------------------------------------- provider transport doubles


class Script:
    """An httpx.MockTransport handler that plays back a list of responses (or exceptions) and records requests."""

    def __init__(self, *steps: httpx.Response | Exception | Callable[[httpx.Request], httpx.Response]):
        self._steps = list(steps)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        index = min(len(self.requests) - 1, len(self._steps) - 1)
        step = self._steps[index]
        if isinstance(step, Exception):
            raise step
        if callable(step):
            return step(request)
        return step

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


def json_response(payload, status: int = 200, headers: dict | None = None) -> httpx.Response:
    return httpx.Response(status, json=payload, headers=headers)


class Sleeper:
    """Injected in place of asyncio.sleep: records the delays instead of waiting."""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)
