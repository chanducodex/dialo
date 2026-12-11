"""Provider-neutral transcript types. Immutable: every step returns new values."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Word:
    word: str
    start: float
    end: float
    probability: float | None = None


@dataclass(frozen=True, slots=True)
class Transcript:
    """What a provider adapter returns for one audio window."""

    words: tuple[Word, ...]
    language: str | None = None
    language_probability: float | None = None
    duration: float | None = None
    text: str = ""  # the provider's own full text, used only when it gave no word timings


@dataclass(frozen=True, slots=True)
class Segment:
    words: tuple[Word, ...]

    @property
    def start(self) -> float:
        return self.words[0].start

    @property
    def end(self) -> float:
        return self.words[-1].end

    @property
    def text(self) -> str:
        """Whisper convention: a leading space, words joined by single spaces."""
        return " " + " ".join(w.word for w in self.words)
