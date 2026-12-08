"""Routines: saved questions that run on a schedule, their results, and the lease that lets only one
Dialo process run them."""
from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS routines (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, name TEXT NOT NULL, question TEXT NOT NULL,
    scope TEXT NOT NULL, account TEXT NOT NULL DEFAULT '', cadence TEXT NOT NULL, weekday INTEGER NOT NULL DEFAULT 0,
    at TEXT NOT NULL, email INTEGER NOT NULL DEFAULT 0, enabled INTEGER NOT NULL DEFAULT 1,
    next_run_at TEXT, last_run_at TEXT, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS routines_by_user ON routines (user_id);
CREATE TABLE IF NOT EXISTS routine_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, routine_id INTEGER NOT NULL, ran_at TEXT NOT NULL, ok INTEGER NOT NULL,
    answer TEXT NOT NULL DEFAULT '{}', error TEXT NOT NULL DEFAULT '', emailed INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS routine_runs_by_routine ON routine_runs (routine_id, id);
CREATE TABLE IF NOT EXISTS worker_leases (name TEXT PRIMARY KEY, holder TEXT NOT NULL, until TEXT NOT NULL);
"""
COLUMNS = ("id, user_id, name, question, scope, account, cadence, weekday, at, email, enabled, next_run_at, "
           "last_run_at, created_at")
MAX_ROUTINES = 20
KEEP_RUNS = 30


@dataclass(frozen=True)
class Spec:
    name: str
    question: str
    scope: str                    # mine | team | account
    account: str                  # the account's domain when scope is "account"
    cadence: str                  # daily | weekly
    weekday: int                  # 0 = Monday (weekly only)
    at: str                       # HH:MM, this machine's local time
    email: bool


@dataclass(frozen=True)
class Routine:
    id: int
    user_id: int
    spec: Spec
    enabled: bool
    next_run_at: str | None
    last_run_at: str | None
    created_at: str


@dataclass(frozen=True)
class Run:
    id: int
    routine_id: int
    ran_at: str
    ok: bool
    answer: dict
    error: str
    emailed: bool


def _routine(row: tuple) -> Routine:
    (rid, user_id, name, question, scope, account, cadence, weekday, at, email, enabled, next_run, last_run,
     created) = row
    return Routine(rid, user_id, Spec(name, question, scope, account, cadence, int(weekday), at, bool(email)),
                   bool(enabled), next_run, last_run, created)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class RoutineStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False, timeout=10)
        with self._lock, self._db:
            self._db.executescript(SCHEMA)

    def _rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def _write(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock, self._db:
            return self._db.execute(sql, params)

    # ---- routines ------------------------------------------------------------------------------
    def add(self, user_id: int, spec: Spec, next_run_at: str) -> Routine | None:
        if len(self.routines(user_id)) >= MAX_ROUTINES:
            return None
        cursor = self._write(f"INSERT INTO routines ({COLUMNS}) VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, NULL, ?)",
                             (user_id, spec.name, spec.question, spec.scope, spec.account, spec.cadence, spec.weekday,
                              spec.at, int(spec.email), next_run_at, _now()))
        return self.routine(user_id, int(cursor.lastrowid))

    def update(self, user_id: int, routine_id: int, spec: Spec, next_run_at: str) -> bool:
        cursor = self._write("UPDATE routines SET name = ?, question = ?, scope = ?, account = ?, cadence = ?, "
                             "weekday = ?, at = ?, email = ?, next_run_at = ? WHERE id = ? AND user_id = ?",
                             (spec.name, spec.question, spec.scope, spec.account, spec.cadence, spec.weekday, spec.at,
                              int(spec.email), next_run_at, routine_id, user_id))
        return cursor.rowcount == 1

    def routines(self, user_id: int) -> list[Routine]:
        return [_routine(r) for r in self._rows(f"SELECT {COLUMNS} FROM routines WHERE user_id = ? ORDER BY id",
                                                (user_id,))]

    def routine(self, user_id: int, routine_id: int) -> Routine | None:
        found = self._rows(f"SELECT {COLUMNS} FROM routines WHERE id = ? AND user_id = ?", (routine_id, user_id))
        return _routine(found[0]) if found else None

    def due(self, now: datetime) -> list[Routine]:
        return [_routine(r) for r in self._rows(f"SELECT {COLUMNS} FROM routines WHERE enabled = 1 AND "
                                                "next_run_at IS NOT NULL AND next_run_at <= ? ORDER BY next_run_at",
                                                (now.astimezone(timezone.utc).isoformat(),))]

    def set_enabled(self, user_id: int, routine_id: int, enabled: bool, next_run_at: str | None) -> bool:
        cursor = self._write("UPDATE routines SET enabled = ?, next_run_at = ? WHERE id = ? AND user_id = ?",
                             (int(enabled), next_run_at, routine_id, user_id))
        return cursor.rowcount == 1

    def scheduled(self, routine_id: int, next_run_at: str | None, ran_at: str | None = None) -> None:
        if ran_at is None:
            self._write("UPDATE routines SET next_run_at = ? WHERE id = ?", (next_run_at, routine_id))
        else:
            self._write("UPDATE routines SET next_run_at = ?, last_run_at = ? WHERE id = ?",
                        (next_run_at, ran_at, routine_id))

    def delete(self, user_id: int, routine_id: int) -> bool:
        if self.routine(user_id, routine_id) is None:
            return False
        self._write("DELETE FROM routine_runs WHERE routine_id = ?", (routine_id,))
        self._write("DELETE FROM routines WHERE id = ? AND user_id = ?", (routine_id, user_id))
        return True

    # ---- runs ----------------------------------------------------------------------------------
    def record_run(self, routine_id: int, ok: bool, answer: dict, error: str = "") -> Run:
        ran_at = _now()
        cursor = self._write("INSERT INTO routine_runs (routine_id, ran_at, ok, answer, error) VALUES (?, ?, ?, ?, ?)",
                             (routine_id, ran_at, int(ok), json.dumps(answer), (error or "")[:300]))
        self._write("DELETE FROM routine_runs WHERE routine_id = ? AND id NOT IN (SELECT id FROM routine_runs "
                    "WHERE routine_id = ? ORDER BY id DESC LIMIT ?)", (routine_id, routine_id, KEEP_RUNS))
        return Run(int(cursor.lastrowid), routine_id, ran_at, ok, answer, error or "", False)

    def mark_emailed(self, run_id: int) -> None:
        self._write("UPDATE routine_runs SET emailed = 1 WHERE id = ?", (run_id,))

    def runs(self, user_id: int, routine_id: int, limit: int = 10) -> list[Run]:
        if self.routine(user_id, routine_id) is None:
            return []
        found = self._rows("SELECT id, routine_id, ran_at, ok, answer, error, emailed FROM routine_runs "
                           "WHERE routine_id = ? ORDER BY id DESC LIMIT ?", (routine_id, limit))
        return [Run(i, r, at, bool(ok), json.loads(answer or "{}"), error, bool(emailed))
                for i, r, at, ok, answer, error, emailed in found]

    # ---- one runner across processes -----------------------------------------------------------
    def lease(self, name: str, holder: str, ttl: timedelta, now: datetime) -> bool:
        """Take or renew the named lease; False while another process holds an unexpired one."""
        until, stamp = (now + ttl).astimezone(timezone.utc).isoformat(), now.astimezone(timezone.utc).isoformat()
        with self._lock, self._db:
            self._db.execute("INSERT OR IGNORE INTO worker_leases (name, holder, until) VALUES (?, ?, ?)",
                             (name, holder, until))
            cursor = self._db.execute("UPDATE worker_leases SET holder = ?, until = ? WHERE name = ? AND "
                                      "(holder = ? OR until < ?)", (holder, until, name, holder, stamp))
            return cursor.rowcount == 1 or self._db.execute(
                "SELECT holder FROM worker_leases WHERE name = ?", (name,)).fetchone()[0] == holder
