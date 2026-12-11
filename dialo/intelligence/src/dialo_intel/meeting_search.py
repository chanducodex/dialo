"""Search inside transcripts: turn the engine's hits into results grouped by meeting, with the matching
words highlighted and a link to that moment of the recording.

The engine searches only the caller's own transcripts. Colleagues' meetings the person may read are
searched one meeting at a time with the owner's key (see web_meeting_extras), so a hit can never come
from a meeting the person isn't allowed to open. The engine's own snippet is HTML built from raw
transcript text, so it is never used: the excerpt is cut and escaped here, then marked.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from markupsafe import Markup, escape

from dialo_intel.call_stats import clock
from dialo_intel.engine_client import meeting_ref
from dialo_intel.meeting_view import display_title
from dialo_intel.segment_time import offset_seconds
from dialo_intel.sharing import meeting_time

TERM = re.compile(r'"([^"]*)"|(\S+)')
MAX_TERMS = 10
EXCERPT_WIDTH = 240


@dataclass(frozen=True)
class Hit:
    seconds: int
    clock: str
    speaker: str
    excerpt: Markup
    text: str = ""                # the line as said, for answering from the moment (the excerpt is cut and marked)


@dataclass(frozen=True)
class MeetingResult:
    meeting_id: int
    title: str
    platform: str
    when: datetime | None
    recorded_by: str
    hits: tuple[Hit, ...]
    named: bool = True            # False when `title` is the untitled label: a person never named the meeting


def query_terms(query: str) -> tuple[str, ...]:
    """The words and "quoted phrases" to highlight: `or` and `-excluded` terms are left out."""
    terms: list[str] = []
    for phrase, word in TERM.findall(query or ""):
        term = (phrase or word).strip().lower()
        if len(term) < 2 or term == "or" or term.startswith("-") or term in terms:
            continue
        terms.append(term)
    return tuple(terms[:MAX_TERMS])


def _spans(text: str, terms: tuple[str, ...]) -> list[tuple[int, int]]:
    lower, found = text.lower(), []
    for term in terms:
        start = lower.find(term)
        while start != -1:
            found.append((start, start + len(term)))
            start = lower.find(term, start + len(term))
    merged: list[tuple[int, int]] = []
    for start, end in sorted(found):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def highlight(text: str, terms: tuple[str, ...], width: int = EXCERPT_WIDTH) -> Markup:
    """An excerpt around the first match, escaped, with every term wrapped in <mark>."""
    raw = text or ""
    lower = raw.lower()
    first = min((lower.find(t) for t in terms if lower.find(t) >= 0), default=0)
    start = max(0, first - width // 3)
    end = min(len(raw), start + width)
    piece = raw[start:end]
    parts, position = [], 0
    for span_start, span_end in _spans(piece, terms):
        parts.append(escape(piece[position:span_start]))
        parts.append(Markup("<mark>") + escape(piece[span_start:span_end]) + Markup("</mark>"))
        position = span_end
    parts.append(escape(piece[position:]))
    body = Markup("").join(parts)
    return (Markup("…") if start > 0 else Markup("")) + body + (Markup("…") if end < len(raw) else Markup(""))


def _hit(raw: dict, terms: tuple[str, ...], meeting_start: float | None = None) -> Hit:
    seconds = int(offset_seconds(raw.get("start"), meeting_start))     # clock time becomes time into the meeting
    return Hit(seconds=seconds, clock=clock(seconds * 1000), speaker=str(raw.get("speaker") or "").strip(),
               excerpt=highlight(str(raw.get("text") or ""), terms), text=str(raw.get("text") or ""))


def group_hits(raw_hits: list[dict], rows: dict[int, dict], terms: tuple[str, ...],
               recorded_by: Callable[[dict], str], per_meeting: int = 3) -> list[MeetingResult]:
    """Results per meeting, in the engine's rank order. Hits for meetings not in `rows` (the meetings the
    person may read) are dropped."""
    order: list[int] = []
    grouped: dict[int, list[Hit]] = {}
    for raw in raw_hits:
        try:
            meeting_id = int(raw.get("meeting_db_id"))
        except (TypeError, ValueError):
            continue
        if meeting_id not in rows:
            continue
        if meeting_id not in grouped:
            order.append(meeting_id)
            grouped[meeting_id] = []
        if len(grouped[meeting_id]) < per_meeting:
            started = meeting_ref(rows[meeting_id]).started_at
            grouped[meeting_id].append(_hit(raw, terms, started.timestamp() if started else None))
    results = []
    for meeting_id in order:
        row = rows[meeting_id]
        ref = meeting_ref(row)
        when = ref.started_at or meeting_time(row)
        results.append(MeetingResult(meeting_id=meeting_id, title=display_title(ref.title, ref.platform, when),
                                     platform=ref.platform, when=when, recorded_by=recorded_by(row),
                                     hits=tuple(grouped[meeting_id]), named=bool((ref.title or "").strip())))
    return results
