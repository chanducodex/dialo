"""A meeting's notes as a file to keep or print: Markdown, and the print-friendly page (templates/notes_print.html).

Both are the notes as people left them (notes_overlay): edited text, who edited it, items people added or removed,
and which action items are ticked off. Times are in the reader's own zone.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import tzinfo
from typing import Callable

from dialo_intel.meeting_view import stored_title
from dialo_intel.models import StoredAnalysis
from dialo_intel.notes_overlay import apply, notes_state
from dialo_intel.notes_overlay_store import Edit, Overlay
from dialo_intel.user_tz import format_local

WHEN = "%d %b %Y, %H:%M"


@dataclass(frozen=True)
class ExportItem:
    task: str
    owner: str
    due: str
    done: bool
    note: str                        # "Edited by Asha Rao" or "Added by Asha Rao", else ""


@dataclass(frozen=True)
class NotesExport:
    title: str
    when: str
    meeting_type: str
    summary: str
    summary_note: str
    key_points: tuple[str, ...]
    decisions: tuple[str, ...]
    items: tuple[ExportItem, ...]
    next_steps: tuple[str, ...]
    risks: tuple[str, ...]
    footer: str


def _edited(edit: Edit | None, verb: str, zone: tzinfo) -> str:
    return f"{verb} by {edit.by}, {format_local(edit.at, zone, WHEN)}" if edit else ""


def build_export(stored: StoredAnalysis, overlay: Overlay, done_of: Callable[[list[str]], frozenset],
                 zone: tzinfo) -> NotesExport:
    """`stored` is the report as Claude wrote it; the overlay's edits are laid over it here."""
    shown = apply(stored, overlay)
    a, state = shown.analysis, notes_state(stored, overlay, done_of)
    items = tuple(ExportItem(s.row.item.task, s.row.item.owner, s.row.item.due, s.done,
                             _edited(s.row.edit, "Added" if s.row.added else "Edited", zone)) for s in state.items)
    risks = tuple(f"{r.flag}: {r.impact}" if r.impact else r.flag for r in a.risk_flags)
    footer = (f"Notes by Dialo from the {stored.transcript_source} transcript, analysed "
              f"{format_local(stored.analyzed_at, zone, WHEN)}.")
    return NotesExport(title=stored_title(stored, zone), when=format_local(stored.meeting.started_at, zone, WHEN),
                       meeting_type=a.meeting_type, summary=a.summary,
                       summary_note=_edited(state.summary, "Edited", zone), key_points=tuple(a.key_points),
                       decisions=tuple(a.decisions), items=items, next_steps=tuple(a.next_steps), risks=risks,
                       footer=footer)


def _line(text: str) -> str:
    return " ".join((text or "").split())


def _list(title: str, entries: tuple[str, ...]) -> list[str]:
    return [f"## {title}", "", *(f"- {_line(e)}" for e in entries), ""] if entries else []


def _item(item: ExportItem) -> str:
    parts = [_line(item.task)] + ([_line(item.owner)] if item.owner else []) + \
        ([f"due {_line(item.due)}"] if item.due else [])
    note = f" _({item.note})_" if item.note else ""
    return f"- [{'x' if item.done else ' '}] {' — '.join(parts)}{note}"


def to_markdown(notes: NotesExport) -> str:
    head = [f"# {_line(notes.title)}", "", " · ".join(p for p in (notes.when, notes.meeting_type) if p), ""]
    summary = ["## Summary", "", notes.summary.strip(), ""] + ([f"_{notes.summary_note}_", ""] if notes.summary_note
                                                                else [])
    items = ["## Action items", "", *(_item(i) for i in notes.items), ""] if notes.items else []
    body = (head + summary + _list("Key points", notes.key_points) + _list("Decisions", notes.decisions) + items
            + _list("Next steps", notes.next_steps) + _list("Risks", notes.risks))
    return "\n".join([*body, "---", notes.footer, ""])
