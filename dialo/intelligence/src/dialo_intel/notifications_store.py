"""Notifications under the bell: someone mentioned you, commented on your meeting, replied to you, shared a
meeting with you, or your meeting's report is ready. Each links to the exact place. A `dedupe` key keeps one
notification per event and person, however many times the event is seen."""
from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dialo_intel.db import connect

KINDS = ("mention", "comment", "reply", "shared", "analysis", "notetaker", "security", "deal_risk")
KINDS += ("tracker",)                  # a tracker came up in a meeting (tracker_alerts.py)
MAX_TEXT = 300
KEEP_READ = timedelta(days=90)

SCHEMA = """
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, kind TEXT NOT NULL, actor_id INTEGER,
    meeting_id INTEGER, comment_id INTEGER, at_seconds REAL, text TEXT NOT NULL, created_at TEXT NOT NULL,
    read_at TEXT, dedupe TEXT UNIQUE);
CREATE INDEX IF NOT EXISTS notifications_by_user ON notifications (user_id, read_at, id);
CREATE TABLE IF NOT EXISTS notification_prefs (user_id INTEGER PRIMARY KEY, mentions_email INTEGER NOT NULL);
"""


@dataclass(frozen=True)
class Notification:
    id: int
    user_id: int
    kind: str
    actor_id: int | None
    meeting_id: int | None
    comment_id: int | None
    at_seconds: float | None
    text: str
    created_at: str
    read: bool

    @property
    def link(self) -> str:
        """Where the notification goes: the meeting, at the comment's moment and on the right tab."""
        if self.meeting_id is None:
            return "/notifications"
        query = f"?t={int(self.at_seconds)}" if self.at_seconds is not None else ""
        anchor = "#comments" if self.comment_id is not None else ""
        return f"/meetings/{int(self.meeting_id)}{query}{anchor}"


class NotificationStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = connect(path)
        with self._lock, self._db:
            self._db.executescript(SCHEMA)

    def _rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def _write(self, sql: str, params: tuple = ()) -> int:
        with self._lock, self._db:
            return self._db.execute(sql, params).rowcount

    def add(self, user_id: int, kind: str, text: str, *, actor_id: int | None = None, meeting_id: int | None = None,
            comment_id: int | None = None, at_seconds: float | None = None, dedupe: str | None = None,
            now: datetime | None = None) -> bool:
        """Store one notification; False when the same event was already notified (dedupe) or it's unknown."""
        if kind not in KINDS:
            return False
        at = (now or datetime.now(timezone.utc)).isoformat()
        return self._write(
            "INSERT OR IGNORE INTO notifications (user_id, kind, actor_id, meeting_id, comment_id, at_seconds, text, "
            "created_at, dedupe) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (int(user_id), kind, actor_id, meeting_id, comment_id, at_seconds, (text or "")[:MAX_TEXT], at, dedupe)) > 0

    def unread_count(self, user_id: int) -> int:
        return self._rows("SELECT COUNT(*) FROM notifications WHERE user_id = ? AND read_at IS NULL",
                          (int(user_id),))[0][0]

    def recent(self, user_id: int, limit: int = 50) -> list[Notification]:
        rows = self._rows("SELECT id, user_id, kind, actor_id, meeting_id, comment_id, at_seconds, text, created_at, "
                          "read_at FROM notifications WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                          (int(user_id), int(limit)))
        return [Notification(*r[:9], read=r[9] is not None) for r in rows]

    def get(self, user_id: int, notification_id: int) -> Notification | None:
        found = [n for n in self.recent(user_id, limit=500) if n.id == int(notification_id)]
        return found[0] if found else None

    def mark_read(self, user_id: int, notification_id: int, now: datetime | None = None) -> bool:
        at = (now or datetime.now(timezone.utc)).isoformat()
        return self._write("UPDATE notifications SET read_at = ? WHERE id = ? AND user_id = ? AND read_at IS NULL",
                           (at, int(notification_id), int(user_id))) > 0

    def mark_read_by_key(self, user_id: int, dedupe: str, now: datetime | None = None) -> bool:
        """Mark the notification made under this dedupe key read (an alert that no longer needs the person)."""
        at = (now or datetime.now(timezone.utc)).isoformat()
        return self._write("UPDATE notifications SET read_at = ? WHERE dedupe = ? AND user_id = ? AND read_at IS NULL",
                           (at, dedupe, int(user_id))) > 0

    def mark_all_read(self, user_id: int, now: datetime | None = None) -> int:
        at = (now or datetime.now(timezone.utc)).isoformat()
        return self._write("UPDATE notifications SET read_at = ? WHERE user_id = ? AND read_at IS NULL",
                           (at, int(user_id)))

    def forget_meeting(self, meeting_id: int, keep_users: set[int] | None = None) -> int:
        """Remove a meeting's notifications (all, or all but these people's)."""
        if keep_users:
            marks = ",".join("?" * len(keep_users))
            return self._write(f"DELETE FROM notifications WHERE meeting_id = ? AND user_id NOT IN ({marks})",
                               (int(meeting_id), *sorted(int(u) for u in keep_users)))
        return self._write("DELETE FROM notifications WHERE meeting_id = ?", (int(meeting_id),))

    def prune(self, now: datetime | None = None) -> int:
        cutoff = ((now or datetime.now(timezone.utc)) - KEEP_READ).isoformat()
        return self._write("DELETE FROM notifications WHERE read_at IS NOT NULL AND read_at < ?", (cutoff,))

    # ---- preferences ----------------------------------------------------------------------------
    def mentions_by_email(self, user_id: int) -> bool:
        rows = self._rows("SELECT mentions_email FROM notification_prefs WHERE user_id = ?", (int(user_id),))
        return bool(rows[0][0]) if rows else True

    def set_mentions_by_email(self, user_id: int, on: bool) -> None:
        self._write("INSERT INTO notification_prefs VALUES (?, ?) ON CONFLICT(user_id) DO UPDATE "
                    "SET mentions_email = excluded.mentions_email", (int(user_id), int(bool(on))))
