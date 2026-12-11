"""The audit log: who did what, to which meeting or person, and when.

One row per event in the `audit` table (users.py): when, who (their address, and their account id when they have
one), the action ("viewed a meeting"), what it was done to ("meeting 6", "link 12", a person's address), the meeting's
id, and a short detail ("txt", "member -> admin"). Ids and action names only: never a meeting's title or anything
said in it. Rows are append-only: SQLite triggers refuse to change one, or to delete one younger than a year.

Reads that repeat (a page that reloads, a player asking for the next part of a recording) are one row per person,
action and meeting in READ_EVERY_S. Rows older than KEEP_DAYS are pruned once a day, and a prune that removes rows is
itself on record (RETENTION_RUN). The admin page (web_audit.py) filters by person, action, meeting and dates, and
exports CSV.
"""
from __future__ import annotations

import csv
import io
import logging
import re
import sqlite3
import threading
import time
import weakref
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo

log = logging.getLogger("dialo.audit")
KEEP_DAYS = 400                    # over a year: India's DPDP Rules ask for a year, CERT-In for 180 days
READ_EVERY_S = 30 * 60
MAX_DETAIL = 300
VIEWED_MEETING = "viewed a meeting"
STREAMED_RECORDING = "streamed a recording"
DOWNLOADED_RECORDING = "downloaded a recording"
EXPORTED_TRANSCRIPT = "exported a transcript"
OPENED_SHARE_LINK = "opened a share link"
STREAMED_SHARED_RECORDING = "streamed a shared recording"
DOWNLOADED_SHARED_RECORDING = "downloaded a shared recording"
DOWNLOADED_SHARED_TRANSCRIPT = "downloaded a shared transcript"
RETENTION_RUN = "retention run"
EXPORTED_AUDIT_LOG = "exported the audit log"
CONSENT_OBJECTION = "consent objection"      # a participant objected to being recorded
LINK_VISITOR = "someone with the link"
FIELDS = ("id", "at", "actor", "action", "target", "detail", "actor_id", "meeting_id")
CSV_HEADER = ("When (UTC)", "Who", "Action", "Meeting", "Whom or what", "Detail")
MEETING_TARGET = re.compile(r"meeting (\d{1,18})")
FORMULA_START = ("=", "+", "-", "@", "\t", "\r")

# Before the triggers exist: meeting ids for older rows, and no meeting titles (the old meeting deletions kept them)
BACKFILL = (
    "UPDATE audit SET meeting_id = CAST(substr(target, 9) AS INTEGER) "
    "WHERE meeting_id IS NULL AND target GLOB 'meeting [0-9]*'",
    "UPDATE audit SET meeting_id = CAST(substr(detail, 9) AS INTEGER) "
    "WHERE meeting_id IS NULL AND detail GLOB 'meeting [0-9]*'",
    "UPDATE audit SET meeting_id = CAST(target AS INTEGER), detail = '' "
    "WHERE action = 'deleted meeting' AND target GLOB '[0-9]*'",
    "UPDATE audit SET actor_id = (SELECT id FROM users WHERE users.email = audit.actor) WHERE actor_id IS NULL",
)
SETUP = """
CREATE INDEX IF NOT EXISTS audit_by_time ON audit (at);
CREATE INDEX IF NOT EXISTS audit_by_meeting ON audit (meeting_id) WHERE meeting_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS audit_by_action ON audit (action);
CREATE TRIGGER IF NOT EXISTS audit_append_only BEFORE UPDATE ON audit
BEGIN SELECT RAISE(ABORT, 'the audit log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_kept_a_year BEFORE DELETE ON audit
WHEN old.at >= strftime('%Y-%m-%dT%H:%M:%S', 'now', '-366 days')
BEGIN SELECT RAISE(ABORT, 'audit rows are kept for at least a year'); END;
"""


# ---- the table ----------------------------------------------------------------------------------------------------
def migrate(db: sqlite3.Connection) -> None:
    """Add the account and meeting id columns (filling them in for older rows), the indexes and the triggers."""
    columns = {row[1] for row in db.execute("PRAGMA table_info(audit)")}
    with db:
        for column in ("actor_id", "meeting_id"):
            if column not in columns:
                db.execute(f"ALTER TABLE audit ADD COLUMN {column} INTEGER")
        if "meeting_id" not in columns:
            for statement in BACKFILL:
                db.execute(statement)
    db.executescript(SETUP)


def meeting_in(*texts: str) -> int | None:
    """The meeting a target or detail names ('meeting 6'), if any."""
    for text in texts:
        found = MEETING_TARGET.fullmatch((text or "").strip())
        if found:
            return int(found.group(1))
    return None


def insert(db: sqlite3.Connection, actor: str, action: str, target: str, detail: str, *, at: datetime,
           meeting_id: int | None = None, actor_id: int | None = None) -> None:
    """One row (the caller holds the connection's transaction)."""
    if actor_id is None:
        found = db.execute("SELECT id FROM users WHERE email = ?", (actor,)).fetchone()
        actor_id = found[0] if found else None
    meeting = meeting_id if meeting_id is not None else meeting_in(target, detail)
    db.execute("INSERT INTO audit (at, actor, action, target, detail, actor_id, meeting_id) "
               "VALUES (?, ?, ?, ?, ?, ?, ?)",
               (at.isoformat(), actor, action, target, (detail or "")[:MAX_DETAIL], actor_id, meeting))


def prune(db: sqlite3.Connection, now: datetime, keep_days: int = KEEP_DAYS) -> int:
    """Delete rows older than `keep_days` (never under a year); a prune that removes rows writes RETENTION_RUN."""
    cutoff = now - timedelta(days=max(366, int(keep_days)))
    with db:
        removed = db.execute("DELETE FROM audit WHERE at < ?", (cutoff.isoformat(),)).rowcount
        if removed:
            insert(db, "Dialo", RETENTION_RUN, "audit log", f"{removed} rows older than {keep_days} days", at=now)
    return removed


# ---- reading it back --------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class AuditFilter:
    person: str = ""                  # an address: who did it, or whom it was done to
    action: str = ""
    meeting: int | None = None
    start: date | None = None         # the first day shown, in the viewer's zone
    end: date | None = None           # the last day shown

    def bounds(self, zone: tzinfo) -> tuple[str | None, str | None]:
        """The UTC times the days begin and end, as the log stores them."""
        def at(day: date | None, extra: int) -> str | None:
            if day is None:
                return None
            local = datetime(day.year, day.month, day.day, tzinfo=zone) + timedelta(days=extra)
            return local.astimezone(timezone.utc).isoformat()
        return at(self.start, 0), at(self.end, 1)

    def params(self) -> dict[str, str]:
        """The filter as query parameters (for the export link and paging)."""
        values = {"person": self.person, "action": self.action, "meeting": str(self.meeting or ""),
                  "start": self.start.isoformat() if self.start else "",
                  "end": self.end.isoformat() if self.end else ""}
        return {k: v for k, v in values.items() if v}


def _day(text: str) -> date | None:
    try:
        return date.fromisoformat((text or "").strip()[:10])
    except ValueError:
        return None


def parse_filter(person: str = "", action: str = "", meeting: str = "", start: str = "", end: str = "") -> AuditFilter:
    """A filter from the page's form; anything that doesn't parse is left out."""
    number = (meeting or "").strip()
    return AuditFilter(person=" ".join((person or "").split()).lower()[:254], action=(action or "").strip()[:80],
                       meeting=int(number) if number.isascii() and number.isdigit() and len(number) < 19 else None,
                       start=_day(start), end=_day(end))


def search(db: sqlite3.Connection, where: AuditFilter, zone: tzinfo = timezone.utc, before_id: int | None = None,
           limit: int = 200) -> list[dict]:
    """Rows matching the filter, newest first; `before_id` pages back through older ones."""
    start, end = where.bounds(zone)
    tests = (("(lower(actor) = ? OR lower(target) = ?)", (where.person, where.person) if where.person else None),
             ("action = ?", (where.action,) if where.action else None),
             ("meeting_id = ?", (where.meeting,) if where.meeting is not None else None),
             ("at >= ?", (start,) if start else None), ("at < ?", (end,) if end else None),
             ("id < ?", (int(before_id),) if before_id is not None else None))
    used = [(sql, values) for sql, values in tests if values is not None]
    clause = " AND ".join(sql for sql, _ in used) or "1 = 1"
    rows = db.execute(f"SELECT {', '.join(FIELDS)} FROM audit WHERE {clause} ORDER BY id DESC LIMIT ?",
                      (*(v for _, values in used for v in values), max(1, int(limit)))).fetchall()
    return [dict(zip(FIELDS, row)) for row in rows]


def actions(db: sqlite3.Connection) -> list[str]:
    return [row[0] for row in db.execute("SELECT DISTINCT action FROM audit ORDER BY action")]


def _cell(value) -> str:
    """A CSV cell a spreadsheet shows as text: one that would start a formula gets a leading apostrophe."""
    text = "" if value is None else str(value)
    return "'" + text if text.startswith(FORMULA_START) else text


def to_csv(rows: list[dict]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(CSV_HEADER)
    for row in rows:
        writer.writerow([_cell(row.get(k)) for k in ("at", "actor", "action", "meeting_id", "target", "detail")])
    return out.getvalue()


# ---- writing it from the pages ------------------------------------------------------------------------------------
class _Recent:
    """When each repeated read was last written, so it is written once per READ_EVERY_S."""

    def __init__(self, keep: int = 20_000) -> None:
        self._seen: dict[tuple, float] = {}
        self._keep = keep
        self._lock = threading.Lock()

    def first_in(self, key: tuple, every_s: float) -> bool:
        now = time.monotonic()
        with self._lock:
            if now - self._seen.get(key, -every_s - 1) < every_s:
                return False
            if len(self._seen) >= self._keep:
                self._seen = {k: t for k, t in self._seen.items() if now - t < every_s}
            self._seen[key] = now
            return True


_RECENT: "weakref.WeakKeyDictionary[object, _Recent]" = weakref.WeakKeyDictionary()
_RECENT_LOCK = threading.Lock()


def _recent_for(users) -> _Recent:
    with _RECENT_LOCK:
        if users not in _RECENT:
            _RECENT[users] = _Recent()
        return _RECENT[users]


def record(users, user, action: str, meeting_id: int | None = None, target: str = "", detail: str = "") -> None:
    """One row for something a person (or, with no user, someone holding a share link) did. A failed write is
    logged and the person's request goes on."""
    actor, actor_id = (user.email, user.id) if user is not None else (LINK_VISITOR, None)
    try:
        users.log(actor, action, target or (f"meeting {meeting_id}" if meeting_id is not None else ""), detail,
                  meeting_id=meeting_id, actor_id=actor_id)
    except sqlite3.Error as error:
        log.warning("couldn't write the audit row for %s: %s", action, error.__class__.__name__)


def record_read(users, user, action: str, meeting_id: int | None, target: str = "", detail: str = "",
                every_s: float = READ_EVERY_S) -> bool:
    """`record`, at most once per person, action, meeting and target in `every_s`. True when a row was written."""
    key = (getattr(user, "id", None), action, meeting_id, target)
    if not _recent_for(users).first_in(key, every_s):
        return False
    record(users, user, action, meeting_id, target, detail)
    return True
