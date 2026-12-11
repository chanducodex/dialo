"""Local SQLite store for analyses and HubSpot sync history (one file under the data dir)."""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path

from pydantic import ValidationError

from dialo_intel.db import columns, connect, migrate
from dialo_intel.models import StoredAnalysis
from dialo_intel.search_index import SearchIndex

log = logging.getLogger("dialo.store")
IN_BATCH = 500                    # values per IN (...) list: SQLite caps the parameters in one statement

SCHEMA = """
CREATE TABLE IF NOT EXISTS analyses (
    meeting_key TEXT PRIMARY KEY,
    analyzed_at TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meetings (
    meeting_id INTEGER PRIMARY KEY,
    owner_id INTEGER NOT NULL,
    platform TEXT NOT NULL,
    native_id TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS meetings_by_link ON meetings (platform, native_id);
CREATE TABLE IF NOT EXISTS questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    scope TEXT NOT NULL,
    question TEXT NOT NULL,
    answer TEXT NOT NULL,
    asked_at TEXT NOT NULL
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


def _utc(stamp: str) -> datetime | None:
    try:
        when = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return None
    return when.replace(tzinfo=timezone.utc) if when.tzinfo is None else when.astimezone(timezone.utc)


def _known_fields_only(payload: str, error: ValidationError) -> dict | None:
    """The stored report without the fields this version doesn't know, when unknown fields are its only problem.
    Stored models forbid extra fields (they validate Claude's answer too), so this is how a report saved by a newer
    Dialo still loads after a rollback. None when anything else is wrong with it."""
    problems = error.errors()
    if not problems or any(p.get("type") != "extra_forbidden" for p in problems):
        return None
    try:
        data = json.loads(payload)
        for problem in problems:
            *parents, field = problem["loc"]
            holder = data
            for step in parents:
                holder = holder[step]
            holder.pop(field, None)
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        return None
    return data if isinstance(data, dict) else None


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.path = path
        self._db = connect(path)
        self._db.executescript(SCHEMA)
        # owner_id came with sign-in: when this start adds it, the caller gives the old rows to their recorder
        self.added_owner_column = "owner_id" not in columns(self._db, "analyses")
        migrate(self._db)                   # owner_id, ai_title and the indexes (db.MIGRATIONS)
        self.search = SearchIndex.for_store(self, path)      # full-text search over the reports, for Dialo AI

    def save(self, stored: StoredAnalysis) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT OR REPLACE INTO analyses (meeting_key, analyzed_at, payload, owner_id, ai_title) "
                             "VALUES (?, ?, ?, ?, ?)", (meeting_key(stored), stored.analyzed_at.isoformat(),
                                                        stored.model_dump_json(), stored.meeting.owner_id,
                                                        stored.analysis.ai_title or None))
        self.search.add(stored, self.meeting_rows)

    def adopt_unowned(self, owner_id: int) -> int:
        """Give analyses saved before sign-in existed to the account that recorded them."""
        with self._lock, self._db:
            return self._db.execute("UPDATE analyses SET owner_id = ? WHERE owner_id IS NULL",
                                    (int(owner_id),)).rowcount

    def owner_of(self, key) -> int | None:
        rows = self._rows("SELECT owner_id FROM analyses WHERE meeting_key = ?", (meeting_key(key),))
        return rows[0][0] if rows and rows[0][0] is not None else None

    def _rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def _rows_in(self, sql: str, values) -> list[tuple]:
        """`sql` with `{marks}` where the IN list goes, run over every value once, in batches of IN_BATCH."""
        wanted = list(dict.fromkeys(values))
        return [row for start in range(0, len(wanted), IN_BATCH)
                for part in [wanted[start:start + IN_BATCH]]
                for row in self._rows(sql.format(marks=", ".join("?" * len(part))), tuple(part))]

    @staticmethod
    def _load(payload: str) -> StoredAnalysis | None:
        try:
            return StoredAnalysis.model_validate_json(payload)
        except ValidationError as error:
            known = _known_fields_only(payload, error)    # written by a newer Dialo (a rollback): drop what's new
            if known is not None:
                try:
                    return StoredAnalysis.model_validate(known)
                except ValidationError as again:
                    error = again
            log.warning("skipping a stored analysis that no longer loads (%d errors)", error.error_count())
            return None

    def get(self, key) -> StoredAnalysis | None:
        rows = self._rows("SELECT payload FROM analyses WHERE meeting_key = ?", (meeting_key(key),))
        return self._load(rows[0][0]) if rows else None

    def all(self, owner_id: int | None = None) -> list[StoredAnalysis]:
        """Every analysis, newest first; only one account's when owner_id is given."""
        if owner_id is None:
            rows = self._rows("SELECT payload FROM analyses ORDER BY analyzed_at DESC")
        else:
            rows = self._rows("SELECT payload FROM analyses WHERE owner_id = ? ORDER BY analyzed_at DESC",
                              (int(owner_id),))
        loaded = (self._load(r[0]) for r in rows)
        return [s for s in loaded if s is not None]

    def ai_titles(self, keys) -> dict[str, str]:
        """The AI titles of these meetings, by meeting key (meetings without one are left out): a list can name its
        untitled meetings without loading whole analyses."""
        rows = self._rows_in("SELECT meeting_key, ai_title FROM analyses WHERE ai_title IS NOT NULL AND ai_title <> '' "
                             "AND meeting_key IN ({marks})", (meeting_key(k) for k in keys))
        return {key: title for key, title in rows}

    def get_many(self, keys) -> dict[str, StoredAnalysis]:
        """Analyses for these meetings only, by meeting key."""
        rows = self._rows_in("SELECT meeting_key, payload FROM analyses WHERE meeting_key IN ({marks})",
                             (meeting_key(k) for k in keys))
        loaded = {key: self._load(payload) for key, payload in rows}
        return {key: value for key, value in loaded.items() if value is not None}

    def analyzed_times(self, keys) -> dict[str, datetime]:
        """When each of these meetings was last analysed, by meeting key, without loading the reports."""
        rows = self._rows_in("SELECT meeting_key, analyzed_at FROM analyses WHERE meeting_key IN ({marks})",
                             (meeting_key(k) for k in keys))
        found = {key: _utc(at) for key, at in rows}
        return {key: at for key, at in found.items() if at is not None}

    # ---- which account recorded which meeting (for "everyone in the meeting can open it") -------
    def remember_meetings(self, rows) -> None:
        keep = [(int(r["id"]), int(r["user_id"]), (r.get("platform") or "").lower(), str(r.get("native_meeting_id")),
                 json.dumps({k: r.get(k) for k in ("id", "user_id", "platform", "native_meeting_id", "status",
                                                   "start_time", "end_time", "data")}, ensure_ascii=False))
                for r in rows if r.get("id") is not None and isinstance(r.get("user_id"), int)
                and r.get("platform") and r.get("native_meeting_id")]
        if keep:                            # an unchanged row is left as it is: a page load mostly writes nothing
            with self._lock, self._db:
                self._db.executemany(
                    "INSERT INTO meetings (meeting_id, owner_id, platform, native_id, payload) VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT (meeting_id) DO UPDATE SET owner_id = excluded.owner_id, platform = excluded.platform, "
                    "native_id = excluded.native_id, payload = excluded.payload "
                    "WHERE meetings.payload IS NOT excluded.payload", keep)

    def meeting_owner(self, meeting_id: int) -> int | None:
        rows = self._rows("SELECT owner_id FROM meetings WHERE meeting_id = ?", (int(meeting_id),))
        return rows[0][0] if rows else self.owner_of(meeting_id)

    def recorded_by_others(self, platform: str, native_id: str, owner_id: int) -> list[dict]:
        """Rows other accounts hold for the same meeting link (every occurrence: callers check the time)."""
        rows = self._rows("SELECT payload FROM meetings WHERE platform = ? AND native_id = ? AND owner_id <> ?",
                          ((platform or "").lower(), str(native_id), int(owner_id)))
        return [json.loads(r[0]) for r in rows]

    def recorded_for_invitee(self, email: str, owner_id: int) -> list[dict]:
        """Rows other accounts hold whose calendar invite lists this email."""
        needle = (email or "").strip().lower()
        if not needle:
            return []
        rows = self._rows("SELECT payload FROM meetings WHERE owner_id <> ? AND instr(lower(payload), ?) > 0",
                          (int(owner_id), needle))
        return [json.loads(r[0]) for r in rows]

    def meeting_rows(self, meeting_ids) -> dict[int, dict]:
        """The remembered engine rows (with their invites) for these meetings."""
        rows = self._rows_in("SELECT meeting_id, payload FROM meetings WHERE meeting_id IN ({marks})",
                             (int(i) for i in meeting_ids if i is not None))
        return {meeting_id: json.loads(payload) for meeting_id, payload in rows}

    def remembered(self, owners, limit: int, skip_statuses=()) -> list[dict]:
        """The newest `limit` remembered rows of these engine accounts (by calendar time, else start, as
        sharing.meeting_time dates them), leaving out rows in `skip_statuses`: the Team list pages through
        colleagues' meetings here, so it never asks the engine once per person."""
        owners = sorted({int(o) for o in owners if o is not None})
        skip = tuple(str(s).lower() for s in skip_statuses)
        if not owners:
            return []
        unless = f"AND lower(coalesce(json_extract(payload, '$.status'), '')) NOT IN ({', '.join('?' * len(skip))}) " \
            if skip else ""
        rows = self._rows(f"SELECT payload FROM meetings WHERE owner_id IN ({', '.join('?' * len(owners))}) " + unless +
                          "ORDER BY coalesce(json_extract(payload, '$.data.scheduled_at'), "
                          "json_extract(payload, '$.start_time'), '') DESC, meeting_id DESC LIMIT ?",
                          (*owners, *skip, max(0, int(limit))))
        return [json.loads(r[0]) for r in rows]

    def deal_ids(self, keys) -> dict[str, str]:
        """The HubSpot deal each meeting was last sent (or previewed) to, by meeting key."""
        rows = self._rows_in("SELECT meeting_key, deal_id FROM hubspot_syncs WHERE deal_id IS NOT NULL AND meeting_key IN "
                             "({marks}) ORDER BY id", (meeting_key(k) for k in keys))
        return {key: deal for key, deal in rows}           # a meeting's rows share a batch: its latest sync wins

    def forget_meeting(self, meeting_id: int) -> None:
        """Drop everything Dialo keeps about a meeting that was deleted."""
        key = meeting_key(meeting_id)
        with self._lock, self._db:
            for sql in ("DELETE FROM analyses WHERE meeting_key = ?", "DELETE FROM hubspot_syncs WHERE meeting_key = ?",
                        "DELETE FROM questions WHERE scope = 'meeting:' || ?"):
                self._db.execute(sql, (key,))
            self._db.execute("DELETE FROM meetings WHERE meeting_id = ?", (int(meeting_id),))
            for row_id, answer in self._db.execute("SELECT id, answer FROM questions WHERE scope = 'all'").fetchall():
                if int(meeting_id) in (json.loads(answer).get("cites") or []):
                    self._db.execute("DELETE FROM questions WHERE id = ?", (row_id,))
        self.search.forget(key)

    # ---- Dialo AI history ---------------------------------------------------------------------
    def save_question(self, user_id: int, scope: str, question: str, answer: dict) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT INTO questions (user_id, scope, question, answer, asked_at) VALUES (?, ?, ?, ?, ?)",
                             (int(user_id), scope, question, json.dumps(answer), datetime.now(timezone.utc).isoformat()))

    def questions(self, user_id: int, scope: str, limit: int = 10) -> list[dict]:
        rows = self._rows("SELECT question, answer, asked_at FROM questions WHERE user_id = ? AND scope = ? "
                          "ORDER BY id DESC LIMIT ?", (int(user_id), scope, int(limit)))
        return [{"question": q, "answer": json.loads(a), "asked_at": at} for q, a, at in rows]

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
