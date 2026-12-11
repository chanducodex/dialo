"""What one live-notes pass sends Claude, within a budget: the lines said since the last pass and the notes so far
(never the whole transcript again), plus the meeting's agenda. And the rule that keeps live guidance steady: a topic
or agenda item, once covered, stays covered whatever a later pass says. Pure."""
from __future__ import annotations

import json

from dialo_intel.models import Line

MAX_PASS_CHARS = 32_000                # everything on standard input for one pass (about 8k tokens)
MAX_PREVIOUS_CHARS = 12_000            # the notes so far; longer notes go with shorter quotes, at worst the summary
QUOTE_CUTS = (240, 120, 60)            # how short the notes' quotes get, step by step, to fit MAX_PREVIOUS_CHARS
OVERLAP_LINES = 4                      # the transcript is in time order and a line can be confirmed late, so the
                                       # last few lines of the previous update go again
FIRST_LABEL = "MEETING TRANSCRIPT SO FAR ([mm:ss] Speaker: words)"
NEW_LABEL = ("NEW TRANSCRIPT LINES SINCE THE LAST UPDATE (the first few may repeat the end of the last update; "
             "[mm:ss] Speaker: words)")
PREVIOUS_LABEL = "PREVIOUS NOTES (JSON; what you wrote at the last update)"
AGENDA_LABEL = "AGENDA ITEMS (numbered; from the calendar invite or the prep brief)"


def stamped(lines: list[Line]) -> list[str]:
    """'[mm:ss] Speaker: words' for each line, timed from the call's first line (as `render_for_prompt` does)."""
    if not lines:
        return []
    origin = lines[0].start_ms
    out = []
    for line in lines:
        seconds = max(0, (line.start_ms - origin) // 1000)
        out.append(f"[{seconds // 60:02d}:{seconds % 60:02d}] {line.speaker}: {' '.join(line.text.split())}")
    return out


def _tail(rows: list[str], room: int) -> str:
    """The latest rows that fit in `room` characters, whole rows only."""
    kept, used = [], 0
    for row in reversed(rows):
        if used + len(row) + 1 > room:
            break
        kept.append(row)
        used += len(row) + 1
    return "\n".join(reversed(kept))


def _cut(quote: str, size: int) -> str:
    """The quote's first words, at most `size` characters: still words copied from the transcript."""
    return quote if len(quote) <= size else (quote[:size].rsplit(" ", 1)[0] or quote[:size])


def _short_quotes(notes: dict, size: int) -> dict:
    return {key: [{**item, "quote": _cut(item["quote"], size)} if isinstance(item, dict) and "quote" in item else item
                  for item in value] if isinstance(value, list) else value
            for key, value in notes.items()}


def previous_json(notes) -> str:
    """The notes so far for the next pass, without the coverage lists (those are kept by `keep_settled`). Notes too
    long for MAX_PREVIOUS_CHARS keep every item with shorter quotes, and only at worst go as their summary."""
    if notes is None:
        return ""
    full = notes.model_dump_json(exclude={"covered", "agenda_covered"})
    if len(full) <= MAX_PREVIOUS_CHARS:
        return full
    data = notes.model_dump(exclude={"covered", "agenda_covered"})
    for size in QUOTE_CUTS:
        shorter = json.dumps(_short_quotes(data, size), ensure_ascii=False, separators=(",", ":"))
        if len(shorter) <= MAX_PREVIOUS_CHARS:
            return shorter
    return notes.model_dump_json(include={"summary"})[:MAX_PREVIOUS_CHARS]


def material(rows: list[str], seen: int, previous: str, agenda: tuple[str, ...]) -> str:
    """Standard input for one pass: the agenda, the previous notes, then the lines since the last pass (and the
    OVERLAP_LINES before them), the newest that still fit."""
    parts = []
    if agenda:
        parts.append(f"{AGENDA_LABEL}:\n" + "\n".join(f"{n}. {item}" for n, item in enumerate(agenda, start=1)))
    if previous:
        parts.append(f"{PREVIOUS_LABEL}:\n{previous}")
    start = max(0, seen - OVERLAP_LINES) if previous and 0 <= seen <= len(rows) else 0
    label = NEW_LABEL if previous else FIRST_LABEL
    head = "\n\n".join(parts + [f"{label}:\n"])
    return head + _tail(rows[start:], max(0, MAX_PASS_CHARS - len(head)))


def keep_settled(previous, fresh):
    """`fresh` with every topic and agenda item `previous` had covered still covered (with its first quote)."""
    if previous is None:
        return fresh
    topics = {c.topic for c in previous.covered}
    keys = {h.key for h in previous.agenda_covered}
    return fresh.model_copy(update={
        "covered": [*previous.covered, *(c for c in fresh.covered if c.topic not in topics)],
        "agenda_covered": [*previous.agenda_covered, *(h for h in fresh.agenda_covered if h.key not in keys)]})
