"""What a playlist shows one reader.

Every item is checked against the reader's own access to its meeting (MeetingAccess, which respects private
meetings), each meeting once and all of them side by side within a deadline. A reader's answers are kept for a minute
(RecentAccess), so opening playlists again soon after doesn't ask the engine again. An item the reader may open shows
its meeting's title, the moment and the curator's note, with a link that starts the recording there. Any other item
shows only that it is unavailable (or, when its check ran past the deadline, that it couldn't be checked): no title,
no note, no link.
"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from dialo_intel import meeting_view as view
from dialo_intel.call_stats import clock
from dialo_intel.engine_fanout import fan_out
from dialo_intel.playlists_store import Item

ACCESS_DEADLINE_S = 8.0            # an access check still running then is shown as not checked, for this page view
ACCESS_KEPT_S = 60.0               # a reader's access answers stand this long before the engine is asked again
MAX_KEPT = 4000                    # access answers kept, for everyone together
UNTITLED = "Untitled meeting"
OPEN, CLOSED, LATE = "open", "closed", "late"


@dataclass(frozen=True)
class Entry:
    item: Item
    available: bool
    title: str = ""
    link: str = ""
    moment: str = ""
    added_by: str = ""
    checked: bool = True           # False: the access check didn't finish in time (unavailable for this view only)


def moment_label(item: Item) -> str:
    if item.kind == "clip":
        return f"Clip {clock(item.start_s * 1000)}–{clock(item.end_s * 1000)}"
    if item.kind == "moment":
        return f"From {clock(item.start_s * 1000)}"
    return "Whole meeting"


def moment_link(item: Item) -> str:
    """The meeting page, starting the recording at the moment (?t=, as transcript search links do)."""
    base = f"/meetings/{item.meeting_id}"
    return f"{base}?t={item.start_s:g}" if item.start_s is not None else base


class RecentAccess:
    """Each reader's access answers, per meeting, for ACCESS_KEPT_S seconds. Kept server-side per person and role (a
    new role asks afresh), and only for checks that answered: a late check, or one that raised, is asked again next
    time."""

    def __init__(self, keep_s: float = ACCESS_KEPT_S, size: int = MAX_KEPT,
                 now: Callable[[], float] = time.monotonic) -> None:
        self.keep_s, self.size, self._now = keep_s, size, now
        self._kept: dict[tuple, tuple[float, str]] = {}
        self._lock = threading.Lock()

    def known(self, user, meeting_ids: list[int]) -> dict[int, str]:
        now = self._now()
        with self._lock:
            found = {m: self._kept.get((user.id, user.role, m)) for m in meeting_ids}
        return {m: kept[1] for m, kept in found.items() if kept is not None and kept[0] > now}

    def keep(self, user, answers: dict[int, str]) -> None:
        now = self._now()
        added = {(user.id, user.role, m): (now + self.keep_s, state) for m, state in answers.items()}
        with self._lock:
            kept = {**{k: v for k, v in self._kept.items() if v[0] > now}, **added}
            self._kept = dict(sorted(kept.items(), key=lambda pair: pair[1][0])[-self.size:])


def _still_open(access, known: dict[int, str]) -> dict[int, str]:
    """Kept answers, less an OPEN one for a meeting that is private now: that one is asked again, in full."""
    if OPEN not in known.values():
        return known
    private = access.private.private_ids()
    return {m: state for m, state in known.items() if state != OPEN or m not in private}


def readable(access, user, meeting_ids, recent: RecentAccess | None = None) -> dict[int, str]:
    """Whether this person may open each meeting (OPEN or CLOSED), each meeting asked once and all side by side; a
    check that fails counts as CLOSED, one still running at the deadline is LATE. With `recent`, an answer from the
    last ACCESS_KEPT_S seconds stands instead of asking again."""
    unique = sorted({int(m) for m in meeting_ids})
    known = _still_open(access, recent.known(user, unique)) if recent is not None else {}
    asked = [m for m in unique if m not in known]
    outcomes = fan_out([partial(access.can_read, user, m) for m in asked], deadline_s=ACCESS_DEADLINE_S)
    if recent is not None:
        recent.keep(user, {m: OPEN if o.value else CLOSED for m, o in zip(asked, outcomes) if o.ok})
    return {**known, **{m: LATE if o.late else OPEN if o.ok and o.value else CLOSED for m, o in zip(asked, outcomes)}}


def entries(items: list[Item], user, access, store, names: dict[int, str], tz=None,
            recent: RecentAccess | None = None) -> list[Entry]:
    """The playlist's items as this reader sees them. `store` is Dialo's meeting store (remembered rows, AI titles);
    `names` maps user ids to display names; `recent` keeps the reader's access answers between views."""
    allowed = readable(access, user, [i.meeting_id for i in items], recent)
    open_ids = [m for m, state in allowed.items() if state == OPEN]
    rows, titles = store.meeting_rows(open_ids), store.ai_titles(open_ids)
    return [_entry(i, allowed.get(i.meeting_id, CLOSED), rows, titles, names, tz) for i in items]


def _entry(item: Item, state: str, rows: dict, titles: dict, names: dict[int, str], tz) -> Entry:
    if state != OPEN:
        return Entry(item, False, checked=state != LATE)
    row = rows.get(item.meeting_id)
    title = view.row_title(row, titles, tz) if row else UNTITLED
    return Entry(item, True, title, moment_link(item), moment_label(item), names.get(item.added_by, "a colleague"))
