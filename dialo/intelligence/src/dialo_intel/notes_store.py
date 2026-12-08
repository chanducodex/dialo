"""Personal notes on a meeting: one private note per person per meeting."""
from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from dialo_intel.engine_client import parse_time

MAX_NOTE = 20_000
SCHEMA = """
CREATE TABLE IF NOT EXISTS meeting_notes (
    meeting_id INTEGER NOT NULL, user_id INTEGER NOT NULL, body TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY (meeting_id, user_id));
"""


def clean_note(body: str | None) -> str:
    """A note as stored: a form sends each line break as CR LF, which would count twice against the limit."""
    return (body or "").replace("\r\n", "\n").replace("\r", "\n").strip()


@dataclass(frozen=True)
class Note:
    body: str
    updated_at: datetime | None


class NotesStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False, timeout=10)
        with self._lock, self._db:
            self._db.executescript(SCHEMA)

    def get(self, meeting_id: int, user_id: int) -> Note | None:
        with self._lock:
            found = self._db.execute("SELECT body, updated_at FROM meeting_notes WHERE meeting_id = ? AND user_id = ?",
                                     (int(meeting_id), int(user_id))).fetchone()
        return Note(found[0], parse_time(found[1])) if found else None

    def save(self, meeting_id: int, user_id: int, body: str) -> Note | None:
        """Keep the note (one LF per line break, trimmed, capped); an empty one is deleted. Returns what is now stored."""
        text = clean_note(body)[:MAX_NOTE]
        with self._lock, self._db:
            if not text:
                self._db.execute("DELETE FROM meeting_notes WHERE meeting_id = ? AND user_id = ?",
                                 (int(meeting_id), int(user_id)))
                return None
            now = datetime.now(timezone.utc).isoformat()
            self._db.execute("INSERT INTO meeting_notes VALUES (?, ?, ?, ?) ON CONFLICT(meeting_id, user_id) DO UPDATE "
                             "SET body = excluded.body, updated_at = excluded.updated_at",
                             (int(meeting_id), int(user_id), text, now))
        return Note(text, parse_time(now))

    def forget_meeting(self, meeting_id: int) -> None:
        """Everyone's notes on a deleted meeting go with it."""
        with self._lock, self._db:
            self._db.execute("DELETE FROM meeting_notes WHERE meeting_id = ?", (int(meeting_id),))
