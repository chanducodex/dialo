"""Why a meeting has no notes yet, kept across restarts: every analysis that failed (automatic or asked for), what
kind of failure it was, and when Dialo tries again on its own.

* An outage (Claude or the API timing out, overloaded, rate limiting or unreachable; the API key stopped, refused,
  out of credit or without the chosen model, until an admin fixes it; the meeting engine down) is retried with
  growing gaps, 1, 2, 4 ... up to 30 minutes, for as long as the meeting is inside the look-back window,
  so notes arrive soon after a service comes back however long it was away.
* No transcript yet counts toward a cap: three tries, 15 minutes apart.
* Anything else (Claude declined, its answer didn't fit the report, the meeting is gone) is also tried three times:
  a repeat would only cost the same again.

The row is removed when an analysis succeeds or the meeting is deleted.
"""
from __future__ import annotations

import subprocess
import threading
from collections.abc import Iterator, MutableMapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pydantic import ValidationError

from dialo_intel.db import connect, table_exists
from dialo_intel.engine_client import EngineError
from dialo_intel.llm import LlmError

OUTAGE, NO_TRANSCRIPT, REJECTED = "outage", "no-transcript", "rejected"
MAX_COUNTED = 3                                 # tries for a failure that isn't an outage
COUNTED_GAP = timedelta(minutes=15)
FIRST_GAP, MAX_GAP = timedelta(minutes=1), timedelta(minutes=30)
MAX_ERROR = 300
NO_TRANSCRIPT_TEXT = "no transcript"
OUTAGE_ERRORS = frozenset({"APITimeoutError", "APIConnectionError", "RateLimitError", "InternalServerError",
                           "OverloadedError", "ServiceUnavailableError", "TimeoutException", "ConnectTimeout",
                           "ReadTimeout", "WriteTimeout", "PoolTimeout", "ConnectError", "ReadError",
                           "RemoteProtocolError"})
OUTAGE_WORDS = ("took too long", "timed out", "can't reach", "cannot reach", "rate limit", "try again",
                "failed (exit", "overloaded", "api key", "credit balance")
OUTAGE_STATUSES = frozenset({401, 403, 408, 429})   # a stopped or wrong key, a timeout, rate limiting (and any 5xx)
SCHEMA = """
CREATE TABLE IF NOT EXISTS analysis_attempts (
    meeting_id INTEGER PRIMARY KEY,
    tries INTEGER NOT NULL,
    counted INTEGER NOT NULL,
    kind TEXT NOT NULL,
    error TEXT NOT NULL,
    failed_at TEXT NOT NULL,
    retry_at TEXT
);
"""


@dataclass(frozen=True)
class Attempt:
    meeting_id: int
    tries: int
    counted: int                                # the tries that count toward MAX_COUNTED
    kind: str
    error: str
    failed_at: datetime
    retry_at: datetime | None                   # None: no more automatic tries


def _causes(error: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        yield error
        error = error.__cause__ or error.__context__


def _outage(error: BaseException) -> bool:
    if isinstance(error, EngineError):
        return error.status is None or error.status >= 500 or error.status in OUTAGE_STATUSES
    if isinstance(error, (TimeoutError, ConnectionError, subprocess.TimeoutExpired)):
        return True
    status = getattr(error, "status_code", None)
    return type(error).__name__ in OUTAGE_ERRORS or (isinstance(status, int)
                                                     and (status >= 500 or status in OUTAGE_STATUSES))


def failure_kind(error: BaseException) -> str:
    if isinstance(error, ValidationError):
        return REJECTED                         # Claude's answer didn't fit the report
    if isinstance(error, ValueError) and NO_TRANSCRIPT_TEXT in str(error).lower():
        return NO_TRANSCRIPT
    if any(_outage(cause) for cause in _causes(error)):
        return OUTAGE
    if isinstance(error, LlmError) and any(word in str(error).lower() for word in OUTAGE_WORDS):
        return OUTAGE                           # the back end said so in words (e.g. the CLI's own timeout)
    return REJECTED                             # Claude declined, the meeting is gone, or the engine refused it


def next_try(kind: str, tries: int, counted: int, now: datetime) -> datetime | None:
    """When Dialo tries again on its own after this failure (None: it doesn't)."""
    if kind != OUTAGE:
        return now + COUNTED_GAP if counted < MAX_COUNTED else None
    return now + min(MAX_GAP, FIRST_GAP * 2 ** max(0, min(tries - 1, 10)))


def _time(stamp: str | None) -> datetime | None:
    return datetime.fromisoformat(stamp) if stamp else None


def _attempt(row: tuple | None) -> Attempt | None:
    if row is None:
        return None
    meeting_id, tries, counted, kind, error, failed_at, retry_at = row
    return Attempt(int(meeting_id), int(tries), int(counted), kind, error, _time(failed_at), _time(retry_at))


class AttemptStore:
    """The analysis_attempts table in dialo.db (next to the analyses and remembered meetings it is read with)."""

    def __init__(self, path: Path | str) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = connect(path)
        with self._lock, self._db:
            self._db.executescript(SCHEMA)

    def _rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def get(self, meeting_id: int) -> Attempt | None:
        rows = self._rows("SELECT meeting_id, tries, counted, kind, error, failed_at, retry_at FROM analysis_attempts "
                          "WHERE meeting_id = ?", (int(meeting_id),))
        return _attempt(rows[0] if rows else None)

    def failed(self, meeting_id: int, error: str, kind: str, now: datetime) -> Attempt:
        """Record a failed try; returns the meeting's attempts so far, with its next automatic try."""
        with self._lock, self._db:
            row = self._db.execute("SELECT tries, counted FROM analysis_attempts WHERE meeting_id = ?",
                                   (int(meeting_id),)).fetchone()
            tries, counted = (row[0] + 1, row[1]) if row else (1, 0)
            counted += int(kind != OUTAGE)
            retry = next_try(kind, tries, counted, now)
            self._db.execute(
                "INSERT INTO analysis_attempts (meeting_id, tries, counted, kind, error, failed_at, retry_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (meeting_id) DO UPDATE SET tries = excluded.tries, "
                "counted = excluded.counted, kind = excluded.kind, error = excluded.error, "
                "failed_at = excluded.failed_at, retry_at = excluded.retry_at",
                (int(meeting_id), tries, counted, kind, (error or "")[:MAX_ERROR], now.isoformat(),
                 retry.isoformat() if retry else None))
        return Attempt(int(meeting_id), tries, counted, kind, (error or "")[:MAX_ERROR], now, retry)

    def succeeded(self, meeting_id: int) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM analysis_attempts WHERE meeting_id = ?", (int(meeting_id),))

    forget = succeeded

    def due(self, meeting_id: int, now: datetime) -> bool:
        """Whether the automatic pass may try this meeting now."""
        found = self.get(meeting_id)
        return found is None or (found.retry_at is not None and now >= found.retry_at)

    def errors(self) -> dict[int, str]:
        """Failures shown as a failed analysis, by meeting id (a missing transcript isn't one)."""
        return {int(m): e for m, e in self._rows("SELECT meeting_id, error FROM analysis_attempts WHERE kind <> ?",
                                                 (NO_TRANSCRIPT,))}

    def failed_since(self, since: datetime) -> int:
        """How many meetings' last try failed at or after `since`."""
        stamps = (_time(at) for (at,) in self._rows("SELECT failed_at FROM analysis_attempts"))
        return sum(1 for at in stamps if at is not None and at >= since)

    def ended_since(self, since: datetime) -> list[tuple]:
        """(meeting id, owner, remembered row JSON, analysed at, attempt kind, error, tries, retry at) for every
        remembered meeting whose end time is at or after `since` (to the second; callers check exactly)."""
        with self._lock:
            ready = table_exists(self._db, "meetings") and table_exists(self._db, "analyses")
        if not ready:
            return []
        return self._rows(
            "SELECT m.meeting_id, m.owner_id, m.payload, a.analyzed_at, t.kind, t.error, t.tries, t.retry_at "
            "FROM meetings m LEFT JOIN analyses a ON a.meeting_key = CAST(m.meeting_id AS TEXT) "
            "LEFT JOIN analysis_attempts t ON t.meeting_id = m.meeting_id "
            "WHERE json_extract(m.payload, '$.end_time') >= ?",
            (since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),))


class FailureMap(MutableMapping):
    """The last failure message per meeting id, for the meeting page's and Home's "analysis failed", kept in the
    AttemptStore so it survives a restart. A missing transcript isn't listed: those pages say "no recording" or "no
    transcript yet" themselves, and System health reads every try from the AttemptStore."""

    def __init__(self, attempts: AttemptStore) -> None:
        self._attempts = attempts

    def __getitem__(self, meeting_id) -> str:
        try:
            found = self._attempts.get(int(meeting_id))
        except (TypeError, ValueError):
            found = None
        if found is None or found.kind == NO_TRANSCRIPT:
            raise KeyError(meeting_id)
        return found.error

    def __setitem__(self, meeting_id, error: str) -> None:
        self._attempts.failed(int(meeting_id), str(error), REJECTED, datetime.now(timezone.utc))

    def __delitem__(self, meeting_id) -> None:
        if meeting_id not in self:
            raise KeyError(meeting_id)
        self._attempts.succeeded(int(meeting_id))

    def __iter__(self) -> Iterator[int]:
        return iter(self._attempts.errors())

    def __len__(self) -> int:
        return len(self._attempts.errors())
