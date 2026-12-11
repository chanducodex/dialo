"""Each person's live-call choices: live notes in every call (or only when they turn them on), and an email when
their notetaker waits in a lobby. A person who hasn't chosen follows the team default an admin sets (off unless set).
"""
from __future__ import annotations

import threading
from pathlib import Path

from dialo_intel.db import connect
from dialo_intel.settings_store import SettingsStore

SCHEMA = """
CREATE TABLE IF NOT EXISTS live_call_prefs (
    user_id INTEGER PRIMARY KEY, live_notes INTEGER, lobby_email INTEGER NOT NULL DEFAULT 0);
"""
DEFAULT_KEY = "live_notes.every_call"


class LivePrefs:
    def __init__(self, path: Path, settings: SettingsStore | None = None) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = connect(path)
        with self._lock, self._db:
            self._db.executescript(SCHEMA)
        self._settings = settings or SettingsStore(path)

    def _row(self, user_id: int) -> tuple | None:
        with self._lock:
            return self._db.execute("SELECT live_notes, lobby_email FROM live_call_prefs WHERE user_id = ?",
                                    (int(user_id),)).fetchone()

    def _upsert(self, user_id: int, column: str, value) -> None:
        with self._lock, self._db:
            self._db.execute(f"INSERT INTO live_call_prefs (user_id, {column}) VALUES (?, ?) "
                             f"ON CONFLICT(user_id) DO UPDATE SET {column} = excluded.{column}",
                             (int(user_id), value))

    # ---- live notes in every call -------------------------------------------------------------------------------
    def default_on(self) -> bool:
        return self._settings.get(DEFAULT_KEY) == "on"

    def set_default(self, on: bool) -> None:
        self._settings.set(DEFAULT_KEY, "on" if on else "off")

    def live_notes_choice(self, user_id: int) -> bool | None:
        """What the person chose; None when they follow the team default."""
        row = self._row(user_id)
        return None if row is None or row[0] is None else bool(row[0])

    def live_notes_every_call(self, user_id: int) -> bool:
        chosen = self.live_notes_choice(user_id)
        return self.default_on() if chosen is None else chosen

    def set_live_notes(self, user_id: int, on: bool | None) -> None:
        """Their own choice, or None to follow the team default again."""
        self._upsert(user_id, "live_notes", None if on is None else int(bool(on)))

    # ---- lobby email --------------------------------------------------------------------------------------------
    def lobby_email(self, user_id: int) -> bool:
        row = self._row(user_id)
        return bool(row[1]) if row is not None else False

    def set_lobby_email(self, user_id: int, on: bool) -> None:
        self._upsert(user_id, "lobby_email", int(bool(on)))
