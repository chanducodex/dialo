"""Teams live captions recorded by the Dialo bot.

The bot (with Teams captions switched on) writes each settled caption to
/tmp/captured-signal/*.captions.jsonl inside its container. Teams rewrites a caption a few times
while it refines it ("1st" -> "first", punctuation, more words), so a record that follows the
previous one from the same speaker within a few seconds, and starts the same way, is a newer
version of the same utterance: only the last version is kept.
"""
from __future__ import annotations

import json
import re
from difflib import SequenceMatcher
from typing import Iterable

from dialo_intel.models import Line

REFINEMENT_GAP_MS = 4000          # refinements of one caption arrive within a few seconds
PREFIX_SIMILARITY = 0.75
ORDINALS = {"1st": "first", "2nd": "second", "3rd": "third", "4th": "fourth", "5th": "fifth"}


def _normalise(text: str) -> str:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return " ".join(ORDINALS.get(w, w) for w in words)


def is_refinement(previous: str, current: str) -> bool:
    """True if `current` reads as a refined version of `previous` (same opening, maybe longer)."""
    old, new = _normalise(previous), _normalise(current)
    if not old or not new:
        return False
    if new.startswith(old) or old.startswith(new):
        return True
    overlap = min(len(old), len(new))
    return SequenceMatcher(None, old[:overlap], new[:overlap]).ratio() >= PREFIX_SIMILARITY


def collapse_captions(records: Iterable[dict]) -> list[Line]:
    """Turn raw caption records into one Line per utterance (its final refinement)."""
    lines: list[Line] = []
    current: dict | None = None
    for record in records:
        text = (record.get("text") or "").strip()
        if record.get("type") != "caption" or not text:
            continue
        speaker = record.get("name") or "Unknown speaker"
        at = int(record.get("t") or 0)
        if (current is not None and current["speaker"] == speaker
                and at - current["last_at"] <= REFINEMENT_GAP_MS and is_refinement(current["text"], text)):
            current = {**current, "text": text, "last_at": at}
            continue
        if current is not None:
            lines.append(Line(speaker=current["speaker"], text=current["text"], start_ms=current["start"]))
        current = {"speaker": speaker, "text": text, "start": at, "last_at": at}
    if current is not None:
        lines.append(Line(speaker=current["speaker"], text=current["text"], start_ms=current["start"]))
    return lines


def parse_jsonl(text: str) -> list[dict]:
    records = []
    for raw in text.splitlines():
        raw = raw.strip()
        if not raw.startswith("{"):
            continue
        try:
            record = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records
