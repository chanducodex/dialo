"""Deterministic offline provider for tests and local runs. No network, no key.

It is content-addressed: audio is cut into 0.4 s frames and each non-silent frame becomes one word chosen
by hashing the frame's bytes. The same audio therefore gives the same words at any window offset, and a
longer window extends a shorter one, just like a real recogniser, which is what the replay tests rely on.
A word is followed by a period when the next frame is silent, and a word after a silent frame is capitalised,
so formatting depends only on neighbouring audio, never on where the window happens to start.
The last word of a window has no period until more audio arrives, mimicking real tail instability.
"""

from __future__ import annotations

import hashlib
from array import array

from ..models import Transcript, Word
from ..wavcheck import SAMPLE_RATE, pcm_data

FRAME_S = 0.4
FRAME_BYTES = int(FRAME_S * SAMPLE_RATE) * 2
SILENCE_PEAK = 200  # int16 amplitude below which a frame counts as silence
VOCABULARY = (
    "the", "meeting", "starts", "with", "a", "quick", "review", "of", "budget", "and", "timeline", "we", "agree",
    "on", "next", "steps", "for", "customer", "onboarding", "this", "week", "please", "share", "notes", "after",
    "call", "team", "plan", "ready", "launch", "date", "risk", "owner", "update", "status", "green", "amber",
    "pipeline", "forecast", "quarter", "revenue", "target", "product", "demo", "feedback", "action", "item",
    "follow", "up", "schedule", "another", "session", "tomorrow", "morning", "afternoon", "decision", "approved",
    "pending", "review", "contract", "pricing", "support", "roadmap", "priority",
)


def _is_silent(frame: bytes) -> bool:
    samples = array("h")
    samples.frombytes(frame[: len(frame) - len(frame) % 2])
    if not samples:
        return True
    peak = max(max(samples), -min(samples))
    return peak < SILENCE_PEAK


class FakeProvider:
    name = "fake"
    hosted = False
    model = "fake"

    async def transcribe(self, wav: bytes, *, language: str | None, duration_s: float) -> Transcript:
        pcm = pcm_data(wav)
        frames = [pcm[i : i + FRAME_BYTES] for i in range(0, len(pcm), FRAME_BYTES)]
        frames = [f for f in frames if len(f) >= FRAME_BYTES // 2]
        words: list[Word] = []
        for index, frame in enumerate(frames):
            if _is_silent(frame):
                continue
            token = VOCABULARY[hashlib.sha256(frame).digest()[0] % len(VOCABULARY)]
            if index > 0 and _is_silent(frames[index - 1]):
                token = token.capitalize()
            followed_by_silence = index + 1 < len(frames) and _is_silent(frames[index + 1])
            if followed_by_silence:
                token += "."
            words.append(Word(token, round(index * FRAME_S, 3), round(min((index + 1) * FRAME_S, duration_s), 3), 0.99))
        return Transcript(words=tuple(words), language=language or "en", duration=duration_s)
