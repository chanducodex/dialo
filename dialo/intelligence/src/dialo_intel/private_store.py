"""Private meetings: only the people who were part of a meeting may see it.

A private meeting is visible to its owner (the account that recorded it), to people the recorder's own
invite lists (accounts an admin added), to people it was shared with by name, and to anyone whose own
notetaker was admitted to it (see `MeetingAccess`). Managers' and admins' team views never include it, and
neither does Dialo AI, Chat, routines, analytics, search or the weekly digests of anyone else.

`Privacy` answers the cheap question "does this hide the meeting from this person" without engine calls,
for filtering lists. Opening a single meeting goes through `MeetingAccess`, which also counts an admitted
notetaker.
"""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from dialo_intel.sharing import invited

SCHEMA = """
CREATE TABLE IF NOT EXISTS private_meetings (
    meeting_id INTEGER PRIMARY KEY, owner_engine_id INTEGER, set_by INTEGER NOT NULL, set_at TEXT NOT NULL);
"""


class PrivateStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False, timeout=10)
        with self._lock, self._db:
            self._db.executescript(SCHEMA)

    def _rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def is_private(self, meeting_id: int | None) -> bool:
        if meeting_id is None:
            return False
        return bool(self._rows("SELECT 1 FROM private_meetings WHERE meeting_id = ?", (int(meeting_id),)))

    def private_ids(self) -> frozenset[int]:
        return frozenset(r[0] for r in self._rows("SELECT meeting_id FROM private_meetings"))

    def set_private(self, meeting_id: int, *, private: bool, owner_engine_id: int | None, by_user_id: int,
                    now: datetime | None = None) -> bool:
        """Mark or unmark; True when something changed."""
        at = (now or datetime.now(timezone.utc)).isoformat()
        with self._lock, self._db:
            if private:
                cursor = self._db.execute("INSERT OR IGNORE INTO private_meetings VALUES (?, ?, ?, ?)",
                                          (int(meeting_id), owner_engine_id, int(by_user_id), at))
            else:
                cursor = self._db.execute("DELETE FROM private_meetings WHERE meeting_id = ?", (int(meeting_id),))
            return cursor.rowcount > 0

    def forget(self, meeting_id: int) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM private_meetings WHERE meeting_id = ?", (int(meeting_id),))


class Privacy:
    """Filters lists of meetings and reports for one viewer. Cheap: no engine calls."""

    def __init__(self, private: PrivateStore, grants, store) -> None:
        self.private, self.grants, self.store = private, grants, store

    @classmethod
    def at(cls, data_dir: Path, store) -> "Privacy":
        from dialo_intel.share_store import ShareStore       # local: share_store pulls in argon2
        return cls(PrivateStore(data_dir / "dialo.db"), ShareStore(data_dir / "dialo.db"), store)

    def participant(self, user, meeting_id: int, owner_engine_id: int | None, row: dict | None) -> bool:
        if owner_engine_id is not None and owner_engine_id == user.engine_user_id:
            return True
        if row is not None and user.vouched and invited(row, user.email):
            return True
        return self.grants.granted(int(meeting_id), user.id)

    def hides(self, user, meeting_id: int | None, owner_engine_id: int | None, row: dict | None = None,
              locked: frozenset[int] | None = None) -> bool:
        """True when this meeting is private and the viewer wasn't part of it."""
        if meeting_id is None:
            return False
        if not (int(meeting_id) in locked if locked is not None else self.private.is_private(meeting_id)):
            return False
        if row is None:
            row = self.store.meeting_rows([meeting_id]).get(int(meeting_id))
        return not self.participant(user, int(meeting_id), owner_engine_id, row)

    def analyses(self, user, analyses: list) -> list:
        """Meeting reports minus other people's private meetings the viewer wasn't part of."""
        locked = self.private.private_ids()
        if not locked:
            return list(analyses)
        candidates = [s.meeting.meeting_id for s in analyses if s.meeting.meeting_id in locked]
        rows = self.store.meeting_rows(candidates)
        return [s for s in analyses
                if not self.hides(user, s.meeting.meeting_id, s.meeting.owner_id, rows.get(s.meeting.meeting_id), locked)]

    def rows(self, user, rows: list[dict]) -> list[dict]:
        """Engine meeting rows minus other people's private meetings the viewer wasn't part of."""
        locked = self.private.private_ids()
        if not locked:
            return list(rows)
        return [r for r in rows if not self.hides(user, r.get("id"), r.get("user_id"), r, locked)]
