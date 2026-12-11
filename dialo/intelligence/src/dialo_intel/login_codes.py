"""One-time sign-in codes: a 6-digit code emailed to a person, used once to sign in.

Only a salted argon2id hash of the code is stored (never the code). A person has one active code: asking for
another replaces it. A code lasts 10 minutes, allows 5 wrong tries (every try is counted before it is checked,
so parallel guesses can't beat the limit) and is deleted the moment it is used, expires or runs out of tries.
Checking a code costs one argon2 verification whether or not a code exists, so timing says nothing.

A code works only in the browser that asked for it: it is bound to a random value kept in that browser's cookie
(stored here as a SHA-256), and a try from any other browser never reaches the code. Wrong guesses at a live code
also count against the person for a whole day, across codes: asking for a new code never resets that count, and
after DAILY_FAILURES of them no code works until the day has passed or an admin's set-password link is used.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dialo_intel import passwords as pw
from dialo_intel.db import connect

CODE_DIGITS = 6
CODE_TTL = timedelta(minutes=10)
MAX_TRIES = 5
DAILY_FAILURES = 10                      # wrong guesses per person, across all their codes ...
FAILURE_WINDOW = timedelta(hours=24)     # ... within this window

SCHEMA = """
CREATE TABLE IF NOT EXISTS sign_in_codes (
    user_id INTEGER PRIMARY KEY,
    code_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    tries INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sign_in_code_failures (
    user_id INTEGER NOT NULL,
    at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS sign_in_code_failures_by_user ON sign_in_code_failures (user_id, at);
"""
MIGRATIONS = (("browser", "ALTER TABLE sign_in_codes ADD COLUMN browser TEXT NOT NULL DEFAULT ''"),)


def _bound(browser: str) -> str:
    """What is kept for the asking browser's cookie value: its SHA-256 ("" for a code bound to no browser)."""
    return hashlib.sha256(browser.encode("utf-8")).hexdigest() if browser else ""


def new_code() -> str:
    """A uniformly random code, zero-padded ("004211")."""
    return f"{secrets.randbelow(10 ** CODE_DIGITS):0{CODE_DIGITS}d}"


def clean_code(raw: str) -> str | None:
    """What was typed, without spaces, line breaks or hyphens ("123 456"); None unless it is exactly six ASCII digits."""
    value = "".join(ch for ch in str(raw or "")[:32] if ch != "-" and not ch.isspace())
    return value if len(value) == CODE_DIGITS and value.isascii() and value.isdigit() else None


class CodeStore:
    """Hashed sign-in codes (SQLite)."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = connect(path)
        with self._db:
            self._db.executescript(SCHEMA)
            columns = {row[1] for row in self._db.execute("PRAGMA table_info(sign_in_codes)")}
            for column, statement in MIGRATIONS:
                if column not in columns:
                    self._db.execute(statement)

    def issue(self, user_id: int, now: datetime | None = None, browser: str = "") -> str:
        """A new code for this person, usable only from `browser` (the asking browser's cookie value); any earlier
        code stops working."""
        code, now = new_code(), now or datetime.now(timezone.utc)
        stored = pw.hash_password(code)
        with self._lock, self._db:
            self._db.execute("DELETE FROM sign_in_codes WHERE expires_at < ?", (now.isoformat(),))
            self._db.execute("INSERT OR REPLACE INTO sign_in_codes (user_id, code_hash, created_at, expires_at, tries, "
                             "browser) VALUES (?, ?, ?, ?, 0, ?)",
                             (int(user_id), stored, now.isoformat(), (now + CODE_TTL).isoformat(), _bound(browser)))
        return code

    def redeem(self, user_id: int, code: str, now: datetime | None = None, browser: str = "") -> bool:
        """True once, when `code` is this person's live code and `browser` asked for it; any other outcome is
        False. A wrong guess at a live code counts toward the day's DAILY_FAILURES."""
        now = now or datetime.now(timezone.utc)
        stored = self._take_try(int(user_id), now, browser)
        right = pw.verify(stored, code)                    # the same cost with or without a live code
        if not right:
            if stored is not None:
                self._failed(int(user_id), now)
            return False
        with self._lock, self._db:                         # single use, even for two requests at once
            used = self._db.execute("DELETE FROM sign_in_codes WHERE user_id = ? AND code_hash = ?",
                                    (int(user_id), stored)).rowcount
        return used == 1

    def _take_try(self, user_id: int, now: datetime, browser: str) -> str | None:
        """Count a try against this person's live code and return its hash; None when there is none to try (no
        code, expired, tries spent, the day's guesses spent, or another browser asked for it). A spent code is
        deleted, so the sixth try never counts; a try from another browser leaves the code untouched."""
        with self._lock, self._db:
            row = self._db.execute("SELECT code_hash, expires_at, tries, browser FROM sign_in_codes "
                                   "WHERE user_id = ?", (user_id,)).fetchone()
            if row is None or not hmac.compare_digest(str(row[3]), _bound(browser)):
                return None
            spent = self._failures(user_id, now) >= DAILY_FAILURES
            if datetime.fromisoformat(row[1]) <= now or int(row[2]) >= MAX_TRIES or spent:
                self._db.execute("DELETE FROM sign_in_codes WHERE user_id = ?", (user_id,))
                return None
            self._db.execute("UPDATE sign_in_codes SET tries = tries + 1 WHERE user_id = ?", (user_id,))
        return str(row[0])

    # ---- the day's wrong guesses, across codes --------------------------------------------------------------
    def _failures(self, user_id: int, now: datetime) -> int:
        """Wrong guesses in the last FAILURE_WINDOW (the caller holds the lock)."""
        since = (now - FAILURE_WINDOW).isoformat()
        return int(self._db.execute("SELECT COUNT(*) FROM sign_in_code_failures WHERE user_id = ? AND at >= ?",
                                    (user_id, since)).fetchone()[0])

    def _failed(self, user_id: int, now: datetime) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM sign_in_code_failures WHERE at < ?", ((now - FAILURE_WINDOW).isoformat(),))
            self._db.execute("INSERT INTO sign_in_code_failures VALUES (?, ?)", (user_id, now.isoformat()))

    def capped(self, user_id: int, now: datetime | None = None) -> bool:
        """Whether this person has used up the day's wrong guesses: no code works for them until it passes."""
        with self._lock:
            return self._failures(int(user_id), now or datetime.now(timezone.utc)) >= DAILY_FAILURES

    def clear_failures(self, user_id: int) -> None:
        """Forget the person's wrong guesses (they just proved their mailbox with an admin's link)."""
        with self._lock, self._db:
            self._db.execute("DELETE FROM sign_in_code_failures WHERE user_id = ?", (int(user_id),))

    def discard(self, user_id: int) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM sign_in_codes WHERE user_id = ?", (int(user_id),))

    def active(self, user_id: int, now: datetime | None = None) -> bool:
        now = now or datetime.now(timezone.utc)
        with self._lock:
            row = self._db.execute("SELECT expires_at, tries FROM sign_in_codes WHERE user_id = ?",
                                   (int(user_id),)).fetchone()
        return bool(row) and datetime.fromisoformat(row[0]) > now and int(row[1]) < MAX_TRIES
