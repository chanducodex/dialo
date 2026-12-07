"""Local SQLite store for analyses and HubSpot sync history (one file under the data dir)."""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from pydantic import ValidationError

from dialo_intel.models import StoredAnalysis

log = logging.getLogger("dialo.store")

SCHEMA = """
CREATE TABLE IF NOT EXISTS analyses (
    meeting_key TEXT PRIMARY KEY,
    analyzed_at TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hubspot_syncs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    meeting_key TEXT NOT NULL,
    mode TEXT NOT NULL,
    deal_id TEXT,
    plan TEXT NOT NULL,
    results TEXT,
    created_at TEXT NOT NULL
);
"""


def meeting_key(stored_or_id) -> str:
    if isinstance(stored_or_id, StoredAnalysis):
        m = stored_or_id.meeting
        return str(m.meeting_id) if m.meeting_id is not None else f"{m.platform}:{m.native_id}"
    return str(stored_or_id)


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.executescript(SCHEMA)

    def save(self, stored: StoredAnalysis) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT OR REPLACE INTO analyses VALUES (?, ?, ?)",
                             (meeting_key(stored), stored.analyzed_at.isoformat(), stored.model_dump_json()))

    def _rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    @staticmethod
    def _load(payload: str) -> StoredAnalysis | None:
        try:
            return StoredAnalysis.model_validate_json(payload)
        except ValidationError as error:   # e.g. written by an older Dialo version
            log.warning("skipping a stored analysis that no longer loads (%d errors)", error.error_count())
            return None

    def get(self, key) -> StoredAnalysis | None:
        rows = self._rows("SELECT payload FROM analyses WHERE meeting_key = ?", (meeting_key(key),))
        return self._load(rows[0][0]) if rows else None

    def all(self) -> list[StoredAnalysis]:
        loaded = (self._load(r[0]) for r in self._rows("SELECT payload FROM analyses ORDER BY analyzed_at DESC"))
        return [s for s in loaded if s is not None]

    def keys(self) -> set[str]:
        return {r[0] for r in self._rows("SELECT meeting_key FROM analyses")}

    def log_sync(self, key, mode: str, deal_id: str | None, plan: dict, results: list | None) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO hubspot_syncs (meeting_key, mode, deal_id, plan, results, created_at) VALUES (?,?,?,?,?,?)",
                (meeting_key(key), mode, deal_id, json.dumps(plan), json.dumps(results) if results is not None else None,
                 datetime.now(timezone.utc).isoformat()))

    def last_live_sync(self, key) -> dict | None:
        rows = self._rows("SELECT deal_id, plan, results, created_at FROM hubspot_syncs WHERE meeting_key = ? "
                          "AND mode = 'live' ORDER BY id DESC LIMIT 1", (meeting_key(key),))
        if not rows:
            return None
        deal_id, plan, results, created_at = rows[0]
        return {"deal_id": deal_id, "plan": json.loads(plan), "results": json.loads(results) if results else [],
                "created_at": created_at}

    def last_sync(self, key) -> dict | None:
        rows = self._rows("SELECT mode, deal_id, plan, results, created_at FROM hubspot_syncs WHERE meeting_key = ? "
                          "ORDER BY id DESC LIMIT 1", (meeting_key(key),))
        if not rows:
            return None
        row = rows[0]
        return {"mode": row[0], "deal_id": row[1], "plan": json.loads(row[2]),
                "results": json.loads(row[3]) if row[3] else None, "created_at": row[4]}
