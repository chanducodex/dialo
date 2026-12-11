"""Turn a word list into sentence-sized segments.

The engine's confirm loop needs segments: it maps the confirmed word prefix back to whole segments, so
one big segment per window could never be partly confirmed. The rule is causal, which is what makes it
stable across the engine's growing, overlapping windows: whether a boundary falls before word i depends
only on words up to i. A longer window therefore never re-cuts a segment that a shorter one closed.

A boundary falls
  * after a word ending in terminal punctuation (not an abbreviation or an initial),
  * before a word that follows a pause longer than `pause_s`,
  * before a word that would stretch the segment beyond `max_segment_s`.
"""

from __future__ import annotations

import re
import string
from collections.abc import Sequence

from .models import Segment, Word

_TERMINALS = ".?!…。？！"
_CLOSERS = "\"')]}”’»"
_ABBREVIATIONS = frozenset(
    {"mr.", "mrs.", "ms.", "dr.", "prof.", "sr.", "jr.", "st.", "vs.", "e.g.", "i.e.", "u.s.", "u.k.", "no.", "inc.", "ltd."}
)
_INITIAL = re.compile(r"[A-Za-z]\.")
_STRIP = string.punctuation + "¿¡…“”‘’。？！，、"


def is_sentence_end(token: str) -> bool:
    core = token.rstrip(_CLOSERS)
    if not core or core[-1] not in _TERMINALS:
        return False
    return core.lower() not in _ABBREVIATIONS and not _INITIAL.fullmatch(core)


def normalize_word(token: str, style: str) -> str:
    """`plain` removes casing and edge punctuation so windows that differ only in formatting still agree."""
    if style == "plain":
        return token.lower().strip(_STRIP)
    return token


def build_segments(
    words: Sequence[Word],
    *,
    pause_s: float = 0.8,
    max_segment_s: float = 15.0,
    text_style: str = "punctuated",
) -> list[Segment]:
    segments: list[Segment] = []
    current: list[Word] = []

    def close() -> None:
        kept = tuple(
            Word(norm, w.start, w.end, w.probability)
            for w in current
            if (norm := normalize_word(w.word, text_style))
        )
        if kept:
            segments.append(Segment(words=kept))
        current.clear()

    for word in words:
        if current:
            gap = round(word.start - current[-1].end, 3)
            if gap > pause_s or (word.end - current[0].start) > max_segment_s:
                close()
        current.append(word)
        if is_sentence_end(word.word):
            close()
    close()
    return segments
