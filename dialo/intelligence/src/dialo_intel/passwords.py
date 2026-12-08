"""Passwords: the policy, argon2id hashing, one-time set-password links and the sign-in lockout.

Only argon2id hashes are stored. Checking a password always costs one argon2 verification, also for
an unknown email (against a dummy hash), so response time doesn't tell whether an account exists.
Set-password links are random tokens stored as SHA-256 hashes, valid for 24 hours and usable once.
"""
from __future__ import annotations

import hashlib
import secrets
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

MIN_LENGTH = 12
MAX_LENGTH = 256
LINK_TTL = timedelta(hours=24)
LOCK_AFTER = 10                      # failures ...
LOCK_WINDOW = timedelta(minutes=15)  # ... within this window lock the email for the same time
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
"""


class PasswordStore:
    """One-time set-password links and recent sign-in failures (SQLite)."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=10)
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

    # ---- lockout -----------------------------------------------------------------------------
    def failed(self, email: str) -> None:
        now = _now()
        with self._lock, self._db:
            self._db.execute("DELETE FROM sign_in_failures WHERE at < ?", ((now - LOCK_WINDOW).isoformat(),))
            self._db.execute("INSERT INTO sign_in_failures VALUES (?, ?)", (email[:254], now.isoformat()))

    def locked(self, email: str) -> bool:
        since = (_now() - LOCK_WINDOW).isoformat()
        with self._lock:
            count = self._db.execute("SELECT COUNT(*) FROM sign_in_failures WHERE email = ? AND at >= ?",
                                     (email[:254], since)).fetchone()[0]
        return int(count) >= LOCK_AFTER

    def cleared(self, email: str) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM sign_in_failures WHERE email = ?", (email[:254],))
