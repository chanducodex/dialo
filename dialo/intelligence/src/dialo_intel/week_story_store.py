"""The week's story, kept per person, scope (their own meetings or the team's) and week, so it isn't written again
on every view."""
from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS week_stories (
    user_id INTEGER NOT NULL, scope TEXT NOT NULL, week TEXT NOT NULL, fingerprint TEXT NOT NULL,
    sentences TEXT NOT NULL, source TEXT NOT NULL, made_at TEXT NOT NULL, PRIMARY KEY (user_id, scope, week));
"""


@dataclass(frozen=True)
class SavedStory:
    fingerprint: str
    sentences: tuple[str, ...]
    source: str
    made_at: datetime


class WeekStoryStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False, timeout=10)
        with self._lock, self._db:
            self._db.executescript(SCHEMA)

    def get(self, user_id: int, scope: str, week: str) -> SavedStory | None:
        with self._lock:
            row = self._db.execute("SELECT fingerprint, sentences, source, made_at FROM week_stories "
                                   "WHERE user_id = ? AND scope = ? AND week = ?", (user_id, scope, week)).fetchone()
        if row is None:
            return None
        return SavedStory(row[0], tuple(json.loads(row[1])), row[2], datetime.fromisoformat(row[3]))

    def put(self, user_id: int, scope: str, week: str, fingerprint: str, story, made_at: datetime) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT OR REPLACE INTO week_stories VALUES (?, ?, ?, ?, ?, ?, ?)",
                             (user_id, scope, week, fingerprint, json.dumps(list(story.sentences)), story.source,
                              made_at.isoformat()))
