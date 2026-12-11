"""Personal notes on a meeting: one private note per person per meeting, with its earlier versions.

When a note is replaced as a whole (Dialo AI improved it, or the person restored an earlier version), the text it
replaces is kept as a version, newest first, at most MAX_VERSIONS per note. Versions are as private as the note."""
from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from dialo_intel.db import connect
from dialo_intel.engine_client import parse_time

MAX_NOTE = 20_000
MAX_VERSIONS = 10
SCHEMA = """
CREATE TABLE IF NOT EXISTS meeting_notes (
    meeting_id INTEGER NOT NULL, user_id INTEGER NOT NULL, body TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY (meeting_id, user_id));
CREATE TABLE IF NOT EXISTS meeting_note_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, meeting_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
    body TEXT NOT NULL, kind TEXT NOT NULL, saved_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS meeting_note_versions_by_note ON meeting_note_versions (meeting_id, user_id, id);
"""
VERSION_LABELS = {"before-ai": "Before Dialo AI improved them", "before-restore": "Before you restored a version"}


def clean_note(body: str | None) -> str:
    """A note as stored: a form sends each line break as CR LF, which would count twice against the limit."""
    return (body or "").replace("\r\n", "\n").replace("\r", "\n").strip()


@dataclass(frozen=True)
class Note:
    body: str
    updated_at: datetime | None


@dataclass(frozen=True)
class NoteVersion:
    id: int
    body: str
    kind: str                      # why it was kept: "before-ai" or "before-restore"
    saved_at: datetime | None

    @property
    def label(self) -> str:
        return VERSION_LABELS.get(self.kind, "Earlier version")


class NotesStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = connect(path)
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

    def replace(self, meeting_id: int, user_id: int, body: str, kind: str) -> Note | None:
        """Put `body` in place of the note, keeping the text it replaces as a version (`kind` says why)."""
        text = clean_note(body)[:MAX_NOTE]
        if not text:
            return self.get(meeting_id, user_id)
        mid, uid = int(meeting_id), int(user_id)
        now = datetime.now(timezone.utc).isoformat()
        with self._lock, self._db:
            found = self._db.execute("SELECT body FROM meeting_notes WHERE meeting_id = ? AND user_id = ?",
                                     (mid, uid)).fetchone()
            if found and found[0] != text:
                self._db.execute("INSERT INTO meeting_note_versions (meeting_id, user_id, body, kind, saved_at) "
                                 "VALUES (?, ?, ?, ?, ?)", (mid, uid, found[0], str(kind), now))
                self._db.execute("DELETE FROM meeting_note_versions WHERE meeting_id = ? AND user_id = ? AND id NOT IN "
                                 "(SELECT id FROM meeting_note_versions WHERE meeting_id = ? AND user_id = ? "
                                 "ORDER BY id DESC LIMIT ?)", (mid, uid, mid, uid, MAX_VERSIONS))
            self._db.execute("INSERT INTO meeting_notes VALUES (?, ?, ?, ?) ON CONFLICT(meeting_id, user_id) DO UPDATE "
                             "SET body = excluded.body, updated_at = excluded.updated_at", (mid, uid, text, now))
        return Note(text, parse_time(now))

    def versions(self, meeting_id: int, user_id: int) -> list[NoteVersion]:
        """This person's earlier versions of their note, newest first."""
        with self._lock:
            rows = self._db.execute("SELECT id, body, kind, saved_at FROM meeting_note_versions WHERE meeting_id = ? "
                                    "AND user_id = ? ORDER BY id DESC", (int(meeting_id), int(user_id))).fetchall()
        return [NoteVersion(int(r[0]), r[1], r[2], parse_time(r[3])) for r in rows]

    def version(self, meeting_id: int, user_id: int, version_id: int) -> NoteVersion | None:
        return next((v for v in self.versions(meeting_id, user_id) if v.id == int(version_id)), None)

    def forget_meeting(self, meeting_id: int) -> None:
        """Everyone's notes on a deleted meeting, and their versions, go with it."""
        with self._lock, self._db:
            self._db.execute("DELETE FROM meeting_notes WHERE meeting_id = ?", (int(meeting_id),))
            self._db.execute("DELETE FROM meeting_note_versions WHERE meeting_id = ?", (int(meeting_id),))
