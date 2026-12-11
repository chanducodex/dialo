"""People's edits (notes_overlay_store) laid over a stored analysis, wherever the notes are used: the meeting page,
Home, Accounts, the digest, Dialo AI's material, exports, the recap email and the HubSpot payload.

`edited` and `edited_all` give the notes as people left them; `outbound` also says who edited them, for copies that
leave Dialo (the recap email, HubSpot). With no overlay store wired (`service.notes_overlay` is None) the notes are
returned as Claude wrote them.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterable

from dialo_intel.accounts_view import MeetingFact, action_key
from dialo_intel.models import ActionItem, FollowUpEmail, StoredAnalysis
from dialo_intel.notes_overlay_store import Edit, NotesOverlayStore, Overlay


def item_key(stored: StoredAnalysis, item: ActionItem) -> str:
    """The key of an action item as shown in this report (the same key Accounts, the digest and Home use)."""
    return action_key(MeetingFact(stored=stored, row=None), item)


@dataclass(frozen=True)
class ItemRow:
    part: str                        # what an edit of it is saved as ("item:<key>" or "added:<n>")
    item: ActionItem                 # as shown, with any edit
    edit: Edit | None
    original: ActionItem | None      # Claude's item; None for one someone added

    @property
    def added(self) -> bool:
        return self.original is None

    @property
    def ref(self) -> str:
        """The part as it appears in an address: Claude's item by its key, an added one as 'added-<n>'."""
        kind, name = self.part.split(":", 1)
        return name if kind == "item" else f"added-{name}"


def part_of(ref: str) -> str:
    """`ItemRow.ref` back to the part name."""
    return f"added:{ref[6:]}" if ref.startswith("added-") else f"item:{ref}"


def _changed(original: ActionItem, value: dict) -> ActionItem:
    return ActionItem(owner=value.get("owner", original.owner), task=value.get("task", original.task),
                      due=value.get("due", original.due), quote=original.quote)


def item_rows(stored: StoredAnalysis, overlay: Overlay) -> tuple[tuple[ItemRow, ...], tuple[ItemRow, ...]]:
    """(the action items shown, Claude's items someone removed). `stored` is the report as Claude wrote it."""
    shown, removed = [], []
    for original in stored.analysis.action_items:
        part = f"item:{item_key(stored, original)}"
        edit = overlay.part(part)
        if edit is not None and edit.value.get("removed"):
            removed.append(ItemRow(part, original, edit, original))
        else:
            shown.append(ItemRow(part, _changed(original, edit.value) if edit else original, edit, original))
    for edit in overlay.added:
        shown.append(ItemRow(edit.part, ActionItem(owner=edit.value.get("owner", ""), task=edit.value.get("task", ""),
                                                   due=edit.value.get("due", ""), quote=""), edit, None))
    return tuple(shown), tuple(removed)


def _names(names: tuple[str, ...]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def apply(stored: StoredAnalysis, overlay: Overlay, mark: bool = False) -> StoredAnalysis:
    """The report with people's edits. `mark`: end the summary with who edited the notes (for copies that leave
    Dialo). The stored report itself is never changed."""
    if not overlay.edits:
        return stored
    a = stored.analysis
    summary = overlay.summary.value.get("text", a.summary) if overlay.summary else a.summary
    if mark and overlay.note_editors:
        summary = f"{summary} (Edited by {_names(overlay.note_editors)}.)"
    draft = overlay.followup
    mail = (FollowUpEmail(subject=draft.value.get("subject", ""), body=draft.value.get("body", "")) if draft
            else a.follow_up_email)
    shown, _removed = item_rows(stored, overlay)
    analysis = a.model_copy(update={"summary": summary, "action_items": [r.item for r in shown],
                                    "follow_up_email": mail})
    return stored.model_copy(update={"analysis": analysis})


# ---- the notes as people left them ----------------------------------------------------------------------------------
def overlay_store(service) -> NotesOverlayStore | None:
    return getattr(service, "notes_overlay", None)


def edited(service, stored: StoredAnalysis | None, mark: bool = False) -> StoredAnalysis | None:
    store = overlay_store(service)
    if stored is None or store is None or stored.meeting.meeting_id is None:
        return stored
    return apply(stored, store.get(stored.meeting.meeting_id), mark)


def outbound(service, stored: StoredAnalysis | None) -> StoredAnalysis | None:
    """The notes for a copy that leaves Dialo: the edits, and who made them."""
    return edited(service, stored, mark=True)


def edited_all(service, analyses: Iterable[StoredAnalysis]) -> list[StoredAnalysis]:
    reports = list(analyses)
    store = overlay_store(service)
    if store is None or not reports:
        return reports
    overlays = store.for_meetings(s.meeting.meeting_id for s in reports)
    return [apply(s, overlays[s.meeting.meeting_id]) if s.meeting.meeting_id in overlays else s for s in reports]


# ---- the meeting page's notes ---------------------------------------------------------------------------------------
@dataclass(frozen=True)
class ShownItem:
    row: ItemRow
    key: str                         # its done key
    done: bool


@dataclass(frozen=True)
class NotesState:
    summary: Edit | None
    items: tuple[ShownItem, ...]
    removed: tuple[ItemRow, ...]


def notes_state(stored: StoredAnalysis, overlay: Overlay, done_of: Callable[[list[str]], frozenset]) -> NotesState:
    """What the meeting page shows about people's edits: who edited the summary, each item with its tick box, and
    Claude's items someone removed. `stored` is the report as Claude wrote it."""
    shown, removed = item_rows(stored, overlay)
    keys = [item_key(stored, r.item) for r in shown]
    done = done_of(keys) if keys else frozenset()
    return NotesState(overlay.summary, tuple(ShownItem(r, k, k in done) for r, k in zip(shown, keys)), removed)
