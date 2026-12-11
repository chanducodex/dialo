"""Full-text search over meeting reports (SQLite FTS5), so Dialo AI answers from the reports that match a question.

One row per analysed meeting: its title; summary; notes (key points, decisions, next steps and the customer facts);
action items; risks; competitors; custom field values; the account (the invite's email domains); and the people (the
invite's names and addresses, and who recorded it). The Store keeps the index in step: a saved analysis is indexed
again, a forgotten meeting is dropped, and reports saved before the index existed are indexed when the store opens.

The index decides nothing about who may read what: every search is limited to the meeting keys the caller passes,
which are the meetings the person may see (so other people's private meetings are never among them). Words are
matched by their stem ("credentialed" finds "credentialing") and ranked by BM25, with a match in the title, account
or competitors counting for more than one in the notes.

FTS5 ships with Python's SQLite almost everywhere. Where it doesn't, `available` is False, nothing is indexed and
`search` returns None, so callers fall back to the newest reports.
"""
from __future__ import annotations

import logging
import re
import sqlite3
import threading
from datetime import timezone
from pathlib import Path
from typing import Callable, Iterable, Sequence

from dialo_intel.db import connect
from dialo_intel.models import StoredAnalysis

log = logging.getLogger("dialo.search")
INDEX_VERSION = "1"                  # a change to the columns or what fills them rebuilds the index once
MAX_RESULTS = 40
COLUMNS = ("title", "summary", "notes", "actions", "risks", "competitors", "fields", "account", "people")
WEIGHTS = (4.0, 2.0, 1.0, 1.5, 1.5, 2.0, 1.0, 3.0, 2.0)          # BM25 weight of each column, in COLUMNS order
WORDY = re.compile(r"[^\W_]", re.UNICODE)
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS report_search_rows (
    id INTEGER PRIMARY KEY AUTOINCREMENT, meeting_key TEXT NOT NULL UNIQUE, started_at TEXT);
CREATE VIRTUAL TABLE IF NOT EXISTS report_search USING fts5({", ".join(COLUMNS)},
    tokenize = 'porter unicode61 remove_diacritics 2');
CREATE TABLE IF NOT EXISTS report_search_meta (name TEXT PRIMARY KEY, value TEXT NOT NULL);
"""
DROP = ("DROP TABLE IF EXISTS report_search; DROP TABLE IF EXISTS report_search_rows; "
        "DROP TABLE IF EXISTS report_search_meta;")

RowLookup = Callable[[Iterable[int]], dict]


def fts5_available(db: sqlite3.Connection) -> bool:
    """Whether this SQLite was built with FTS5."""
    try:
        db.execute("CREATE VIRTUAL TABLE temp.fts5_probe USING fts5(x)")
        db.execute("DROP TABLE temp.fts5_probe")
        return True
    except sqlite3.Error:
        return False


def fts_query(terms: Sequence[str]) -> str:
    """The terms as an FTS5 query that matches any of them: each one a quoted string, so nothing a person types
    is read as query syntax (OR, NEAR, *, column filters)."""
    quoted = ['"' + term.replace('"', '""') + '"' for term in terms if term and WORDY.search(term)]
    return " OR ".join(quoted)


def _key(stored: StoredAnalysis) -> str:
    m = stored.meeting
    return str(m.meeting_id) if m.meeting_id is not None else f"{m.platform}:{m.native_id}"


def _lines(*parts) -> str:
    return "\n".join(str(p) for p in parts if p)


def _notes(a) -> str:
    return _lines(*a.key_points, *a.decisions, *a.next_steps, *a.prospect_info, *a.use_case, *a.pain_points,
                  *a.product_discussion, *a.customer_reactions, *a.products_discussed, a.decision_process_summary,
                  *(q.question for q in a.questions_asked), *(s.signal for s in a.buying_signals))


def _invite(row: dict | None) -> tuple[str, str]:
    """(the invite's email domains, its names and addresses). A row shaped otherwise has no invite."""
    data = (row or {}).get("data")
    listed = data.get("attendees") if isinstance(data, dict) else None
    attendees = [g for g in listed if isinstance(g, dict)] if isinstance(listed, list) else []
    emails = [str(g.get("email") or "") for g in attendees]
    domains = dict.fromkeys(e.rsplit("@", 1)[-1].lower() for e in emails if "@" in e)
    return " ".join(domains), _lines(*(str(g.get("name") or "") for g in attendees), *emails)


def _document(stored: StoredAnalysis, row: dict | None, owner: str) -> tuple[str, ...]:
    a, ref = stored.analysis, stored.meeting
    account, people = _invite(row)
    return (_lines(ref.title, a.ai_title), a.summary, _notes(a),
            _lines(*(f"{i.task} {i.owner} {i.due}" for i in a.action_items)),
            _lines(*(f"{r.flag} {r.impact} {r.quote}" for r in a.risk_flags)),
            _lines(*(f"{c.name} {c.context}" for c in a.competitors)),
            _lines(*(f"{k.replace('_', ' ')} {v}" for k, v in a.custom_fields.items() if v)),
            account, _lines(people, owner))


class SearchIndex:
    def __init__(self, path: Path | str) -> None:
        self._lock = threading.Lock()
        self._db = connect(str(path))
        self.available = fts5_available(self._db)
        self.needs_build = False
        if not self.available:
            log.warning("this SQLite has no FTS5: Dialo AI answers from the newest meeting reports")
            return
        with self._lock, self._db:
            version = self._version()
            if version != INDEX_VERSION:
                self._db.executescript(DROP)
            self._db.executescript(SCHEMA)
            self.needs_build = version != INDEX_VERSION       # the version is written once a build has finished

    @classmethod
    def for_store(cls, store, path: Path | str) -> "SearchIndex":
        """The index beside a Store's tables, filled from its reports when it is new."""
        index = cls(path)
        if index.needs_build:
            index.build(store.all(), store.meeting_rows)
        return index

    def _version(self) -> str | None:
        try:
            row = self._db.execute("SELECT value FROM report_search_meta WHERE name = 'version'").fetchone()
        except sqlite3.Error:                    # no index yet
            return None
        return row[0] if row else None

    def _owner(self, owner_id: int | None) -> str:
        """Who recorded it, by name and address, when Dialo's people live in the same database."""
        if owner_id is None:
            return ""
        try:
            row = self._db.execute("SELECT coalesce(name, ''), email FROM users WHERE engine_user_id = ?",
                                   (int(owner_id),)).fetchone()
        except sqlite3.Error:                    # an index on its own (no people table)
            return ""
        return " ".join(row) if row else ""

    def _put(self, stored: StoredAnalysis, row: dict | None) -> None:
        key, ref = _key(stored), stored.meeting
        when = (ref.started_at or stored.analyzed_at).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        self._drop(key)
        cursor = self._db.execute("INSERT INTO report_search_rows (meeting_key, started_at) VALUES (?, ?)", (key, when))
        self._db.execute(f"INSERT INTO report_search (rowid, {', '.join(COLUMNS)}) VALUES (?{', ?' * len(COLUMNS)})",
                         (cursor.lastrowid, *_document(stored, row, self._owner(ref.owner_id))))

    def _drop(self, key: str) -> None:
        found = self._db.execute("SELECT id FROM report_search_rows WHERE meeting_key = ?", (key,)).fetchone()
        if found:
            self._db.execute("DELETE FROM report_search WHERE rowid = ?", (found[0],))
            self._db.execute("DELETE FROM report_search_rows WHERE id = ?", (found[0],))

    @staticmethod
    def _row_of(stored: StoredAnalysis, rows: RowLookup | None) -> dict | None:
        meeting_id = stored.meeting.meeting_id
        return rows([meeting_id]).get(int(meeting_id)) if rows is not None and meeting_id is not None else None

    def add(self, stored: StoredAnalysis, rows: RowLookup | None = None) -> None:
        """Index (or index again) one meeting's report. `rows` looks up the remembered engine rows, for the invite.
        A failure is logged and never stops the report being saved: Dialo AI then finds it among the newest."""
        if not self.available:
            return
        try:
            row = self._row_of(stored, rows)
            with self._lock, self._db:
                self._put(stored, row)
        except sqlite3.Error as error:
            log.warning("couldn't index a meeting report for search: %s", error.__class__.__name__)

    def build(self, analyses: Iterable[StoredAnalysis], rows: RowLookup | None = None) -> int:
        """Index every report given, in one go (a new or rebuilt index), then mark the index built. A build that
        fails or is cut short leaves it unmarked, so the next start builds it again."""
        if not self.available:
            return 0
        reports = list(analyses)
        try:
            found = rows([s.meeting.meeting_id for s in reports if s.meeting.meeting_id is not None]) if rows else {}
            with self._lock, self._db:
                for stored in reports:
                    self._put(stored, found.get(stored.meeting.meeting_id))
                self._db.execute("INSERT OR REPLACE INTO report_search_meta VALUES ('version', ?)", (INDEX_VERSION,))
        except sqlite3.Error as error:
            log.warning("couldn't build the report search index: %s", error.__class__.__name__)
            return 0
        self.needs_build = False
        log.info("indexed %d meeting reports for search", len(reports))
        return len(reports)

    def forget(self, key) -> None:
        """Drop a meeting's report. A failure is logged: search only ever returns meetings the caller may see,
        and a forgotten meeting is no longer among them."""
        if not self.available:
            return
        try:
            with self._lock, self._db:
                self._drop(str(key))
        except sqlite3.Error as error:
            log.warning("couldn't drop a meeting report from search: %s", error.__class__.__name__)

    def search(self, terms: Sequence[str], allowed: Iterable[str], limit: int = MAX_RESULTS) -> list[str] | None:
        """The allowed meeting keys whose reports match any of the terms, best match first; None without FTS5."""
        if not self.available:
            return None
        query, wanted = fts_query(terms), {str(k) for k in allowed}
        if not query or not wanted:
            return []
        weights = ", ".join(str(w) for w in WEIGHTS)
        try:
            with self._lock:
                rows = self._db.execute(
                    "SELECT r.meeting_key FROM report_search "
                    "JOIN report_search_rows AS r ON r.id = report_search.rowid "
                    f"WHERE report_search MATCH ? ORDER BY bm25(report_search, {weights})", (query,)).fetchall()
        except sqlite3.Error as error:           # never expected: every term is quoted
            log.warning("report search failed: %s", error.__class__.__name__)
            return []
        return [key for (key,) in rows if key in wanted][:max(0, int(limit))]
