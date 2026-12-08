"""Comments on a meeting: optionally pinned to a moment of the recording, with @mentions and one level of
replies. Anyone who may read the meeting may comment; people edit and delete their own, admins delete any.
A deleted comment keeps its place in a thread ("deleted") so the replies still make sense."""
from __future__ import annotations

import json
import re
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

MAX_BODY = 2000
MAX_MENTIONS = 20
MAX_SECONDS = 24 * 3600

SCHEMA = """
CREATE TABLE IF NOT EXISTS meeting_comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT, meeting_id INTEGER NOT NULL, user_id INTEGER NOT NULL, parent_id INTEGER,
    at_seconds REAL, body TEXT NOT NULL, mentions TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL,
    edited_at TEXT, deleted_at TEXT);
CREATE INDEX IF NOT EXISTS meeting_comments_by_meeting ON meeting_comments (meeting_id, id);
"""


class CommentError(ValueError):
    """A comment that can't be saved, in words the person can act on."""


@dataclass(frozen=True)
class Comment:
    id: int
    meeting_id: int
    user_id: int
    parent_id: int | None
    at_seconds: float | None
    body: str
    mentions: tuple[int, ...]
    created_at: str
    edited_at: str | None
    deleted: bool
    replies: tuple["Comment", ...] = field(default_factory=tuple)


def clean_body(text: str) -> str:
    body = (text or "").replace("\r\n", "\n").strip()
    if not body:
        raise CommentError("Write something first.")
    if len(body) > MAX_BODY:
        raise CommentError(f"Comments are at most {MAX_BODY} characters.")
    return body


def clean_seconds(value: str | float | None) -> float | None:
    """The moment of the recording a comment is pinned to, or None."""
    if value in (None, ""):
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return round(seconds, 1) if 0 <= seconds <= MAX_SECONDS else None


def find_mentions(body: str, people: list[tuple[int, str]]) -> tuple[int, ...]:
    """Ids of the people whose '@Display Name' appears in the text: longest names first, so '@Ann Lee' wins
    over '@Ann'. Only whole names count. A name two people share (in any case) is ambiguous: it mentions
    nobody, rather than whoever happens to sort first."""
    owners: dict[str, tuple[str, list[int]]] = {}
    for user_id, name in people:
        if name:
            owners.setdefault(name.casefold(), (name, []))[1].append(user_id)
    found: list[int] = []
    taken: list[tuple[int, int]] = []
    for name, ids in sorted(owners.values(), key=lambda owner: -len(owner[0])):
        for match in re.finditer(r"@" + re.escape(name) + r"(?![\w.-])", body, flags=re.IGNORECASE):
            if any(start <= match.start() < end for start, end in taken):
                continue
            taken.append((match.start(), match.end()))       # an ambiguous name still keeps '@Ann' off it
            if len(set(ids)) == 1 and ids[0] not in found:
                found.append(ids[0])
    return tuple(found[:MAX_MENTIONS])


def _now(now: datetime | None) -> str:
    return (now or datetime.now(timezone.utc)).isoformat()


class CommentStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False, timeout=10)
        with self._lock, self._db:
            self._db.executescript(SCHEMA)

    def _rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    @staticmethod
    def _comment(row: tuple) -> Comment:
        cid, meeting_id, user_id, parent_id, at, body, mentions, created, edited, deleted = row
        return Comment(cid, meeting_id, user_id, parent_id, at, "" if deleted else body,
                       tuple(json.loads(mentions or "[]")), created, edited, deleted is not None)

    def get(self, comment_id: int) -> Comment | None:
        rows = self._rows("SELECT * FROM meeting_comments WHERE id = ?", (int(comment_id),))
        return self._comment(rows[0]) if rows else None

    def add(self, meeting_id: int, user_id: int, body: str, *, at_seconds: float | None = None,
            parent_id: int | None = None, mentions: tuple[int, ...] = (), now: datetime | None = None) -> Comment:
        text = clean_body(body)
        if parent_id is not None:
            parent = self.get(parent_id)
            if parent is None or parent.meeting_id != int(meeting_id):
                raise CommentError("That comment isn't on this meeting.")
            parent_id = parent.parent_id or parent.id          # one level of replies: answer the thread
        with self._lock, self._db:
            cursor = self._db.execute(
                "INSERT INTO meeting_comments (meeting_id, user_id, parent_id, at_seconds, body, mentions, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (int(meeting_id), int(user_id), parent_id, at_seconds, text, json.dumps(list(mentions)), _now(now)))
            new_id = cursor.lastrowid
        return self.get(new_id)

    def edit(self, comment_id: int, user_id: int, body: str, mentions: tuple[int, ...] = (),
             now: datetime | None = None) -> bool:
        """Only the author edits, and never a deleted comment."""
        text = clean_body(body)
        with self._lock, self._db:
            cursor = self._db.execute(
                "UPDATE meeting_comments SET body = ?, mentions = ?, edited_at = ? "
                "WHERE id = ? AND user_id = ? AND deleted_at IS NULL",
                (text, json.dumps(list(mentions)), _now(now), int(comment_id), int(user_id)))
            return cursor.rowcount > 0

    def delete(self, comment_id: int, user_id: int, admin: bool = False, now: datetime | None = None) -> bool:
        """The author, or an admin, deletes. The text is erased; the place in the thread stays."""
        who = "" if admin else " AND user_id = ?"
        params = (_now(now), int(comment_id)) + (() if admin else (int(user_id),))
        with self._lock, self._db:
            cursor = self._db.execute(
                "UPDATE meeting_comments SET body = '', mentions = '[]', deleted_at = ? "
                f"WHERE id = ? AND deleted_at IS NULL{who}", params)
            return cursor.rowcount > 0

    def thread(self, meeting_id: int) -> list[Comment]:
        """Top-level comments in order, each with its replies. Threads that are wholly deleted are dropped."""
        rows = [self._comment(r) for r in self._rows(
            "SELECT * FROM meeting_comments WHERE meeting_id = ? ORDER BY id", (int(meeting_id),))]
        replies: dict[int, list[Comment]] = {}
        for c in rows:
            if c.parent_id is not None and not c.deleted:
                replies.setdefault(c.parent_id, []).append(c)
        tops = [Comment(**{**c.__dict__, "replies": tuple(replies.get(c.id, ()))})
                for c in rows if c.parent_id is None]
        return [c for c in tops if not c.deleted or c.replies]

    def count(self, meeting_id: int) -> int:
        return self._rows("SELECT COUNT(*) FROM meeting_comments WHERE meeting_id = ? AND deleted_at IS NULL",
                          (int(meeting_id),))[0][0]

    def forget_meeting(self, meeting_id: int) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM meeting_comments WHERE meeting_id = ?", (int(meeting_id),))
