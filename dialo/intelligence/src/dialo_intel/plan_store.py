"""What each person asked for (their recording rule and per-meeting switches) and what Dialo decided.

Switches and decisions are kept per occurrence, (row, start time): the engine moves a recurring meeting's
row on to its next occurrence, and one week's choice must not carry over to the next. The decision history
is also what lists calendar meetings that weren't recorded, because the engine deletes or moves those rows.
"""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dialo_intel.recording_plan import RULES, Decision, Planned

SCHEMA = """
CREATE TABLE IF NOT EXISTS recording_rules (user_id INTEGER PRIMARY KEY, rule TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meeting_switches (
    row_id INTEGER NOT NULL, user_id INTEGER NOT NULL, record INTEGER NOT NULL, at TEXT NOT NULL,
    updated_at TEXT NOT NULL, PRIMARY KEY (row_id, user_id));
CREATE TABLE IF NOT EXISTS recording_decisions (
    row_id INTEGER NOT NULL, at TEXT NOT NULL, user_id INTEGER NOT NULL, platform TEXT NOT NULL,
    native_id TEXT NOT NULL, title TEXT, record INTEGER NOT NULL, reason TEXT NOT NULL, recorder_id INTEGER,
    updated_at TEXT NOT NULL, PRIMARY KEY (row_id, at));
CREATE INDEX IF NOT EXISTS recording_decisions_by_user ON recording_decisions (user_id, at);
CREATE TABLE IF NOT EXISTS planner_state (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
"""
KEEP_DECISIONS = timedelta(days=30)
KEEP_SWITCHES = timedelta(days=2)


def stamp(at: datetime | None) -> str:
    """One spelling per instant, so the same occurrence always finds its switch and decision."""
    return at.astimezone(timezone.utc).isoformat() if at is not None else ""


def _now() -> datetime:
    return datetime.now(timezone.utc)


class PlanStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False, timeout=10)
        with self._lock, self._db:
            self._db.executescript(SCHEMA)

    def _rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    # ---- rules ---------------------------------------------------------------------------------
    def rule(self, user_id: int) -> str | None:
        found = self._rows("SELECT rule FROM recording_rules WHERE user_id = ?", (user_id,))
        return found[0][0] if found else None

    def rules(self) -> dict[int, str]:
        return dict(self._rows("SELECT user_id, rule FROM recording_rules"))

    def set_rule(self, user_id: int, rule: str) -> None:
        if rule not in RULES:
            raise ValueError(f"Unknown recording rule {rule!r}.")
        with self._lock, self._db:
            self._db.execute("INSERT INTO recording_rules VALUES (?, ?, ?) ON CONFLICT(user_id) DO UPDATE "
                             "SET rule = excluded.rule, updated_at = excluded.updated_at",
                             (user_id, rule, _now().isoformat()))

    def ensure_rule(self, user_id: int, rule: str) -> str:
        """Save `rule` only if the person has none yet (a choice they made always wins). Returns theirs."""
        if rule not in RULES:
            raise ValueError(f"Unknown recording rule {rule!r}.")
        with self._lock, self._db:
            self._db.execute("INSERT INTO recording_rules VALUES (?, ?, ?) ON CONFLICT(user_id) DO NOTHING",
                             (user_id, rule, _now().isoformat()))
        return self.rule(user_id) or rule

    # ---- planner bookkeeping -------------------------------------------------------------------
    def state(self, key: str) -> str:
        found = self._rows("SELECT value FROM planner_state WHERE key = ?", (key,))
        return found[0][0] if found else ""

    def set_state(self, key: str, value: str) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT INTO planner_state VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE "
                             "SET value = excluded.value, updated_at = excluded.updated_at",
                             (key, value, _now().isoformat()))

    # ---- per-meeting switches ------------------------------------------------------------------
    def switches(self) -> dict[tuple[int, int], tuple[bool, str]]:
        """{(row, person): (record, start time of the occurrence it was set for)}."""
        return {(row_id, user_id): (bool(record), at) for row_id, user_id, record, at
                in self._rows("SELECT row_id, user_id, record, at FROM meeting_switches")}

    def set_switch(self, user_id: int, row_id: int, at: datetime | None, record: bool | None,
                   now: datetime | None = None) -> None:
        """Switch one occurrence on or off; None goes back to the person's rule."""
        cutoff = stamp((now or _now()) - KEEP_SWITCHES)
        with self._lock, self._db:
            self._db.execute("DELETE FROM meeting_switches WHERE at < ?", (cutoff,))
            if record is None:
                self._db.execute("DELETE FROM meeting_switches WHERE row_id = ? AND user_id = ?", (row_id, user_id))
            else:
                self._db.execute("INSERT INTO meeting_switches VALUES (?, ?, ?, ?, ?) "
                                 "ON CONFLICT(row_id, user_id) DO UPDATE SET record = excluded.record, "
                                 "at = excluded.at, updated_at = excluded.updated_at",
                                 (row_id, user_id, int(record), stamp(at), (now or _now()).isoformat()))

    # ---- decisions -----------------------------------------------------------------------------
    def save(self, decisions: list[Decision], items: dict[int, Planned], now: datetime | None = None) -> None:
        now = now or _now()
        rows = [(d.row_id, stamp(items[d.row_id].at), d.user_id, items[d.row_id].platform, items[d.row_id].native_id,
                 items[d.row_id].title, int(d.record), d.reason, d.recorder_id, now.isoformat())
                for d in decisions if items[d.row_id].at is not None]
        with self._lock, self._db:
            self._db.executemany("INSERT OR REPLACE INTO recording_decisions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
            self._db.execute("DELETE FROM recording_decisions WHERE at < ?", (stamp(now - KEEP_DECISIONS),))

    def previous_recorders(self, items) -> dict[int, int]:
        found = self.decisions_for((i.row_id, i.at) for i in items)
        return {row_id: d["recorder_id"] for (row_id, _at), d in found.items() if d["recorder_id"] is not None}

    def decisions_for(self, occurrences) -> dict[tuple[int, str], dict]:
        """{(row, start time): decision} for the given (row id, start time) pairs."""
        wanted = {(int(row_id), stamp(at)) for row_id, at in occurrences if at is not None}
        if not wanted:
            return {}
        ids = sorted({row_id for row_id, _at in wanted})
        marks = ",".join("?" * len(ids))
        found = self._rows(f"SELECT row_id, at, record, reason, recorder_id, updated_at FROM recording_decisions "
                           f"WHERE row_id IN ({marks})", tuple(ids))
        return {(row_id, at): {"record": bool(record), "reason": reason, "recorder_id": recorder, "updated_at": updated}
                for row_id, at, record, reason, recorder, updated in found if (row_id, at) in wanted}

    def history(self, user_id: int, since: datetime, until: datetime) -> list[dict]:
        """This person's planned meetings that started between `since` and `until`, with what was decided."""
        found = self._rows("SELECT row_id, at, platform, native_id, title, record, reason, recorder_id "
                           "FROM recording_decisions WHERE user_id = ? AND at >= ? AND at < ? ORDER BY at DESC",
                           (user_id, stamp(since), stamp(until)))
        return [{"row_id": row_id, "at": at, "platform": platform, "native_id": native, "title": title,
                 "record": bool(record), "reason": reason, "recorder_id": recorder}
                for row_id, at, platform, native, title, record, reason, recorder in found]
