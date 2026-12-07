"""What each person asked for (their recording rule and per-meeting switches) and what Dialo decided."""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from dialo_intel.recording_plan import RULES, Decision, Planned

SCHEMA = """
CREATE TABLE IF NOT EXISTS recording_rules (user_id INTEGER PRIMARY KEY, rule TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS recording_switches (
    row_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, record INTEGER NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS recording_plans (
    row_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, platform TEXT NOT NULL, native_id TEXT NOT NULL,
    at TEXT, record INTEGER NOT NULL, reason TEXT NOT NULL, recorder_id INTEGER, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS recording_plans_by_user ON recording_plans (user_id);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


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
                             "SET rule = excluded.rule, updated_at = excluded.updated_at", (user_id, rule, _now()))

    # ---- per-meeting switches ------------------------------------------------------------------
    def switches(self) -> dict[int, bool]:
        return {row_id: bool(record) for row_id, record in self._rows("SELECT row_id, record FROM recording_switches")}

    def set_switch(self, user_id: int, row_id: int, record: bool | None) -> None:
        """Switch one meeting on or off; None goes back to the person's rule."""
        with self._lock, self._db:
            if record is None:
                self._db.execute("DELETE FROM recording_switches WHERE row_id = ? AND user_id = ?", (row_id, user_id))
            else:
                self._db.execute("INSERT INTO recording_switches VALUES (?, ?, ?, ?) ON CONFLICT(row_id) DO UPDATE "
                                 "SET record = excluded.record, updated_at = excluded.updated_at "
                                 "WHERE recording_switches.user_id = excluded.user_id",
                                 (row_id, user_id, int(record), _now()))

    # ---- decisions -----------------------------------------------------------------------------
    def save(self, decisions: list[Decision], items: dict[int, Planned]) -> None:
        now = _now()
        rows = [(d.row_id, d.user_id, items[d.row_id].platform, items[d.row_id].native_id,
                 items[d.row_id].at.isoformat() if items[d.row_id].at else None, int(d.record), d.reason,
                 d.recorder_id, now) for d in decisions]
        with self._lock, self._db:
            self._db.executemany("INSERT OR REPLACE INTO recording_plans VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)

    def previous_recorders(self, row_ids) -> dict[int, int]:
        ids = [int(r) for r in row_ids]
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        return dict(self._rows(f"SELECT row_id, recorder_id FROM recording_plans WHERE row_id IN ({marks}) "
                               "AND recorder_id IS NOT NULL", tuple(ids)))

    def plans_for(self, row_ids) -> dict[int, dict]:
        ids = [int(r) for r in row_ids]
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        found = self._rows(f"SELECT row_id, record, reason, recorder_id, updated_at FROM recording_plans "
                           f"WHERE row_id IN ({marks})", tuple(ids))
        return {row_id: {"record": bool(record), "reason": reason, "recorder_id": recorder, "updated_at": updated}
                for row_id, record, reason, recorder, updated in found}
