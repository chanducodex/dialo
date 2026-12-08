"""Talk statistics per meeting, cached once the meeting is over, and weekly analytics snapshots.

Working out who talked needs the transcript, which is too slow to fetch for every meeting on every
dashboard load. So the numbers are kept here, filled when an analysis finishes (and when a finished
meeting's page is opened). Weekly snapshots keep each week's leaderboard as it was, so history can be
compared even after meetings are re-analysed or deleted.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
from pathlib import Path

from dialo_intel.call_stats import call_stats
from dialo_intel.models import Line
from dialo_intel.store import IN_BATCH

log = logging.getLogger("dialo.analytics")

SCHEMA = """
CREATE TABLE IF NOT EXISTS call_stats (
    meeting_id INTEGER PRIMARY KEY, source TEXT NOT NULL, payload TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS analytics_snapshots (
    week TEXT NOT NULL, scope TEXT NOT NULL, payload TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY (week, scope));
"""


@dataclass(frozen=True)
class SpeakerFact:
    name: str
    talk_ms: int
    share: int
    words: int
    questions: int
    longest_ms: int          # the speaker's longest stretch of talk


@dataclass(frozen=True)
class CachedStats:
    total_ms: int
    questions: int
    switches: int
    speakers: tuple[SpeakerFact, ...]


def facts_from(lines: list[Line], source: str) -> CachedStats | None:
    """The cacheable numbers for one transcript (None when there is nothing to count)."""
    stats = call_stats(lines, source)
    if stats is None:
        return None
    speakers = tuple(SpeakerFact(row.speaker.speaker, row.speaker.talk_ms, row.speaker.share, row.speaker.words,
                                 row.speaker.questions,
                                 int(max((s.width_pct for s in row.spans), default=0) * stats.total_ms / 100))
                     for row in stats.rows)
    return CachedStats(stats.total_ms, stats.questions, stats.switches, speakers)


def _load(payload: str) -> CachedStats | None:
    try:
        raw = json.loads(payload)
        return CachedStats(int(raw["total_ms"]), int(raw["questions"]), int(raw["switches"]),
                           tuple(SpeakerFact(**s) for s in raw["speakers"]))
    except (ValueError, KeyError, TypeError):
        return None


def week_of(day: date) -> str:
    """The ISO week a day falls in, as the Monday's date."""
    return date.fromordinal(day.toordinal() - day.weekday()).isoformat()


class StatsStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False, timeout=10)
        with self._lock, self._db:
            self._db.executescript(SCHEMA)

    def remember(self, meeting_id: int, source: str, lines: list[Line]) -> None:
        """Keep one meeting's talk numbers. Never raises: analytics must not fail an analysis."""
        try:
            facts = facts_from(lines, source)
            if facts is not None:
                self.save(int(meeting_id), source, facts)
        except Exception as error:          # a bad transcript only costs this meeting's numbers
            log.warning("talk stats for meeting %s not kept: %s", meeting_id, error)

    def save(self, meeting_id: int, source: str, facts: CachedStats) -> None:
        payload = json.dumps(asdict(facts), ensure_ascii=False)
        with self._lock, self._db:
            self._db.execute("INSERT OR REPLACE INTO call_stats VALUES (?, ?, ?, ?)",
                             (int(meeting_id), source, payload, datetime.now(timezone.utc).isoformat()))

    def get_many(self, meeting_ids) -> dict[int, CachedStats]:
        ids = sorted({int(m) for m in meeting_ids if m is not None})
        rows = [row for start in range(0, len(ids), IN_BATCH) for row in self._rows_in(ids[start:start + IN_BATCH])]
        loaded = {mid: _load(payload) for mid, payload in rows}
        return {mid: facts for mid, facts in loaded.items() if facts is not None}

    def _rows_in(self, ids: list[int]) -> list[tuple]:
        with self._lock:
            return self._db.execute(f"SELECT meeting_id, payload FROM call_stats WHERE meeting_id IN "
                                    f"({','.join('?' * len(ids))})", tuple(ids)).fetchall()

    def forget(self, meeting_id: int) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM call_stats WHERE meeting_id = ?", (int(meeting_id),))

    # ---- weekly snapshots ----------------------------------------------------------------------
    def snapshot(self, day: date, scope: str, payload: dict) -> None:
        """Keep this week's numbers. The current week is updated as it goes; past weeks stay frozen."""
        week = week_of(day)
        frozen = week < week_of(datetime.now(timezone.utc).date())
        text = json.dumps(payload, ensure_ascii=False, default=str)
        now = datetime.now(timezone.utc).isoformat()
        sql = ("INSERT OR IGNORE INTO analytics_snapshots VALUES (?, ?, ?, ?)" if frozen else
               "INSERT INTO analytics_snapshots VALUES (?, ?, ?, ?) ON CONFLICT(week, scope) DO UPDATE "
               "SET payload = excluded.payload, updated_at = excluded.updated_at")
        with self._lock, self._db:
            self._db.execute(sql, (week, scope, text, now))

    def snapshots(self, scope: str, limit: int = 12) -> list[tuple[str, dict]]:
        """Newest week first."""
        with self._lock:
            rows = self._db.execute("SELECT week, payload FROM analytics_snapshots WHERE scope = ? "
                                    "ORDER BY week DESC LIMIT ?", (scope, int(limit))).fetchall()
        out = []
        for week, payload in rows:
            try:
                out.append((week, json.loads(payload)))
            except ValueError:
                continue
        return out
