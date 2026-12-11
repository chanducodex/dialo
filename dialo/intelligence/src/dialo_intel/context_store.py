"""The company context in SQLite: every saved version (the newest is current), and the meeting type a rep chose for a
meeting. A fresh database starts at version 1, the built-in context.

The transcription key terms are also written to a plain file when DIALO_KEYTERMS_FILE names one, so the speech
adapter can read them (it re-reads the file when it changes).
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

from dialo_intel.company_context import DEFAULT_CONTEXT, CompanyContext, from_dict, to_dict
from dialo_intel.db import connect

log = logging.getLogger("dialo.context")
SCHEMA = """
CREATE TABLE IF NOT EXISTS company_context (
    version INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT NOT NULL, saved_at TEXT NOT NULL, saved_by TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meeting_type_choices (
    meeting_id INTEGER PRIMARY KEY, type_name TEXT NOT NULL, chosen_by TEXT NOT NULL, chosen_at TEXT NOT NULL);
"""
SEEDED_BY = "Dialo"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ContextStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = connect(path)
        with self._lock, self._db:
            self._db.executescript(SCHEMA)
            if self._db.execute("SELECT 1 FROM company_context LIMIT 1").fetchone() is None:
                self._db.execute("INSERT INTO company_context (body, saved_at, saved_by) VALUES (?, ?, ?)",
                                 (json.dumps(to_dict(DEFAULT_CONTEXT)), _now(), SEEDED_BY))

    def _one(self, sql: str, params: tuple = ()) -> tuple | None:
        with self._lock:
            return self._db.execute(sql, params).fetchone()

    def current(self) -> CompanyContext:
        row = self._one("SELECT version, body FROM company_context ORDER BY version DESC LIMIT 1")
        return from_dict(json.loads(row[1]), row[0]) if row else DEFAULT_CONTEXT

    def get(self, version: int) -> CompanyContext | None:
        row = self._one("SELECT version, body FROM company_context WHERE version = ?", (int(version),))
        return from_dict(json.loads(row[1]), row[0]) if row else None

    def save(self, context: CompanyContext, actor: str) -> CompanyContext:
        with self._lock, self._db:
            cursor = self._db.execute("INSERT INTO company_context (body, saved_at, saved_by) VALUES (?, ?, ?)",
                                      (json.dumps(to_dict(context)), _now(), actor))
        return self.get(int(cursor.lastrowid)) or context

    def history(self, limit: int = 10) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT version, saved_at, saved_by FROM company_context ORDER BY version DESC "
                                    "LIMIT ?", (int(limit),)).fetchall()
        return [{"version": v, "saved_at": at, "saved_by": by} for v, at, by in rows]

    # ---- a rep's choice of meeting type ---------------------------------------------------------------
    def choose_type(self, meeting_id: int, type_name: str, actor: str) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT INTO meeting_type_choices VALUES (?, ?, ?, ?) ON CONFLICT(meeting_id) DO UPDATE "
                             "SET type_name = excluded.type_name, chosen_by = excluded.chosen_by, "
                             "chosen_at = excluded.chosen_at", (int(meeting_id), type_name, actor, _now()))

    def chosen_type(self, meeting_id: int) -> str | None:
        row = self._one("SELECT type_name FROM meeting_type_choices WHERE meeting_id = ?", (int(meeting_id),))
        return row[0] if row else None

    def forget_choice(self, meeting_id: int) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM meeting_type_choices WHERE meeting_id = ?", (int(meeting_id),))


def analysis_context(service, meeting_id: int) -> tuple[CompanyContext | None, str | None]:
    """The company context for analysing this meeting and the type its rep chose (None: Claude picks). Without a
    context store (the command line) the analysis uses the built-in context."""
    store = getattr(service, "company_context", None)
    if store is None:
        return None, None
    context = store.current()
    chosen = context.type_named(store.chosen_type(meeting_id))
    return context, chosen.name if chosen else None


def ensure_keyterms_file(path: str, terms: tuple[str, ...]) -> None:
    """Write the key terms file when it is set but not there yet (a new install, or a new DIALO_KEYTERMS_FILE), so
    transcription has the current list before anyone saves. An existing file waits for the next save."""
    if not path:
        return
    try:
        missing = not Path(path).exists()
    except OSError as error:                      # a folder Dialo may not look in: say so, never stop the app
        log.warning("could not check the key terms file: %s", error.__class__.__name__)
        return
    if missing:
        write_keyterms(path, terms)


def write_keyterms(path: str, terms: tuple[str, ...]) -> bool:
    """Write the key terms for the speech adapter, one per line, replacing the file in one step. False on failure."""
    if not path:
        return False
    target, temp = Path(path), ""
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        handle, temp = tempfile.mkstemp(dir=str(target.parent), prefix=".keyterms-", suffix=".tmp")
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write("# Written by Dialo's Company context page: one term per line\n")
            out.writelines(f"{term}\n" for term in terms)
        os.replace(temp, target)
        return True
    except OSError as error:
        log.warning("could not write the key terms file: %s", error.__class__.__name__)
        if temp and os.path.exists(temp):
            os.remove(temp)
        return False
