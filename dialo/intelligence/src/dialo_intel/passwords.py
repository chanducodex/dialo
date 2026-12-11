"""Passwords: the policy, argon2id hashing, one-time set-password links and the sign-in failure counts.

Only argon2id hashes are stored. Checking a password always costs one argon2 verification, also for
an unknown email (against a dummy hash), so response time doesn't tell whether an account exists.
Set-password links are random tokens stored as SHA-256 hashes, valid for 24 hours and usable once.

Failed sign-ins (passwords and emailed codes) are counted per email. Anyone can send them, so they never refuse
the right password: from LOCK_AFTER failures within LOCK_WINDOW each try waits longer (`delay_s`, up to
MAX_DELAY_S) and the email counts as locked. An email locked again within LOCK_MEMORY (also by guessing that never
lets up) is worth telling the admins about, once a day (`note_lock`). Tries at the current password on Change
password are counted per person, each before it is checked.
"""
from __future__ import annotations

import hashlib
import secrets
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from dialo_intel.db import connect

MIN_LENGTH = 12
MAX_LENGTH = 256
LINK_TTL = timedelta(hours=24)
LOCK_AFTER = 10                      # failures ...
LOCK_WINDOW = timedelta(minutes=15)  # ... within this window lock (slow down) the email for the same time
FIRST_DELAY_S = 1.0                  # the wait at LOCK_AFTER failures, doubling with each one after ...
MAX_DELAY_S = 8.0                    # ... up to this
LOCK_MEMORY = timedelta(hours=24)    # a second lock within this tells the admins (at most once in it)
CHANGE_WINDOW = timedelta(minutes=15)    # wrong current passwords on Change password are counted over this
GENERIC_FAILURE = "Email or password is incorrect."
# Passwords people pick when told "at least 12 characters". Compared case-insensitively.
COMMON = frozenset("""
password1234 password12345 password123456 passwordpassword password1234! 123456789012 1234567890123
12345678901234 qwertyuiop12 qwertyuiop123 qwertyuiopasdf 1qaz2wsx3edc qazwsxedcrfv iloveyou1234
welcome12345 welcome123456 letmein12345 changeme1234 changeme12345 adminadmin12 administrator
administrator1 trustno1trustno1 sunshine1234 football1234 baseball1234 superman1234 princess1234
monkey123456 dragon123456 abcdefghijkl abc123abc123 aaaaaaaaaaaa 111111111111 000000000000
atlassystems atlassystems1 atlassystems123 atlas1234567 dialodialo12 dialo1234567 dialopassword
companyname1 p@ssw0rd1234 passw0rd1234 summer202612 winter202612 spring202612 autumn202612
""".split())

_hasher = PasswordHasher()                           # argon2id, RFC 9106 low-memory parameters
_DUMMY = _hasher.hash(secrets.token_urlsafe(24))     # verified against when there is no real hash


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def problem(password: str, email: str) -> str | None:
    """Why this password can't be used, in the person's words; None when it's fine."""
    value = password or ""
    if len(value) < MIN_LENGTH:
        return f"Use at least {MIN_LENGTH} characters."
    if len(value) > MAX_LENGTH:
        return f"Use at most {MAX_LENGTH} characters."
    lowered, address = value.lower(), (email or "").strip().lower()
    if lowered in {address, address.split("@")[0]}:
        return "Don't use your email address as your password."
    if lowered in COMMON or len(set(lowered)) <= 2:
        return "That password is too common. Pick something only you would think of."
    return None


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify(stored_hash: str | None, password: str) -> bool:
    """Constant-cost check: a missing hash is verified against a dummy so timing reveals nothing."""
    try:
        return _hasher.verify(stored_hash or _DUMMY, password or "") and stored_hash is not None
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def needs_rehash(stored_hash: str) -> bool:
    try:
        return _hasher.check_needs_rehash(stored_hash)
    except InvalidHashError:
        return True


SCHEMA = """
CREATE TABLE IF NOT EXISTS password_links (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sign_in_failures (
    email TEXT NOT NULL,
    at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS sign_in_failures_by_email ON sign_in_failures (email, at);
CREATE TABLE IF NOT EXISTS sign_in_locks (
    email TEXT NOT NULL,
    at TEXT NOT NULL,
    told INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS password_change_failures (
    user_id INTEGER NOT NULL,
    at TEXT NOT NULL
);
"""


class PasswordStore:
    """One-time set-password links and recent sign-in failures (SQLite)."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = connect(path)
        with self._db:
            self._db.executescript(SCHEMA)

    # ---- set-password links ----------------------------------------------------------------
    def create_link(self, user_id: int, ttl: timedelta = LINK_TTL) -> str:
        """A new link token for this person; their earlier unused links stop working."""
        token, now = secrets.token_urlsafe(32), _now()
        with self._lock, self._db:
            self._db.execute("DELETE FROM password_links WHERE user_id = ? OR expires_at < ?",
                             (int(user_id), now.isoformat()))
            self._db.execute("INSERT INTO password_links VALUES (?, ?, ?, ?)",
                             (_sha(token), int(user_id), now.isoformat(), (now + ttl).isoformat()))
        return token

    def link_user(self, token: str) -> int | None:
        """Whose unexpired link this is, without using it up."""
        if not token or len(token) > 200:
            return None
        with self._lock:
            row = self._db.execute("SELECT user_id, expires_at FROM password_links WHERE token_hash = ?",
                                   (_sha(token),)).fetchone()
        return int(row[0]) if row and datetime.fromisoformat(row[1]) > _now() else None

    def use_link(self, token: str) -> int | None:
        """Use the link up (once): the person's id, or None when it's unknown, used or expired."""
        if not token or len(token) > 200:
            return None
        with self._lock, self._db:
            row = self._db.execute("SELECT user_id, expires_at FROM password_links WHERE token_hash = ?",
                                   (_sha(token),)).fetchone()
            if row is None:
                return None
            self._db.execute("DELETE FROM password_links WHERE token_hash = ?", (_sha(token),))
        return int(row[0]) if datetime.fromisoformat(row[1]) > _now() else None

    # ---- failed sign-ins per email ----------------------------------------------------------------
    def _count(self, email: str, now: datetime) -> int:
        return int(self._db.execute("SELECT COUNT(*) FROM sign_in_failures WHERE email = ? AND at >= ?",
                                    (email[:254], (now - LOCK_WINDOW).isoformat())).fetchone()[0])

    def failed(self, email: str) -> bool:
        """Count a failure; True when this one locked the email: it reached LOCK_AFTER, or another LOCK_AFTER on top
        while still locked (guessing that never stops is a lock again and again)."""
        now = _now()
        with self._lock, self._db:
            self._db.execute("DELETE FROM sign_in_failures WHERE at < ?", ((now - LOCK_WINDOW).isoformat(),))
            self._db.execute("INSERT INTO sign_in_failures VALUES (?, ?)", (email[:254], now.isoformat()))
            count = self._count(email, now)
        return count >= LOCK_AFTER and count % LOCK_AFTER == 0

    def recent_failures(self, email: str) -> int:
        with self._lock:
            return self._count(email, _now())

    def locked(self, email: str) -> bool:
        return self.recent_failures(email) >= LOCK_AFTER

    def delay_s(self, email: str) -> float:
        """How long a sign-in for this email waits first: nothing below LOCK_AFTER recent failures, then
        FIRST_DELAY_S doubling with each further failure, up to MAX_DELAY_S."""
        extra = self.recent_failures(email) - LOCK_AFTER
        return 0.0 if extra < 0 else min(MAX_DELAY_S, FIRST_DELAY_S * 2 ** min(extra, 16))

    def note_lock(self, email: str) -> bool:
        """Record that the email just got locked; True when admins should hear of it now: it was locked before
        within LOCK_MEMORY and they haven't been told about it within LOCK_MEMORY."""
        now = _now()
        since = (now - LOCK_MEMORY).isoformat()
        with self._lock, self._db:
            self._db.execute("DELETE FROM sign_in_locks WHERE at < ?", (since,))
            earlier, told = self._db.execute("SELECT COUNT(*), COALESCE(MAX(told), 0) FROM sign_in_locks "
                                             "WHERE email = ? AND at >= ?", (email[:254], since)).fetchone()
            tell = int(earlier) >= 1 and not told
            self._db.execute("INSERT INTO sign_in_locks VALUES (?, ?, ?)", (email[:254], now.isoformat(), int(tell)))
        return tell

    # ---- wrong current passwords on Change password, per person ------------------------------------
    def change_try(self, user_id: int, limit: int) -> int | None:
        """Count a current-password try before it is checked, so tries sent side by side can't get past `limit`:
        which try this is within CHANGE_WINDOW, or None (nothing counted) when `limit` tries were made already."""
        now = _now()
        with self._lock, self._db:
            self._db.execute("DELETE FROM password_change_failures WHERE at < ?", ((now - CHANGE_WINDOW).isoformat(),))
            made = int(self._db.execute("SELECT COUNT(*) FROM password_change_failures WHERE user_id = ?",
                                        (int(user_id),)).fetchone()[0])
            if made >= limit:
                return None
            self._db.execute("INSERT INTO password_change_failures VALUES (?, ?)", (int(user_id), now.isoformat()))
        return made + 1

    def change_cleared(self, user_id: int) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM password_change_failures WHERE user_id = ?", (int(user_id),))

    def cleared(self, email: str) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM sign_in_failures WHERE email = ?", (email[:254],))
