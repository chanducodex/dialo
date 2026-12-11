"""Build the OpenAI-shaped `verbose_json` the engine's TranscriptionClient reads."""

from __future__ import annotations

from typing import Any

from .config import Settings
from .models import Segment, Transcript, Word
from .segmenter import build_segments


def _word_json(word: Word) -> dict[str, Any]:
    out: dict[str, Any] = {"word": word.word, "start": round(word.start, 3), "end": round(word.end, 3)}
    if word.probability is not None:
        out["probability"] = round(word.probability, 4)
    return out


def _segment_json(index: int, segment: Segment) -> dict[str, Any]:
    return {
        "id": index,
        "start": round(segment.start, 3),
        "end": round(segment.end, 3),
        "text": segment.text,
        "words": [_word_json(w) for w in segment.words],
    }


def resolve_language(request_language: str | None, transcript: Transcript, settings: Settings) -> str:
    """Echo the pinned language; otherwise the provider's detection; otherwise the client's `unknown` sentinel."""
    if settings.language_mode == "pinned":
        return request_language or transcript.language or "unknown"
    return transcript.language or request_language or "unknown"


def build_verbose_json(
    transcript: Transcript, *, request_language: str | None, wav_duration_s: float, settings: Settings
) -> dict[str, Any]:
    duration = round(transcript.duration or wav_duration_s, 3)
    segments = [
        _segment_json(i, s)
        for i, s in enumerate(
            build_segments(
                transcript.words,
                pause_s=settings.segment_pause_seconds,
                max_segment_s=settings.segment_max_seconds,
                text_style=settings.text_style,
            )
        )
    ]
    if segments:
        text = " ".join(s["text"].strip() for s in segments)
    elif transcript.text and not transcript.words:
        # The provider gave text but no word timings: one segment spanning the window is the honest fallback.
        text = transcript.text
        segments = [{"id": 0, "start": 0.0, "end": duration, "text": " " + text, "words": []}]
    else:
        text = ""
    out: dict[str, Any] = {
        "text": text,
        "language": resolve_language(request_language, transcript, settings),
        "duration": duration,
        "segments": segments,
    }
    if transcript.language_probability is not None:
        out["language_probability"] = round(transcript.language_probability, 4)
    return out
