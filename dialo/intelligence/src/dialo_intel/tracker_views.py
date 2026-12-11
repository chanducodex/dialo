"""What the tracker parts of pages show, worked out from the stores: the trackers on a meeting page, the Dashboard's
Trackers tile, the calls behind one tracker, and the admin page's note about the last scan of past calls.

The web layer decides who may see which reports (web_analytics.readable) and passes only those in.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from dialo_intel import analytics_view as av
from dialo_intel.models import StoredAnalysis
from dialo_intel.tracker_defs import Hit, Tracker
from dialo_intel.tracker_scan import BackfillCounts

SPARK_W, SPARK_H = 120, 28
TREND_DAYS = 90                    # the trend covers eight weeks, whatever period the Dashboard shows


@dataclass(frozen=True)
class MeetingTracker:
    """A tracker and the moments it came up in one meeting."""
    tracker_id: int
    name: str
    category_label: str
    hits: tuple[Hit, ...]


def meeting_trackers(trackers: list[Tracker], hits: list[Hit]) -> list[MeetingTracker]:
    """The enabled trackers that came up, most mentioned first."""
    found = [MeetingTracker(t.id, t.name, t.category_label, tuple(h for h in hits if h.tracker_id == t.id))
             for t in trackers if t.enabled]
    return sorted((m for m in found if m.hits), key=lambda m: (-len(m.hits), m.name.lower()))


def clock(ms: int) -> str:
    whole = max(0, int(ms) // 1000)
    hours, rest = divmod(whole, 3600)
    return f"{hours}:{rest // 60:02d}:{rest % 60:02d}" if hours else f"{rest // 60:02d}:{rest % 60:02d}"


def cue_lines(cues: list[dict]) -> list[dict]:
    """The cue log with each card's moment written out."""
    return [{**c, "label": clock(c["at_ms"])} for c in cues]


# ---- the Dashboard ------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class BoardRow:
    row: av.TrackerRow
    bars: tuple[av.Bar, ...]
    href: str


@dataclass(frozen=True)
class Board:
    rows: tuple[BoardRow, ...]
    days: int
    spark_w: int = SPARK_W
    spark_h: int = SPARK_H


def board(trackers: list[Tracker], counts: dict[int, dict[int, int]], analyses: list[StoredAnalysis],
          filters: av.Filters, reps: list[av.Rep], now: datetime, link) -> Board:
    """The Trackers tile for these reports (already limited to what the person may count) and filters."""
    current, previous = av.select(analyses, filters, reps, now)
    trend, _ = av.select(analyses, av.Filters(TREND_DAYS, filters.rep, filters.product, filters.meeting_type), reps, now)
    rows = av.tracker_rows(trackers, counts, current, previous, trend, now)
    return Board(tuple(BoardRow(r, tuple(av.bar_chart([(start.strftime("%d %b"), n) for start, n in r.weeks],
                                                      SPARK_W, SPARK_H, label_space=0, top_pad=2)),
                                link(f"/analytics/trackers/{r.tracker_id}", filters)) for r in rows), filters.days)


# ---- the calls behind one tracker ------------------------------------------------------------------------------------
@dataclass(frozen=True)
class TrackedCall:
    stored: StoredAnalysis
    owner: str
    hits: tuple[Hit, ...]

    @property
    def first(self) -> Hit:
        return self.hits[0]


def tracked_calls(current: list[StoredAnalysis], hits: dict[int, list[Hit]], reps: list[av.Rep],
                  limit: int = 200) -> list[TrackedCall]:
    """The period's calls where the tracker came up, newest first."""
    return [TrackedCall(s, getattr(av.owner_rep(s, reps), "name", "—"), tuple(hits[s.meeting.meeting_id]))
            for s in current if hits.get(s.meeting.meeting_id)][:limit]


def scan_note(counts: BackfillCounts | None, running: bool) -> str:
    """The admin page's line about scanning past calls."""
    if running:
        return "Scanning past calls now. Reload this page in a minute."
    if counts is None:
        return ""
    calls = f"{counts.scanned} call{'' if counts.scanned == 1 else 's'} scanned"
    unread = f"; {counts.skipped} couldn't be read" if counts.skipped else ""
    return f"Last scan of past calls: {calls}, {counts.with_hits} with a tracker{unread}."
