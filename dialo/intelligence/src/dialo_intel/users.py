"""Dialo's people: accounts, roles, sign-in sessions and the admin audit log (SQLite).

Each Dialo user is linked to one engine account and holds a personal engine key, so the engine
keeps everyone's meetings apart. Session cookies are random; only their SHA-256 is stored.
"""
from __future__ import annotations

import hashlib
import secrets
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dialo_intel import audit_log
from dialo_intel.db import connect

ROLES = ("admin", "manager", "member")
ROLE_LABELS = {"admin": "Admin", "manager": "Manager", "member": "Member"}
PERMISSIONS = {
    "member": frozenset({"meetings.own", "calendar.own"}),
    "manager": frozenset({"meetings.own", "calendar.own", "team.read"}),
    "admin": frozenset({"meetings.own", "calendar.own", "team.read", "users.manage", "hubspot.setup"}),
}
USER_FIELDS = ("id", "email", "name", "role", "active", "engine_user_id", "engine_key", "engine_key_id",
               "created_at", "last_login_at", "vouched", "entra_oid", "must_change_password", "time_zone",
               "time_zone_chosen")
UPDATABLE = frozenset({"name", "role", "active", "engine_key", "engine_key_id", "last_login_at", "vouched"})
MIGRATIONS = (("vouched", "ALTER TABLE users ADD COLUMN vouched INTEGER NOT NULL DEFAULT 0"),
              ("entra_oid", "ALTER TABLE users ADD COLUMN entra_oid TEXT"),
              ("password_hash", "ALTER TABLE users ADD COLUMN password_hash TEXT"),
              ("password_verified", "ALTER TABLE users ADD COLUMN password_verified INTEGER NOT NULL DEFAULT 0"),
              # passwords already there: admin-added people set theirs with an admin's link (the first admin with
              # the setup code); everyone else typed theirs at an open sign-up that never reached their mailbox
              ("password_verified", "UPDATE users SET password_verified = 1 WHERE vouched = 1"),
              # set for a password somebody else knows (a temporary one): the person must choose their own first
              ("must_change_password", "ALTER TABLE users ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0"),
              # the person's IANA zone, from their browser, or chosen on Profile (then the browser no longer changes it)
              ("time_zone", "ALTER TABLE users ADD COLUMN time_zone TEXT NOT NULL DEFAULT ''"),
              ("time_zone_chosen", "ALTER TABLE users ADD COLUMN time_zone_chosen INTEGER NOT NULL DEFAULT 0"))
# how a session was started: "password", "code", "microsoft" or "link" (the last three just proved the mailbox)
SESSION_MIGRATIONS = (("method", "ALTER TABLE sessions ADD COLUMN method TEXT NOT NULL DEFAULT 'password'"),
                      # when the session was last used: an idle session ends (NULL: not seen since this existed)
                      ("last_seen", "ALTER TABLE sessions ADD COLUMN last_seen TEXT"))
SEEN_EVERY = timedelta(minutes=5)      # last_seen is written at most this often per session
PROVEN_METHODS = frozenset({"code", "microsoft", "link"})

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    name TEXT,
    role TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    engine_user_id INTEGER NOT NULL,
    engine_key TEXT NOT NULL DEFAULT '',
    engine_key_id INTEGER,
    created_at TEXT NOT NULL,
    last_login_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS users_engine_account ON users (engine_user_id);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);
"""


def can(role: str, permission: str) -> bool:
    return permission in PERMISSIONS.get(role, frozenset())


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class User:
    id: int
    email: str
    name: str | None
    role: str
    active: bool
    engine_user_id: int
    engine_key: str = field(repr=False)
    engine_key_id: int | None
    created_at: str
    last_login_at: str | None
    vouched: bool = False         # an admin added this address (or it's the first admin): its invites count
    entra_oid: str | None = None  # the Microsoft account this person signs in with, once they have
    must_change_password: bool = False   # their password is a temporary one: they choose their own before anything else
    time_zone: str = ""           # IANA name ("Asia/Kolkata"); "" until their browser reports one
    time_zone_chosen: bool = False   # set on Profile: their browser's zone no longer replaces it

    @property
    def display_name(self) -> str:
        return self.name or self.email.split("@")[0]

    @property
    def role_label(self) -> str:
        return ROLE_LABELS.get(self.role, self.role)

    def can(self, permission: str) -> bool:
        return self.active and can(self.role, permission)


def _user(row: tuple | None) -> User | None:
    if row is None:
        return None
    values = dict(zip(USER_FIELDS, row))
    return User(**{**values, "active": bool(values["active"]), "vouched": bool(values["vouched"]),
                      "must_change_password": bool(values["must_change_password"]),
                      "time_zone": values["time_zone"] or "", "time_zone_chosen": bool(values["time_zone_chosen"])})


class UserStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = connect(path)
        self._db.executescript(SCHEMA)
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(users)")}
        with self._db:
            for column, statement in MIGRATIONS:
                if column not in columns:
                    self._db.execute(statement)
            session_columns = {row[1] for row in self._db.execute("PRAGMA table_info(sessions)")}
            for column, statement in SESSION_MIGRATIONS:
                if column not in session_columns:
                    self._db.execute(statement)
            self._db.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_entra_oid ON users (entra_oid) "
                             "WHERE entra_oid IS NOT NULL")
        audit_log.migrate(self._db)          # the audit log's account and meeting ids, indexes and append-only triggers

    def _one(self, sql: str, params: tuple = ()) -> tuple | None:
        with self._lock:
            return self._db.execute(sql, params).fetchone()

    def _all(self, sql: str, params: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    # ---- users -------------------------------------------------------------------------------
    def count(self) -> int:
        return int(self._one("SELECT COUNT(*) FROM users")[0])

    def count_admins(self) -> int:
        return int(self._one("SELECT COUNT(*) FROM users WHERE role = 'admin' AND active = 1")[0])

    def by_id(self, user_id: int) -> User | None:
        return _user(self._one(f"SELECT {', '.join(USER_FIELDS)} FROM users WHERE id = ?", (int(user_id),)))

    def by_email(self, email: str) -> User | None:
        return _user(self._one(f"SELECT {', '.join(USER_FIELDS)} FROM users WHERE email = ?", (email,)))

    def by_engine_account(self, engine_user_id: int) -> User | None:
        return _user(self._one(f"SELECT {', '.join(USER_FIELDS)} FROM users WHERE engine_user_id = ? "
                               "ORDER BY id LIMIT 1", (int(engine_user_id),)))

    def by_entra_oid(self, oid: str) -> User | None:
        return _user(self._one(f"SELECT {', '.join(USER_FIELDS)} FROM users WHERE entra_oid = ?", (oid,)))

    def bind_entra_oid(self, user_id: int, oid: str) -> bool:
        """Link a Microsoft account, once: refused if this person already has one or another person has it."""
        try:
            return self._update_where("UPDATE users SET entra_oid = ? WHERE id = ? AND entra_oid IS NULL",
                                      (oid, int(user_id)))
        except sqlite3.IntegrityError:          # that Microsoft account already belongs to someone else
            return False

    # ---- passwords (only the argon2 hash is stored; it never leaves this class except to verify) ----
    def password_hash(self, user_id: int) -> str | None:
        row = self._one("SELECT password_hash FROM users WHERE id = ?", (int(user_id),))
        return row[0] if row and row[0] else None

    def set_password_hash(self, user_id: int, password_hash: str, verified: bool | None = None) -> None:
        """`verified`: the password came through a set-password link (which proves the mailbox) or the setup code;
        None keeps the current mark (a changed password is as proven as the one it replaces)."""
        with self._lock, self._db:
            if verified is None:
                self._db.execute("UPDATE users SET password_hash = ? WHERE id = ?", (password_hash, int(user_id)))
            else:
                self._db.execute("UPDATE users SET password_hash = ?, password_verified = ? WHERE id = ?",
                                 (password_hash, int(verified), int(user_id)))

    def password_verified(self, user_id: int) -> bool:
        row = self._one("SELECT password_verified FROM users WHERE id = ?", (int(user_id),))
        return bool(row and row[0])

    def clear_password(self, user_id: int) -> None:
        with self._lock, self._db:
            self._db.execute("UPDATE users SET password_hash = NULL, password_verified = 0 WHERE id = ?",
                             (int(user_id),))

    def set_must_change_password(self, user_id: int, required: bool) -> None:
        with self._lock, self._db:
            self._db.execute("UPDATE users SET must_change_password = ? WHERE id = ?", (int(required), int(user_id)))

    def set_time_zone(self, user_id: int, zone: str, chosen: bool) -> None:
        """Save the person's zone (an IANA name the caller has checked); `chosen` when they picked it on Profile."""
        with self._lock, self._db:
            self._db.execute("UPDATE users SET time_zone = ?, time_zone_chosen = ? WHERE id = ?",
                             (zone, int(chosen), int(user_id)))

    def remember_browser_zone(self, user_id: int, zone: str) -> None:
        """Save the zone the person's browser reported (a checked IANA name), unless they chose one on Profile: the
        check is part of the update, so a request that loaded them before they chose never undoes the choice."""
        with self._lock, self._db:
            self._db.execute("UPDATE users SET time_zone = ? WHERE id = ? AND time_zone_chosen = 0",
                             (zone, int(user_id)))

    def has_password(self, user_id: int) -> bool:
        return self.password_hash(user_id) is not None

    def all(self) -> list[User]:
        return [_user(r) for r in self._all(f"SELECT {', '.join(USER_FIELDS)} FROM users ORDER BY email")]

    def add(self, email: str, name: str | None, role: str, engine_user_id: int,
            only_if_first: bool = False) -> User | None:
        """Insert a user. With only_if_first, insert only into an empty table (the first-admin claim
        is one statement, so two people signing in at once can't both become the first admin)."""
        guard = " WHERE NOT EXISTS (SELECT 1 FROM users)" if only_if_first else ""
        with self._lock, self._db:
            cursor = self._db.execute(
                "INSERT INTO users (email, name, role, active, engine_user_id, created_at) "
                f"SELECT ?, ?, ?, 1, ?, ?{guard}", (email, name, role, int(engine_user_id), _now().isoformat()))
            inserted = cursor.rowcount == 1
        return self.by_email(email) if inserted else None

    def update(self, user_id: int, **changes) -> User:
        unknown = set(changes) - UPDATABLE
        if unknown:
            raise ValueError(f"cannot update {sorted(unknown)}")
        if changes:
            columns = ", ".join(f"{name} = ?" for name in changes)
            with self._lock, self._db:
                self._db.execute(f"UPDATE users SET {columns} WHERE id = ?", (*changes.values(), int(user_id)))
        updated = self.by_id(user_id)
        if updated is None:
            raise KeyError(user_id)
        return updated

    def _update_where(self, sql: str, params: tuple) -> bool:
        with self._lock, self._db:
            return self._db.execute(sql, params).rowcount == 1

    def set_key_if_missing(self, user_id: int, key: str, key_id: int) -> bool:
        """Store a new engine key unless another sign-in stored one first."""
        return self._update_where("UPDATE users SET engine_key = ?, engine_key_id = ? WHERE id = ? AND engine_key = ''",
                                  (key, int(key_id), int(user_id)))

    def set_role_keeping_an_admin(self, user_id: int, role: str) -> bool:
        """Change a role in one statement that refuses to remove the last active admin."""
        return self._update_where(
            "UPDATE users SET role = ? WHERE id = ? AND (? = 'admin' OR role <> 'admin' OR active = 0 OR "
            "(SELECT COUNT(*) FROM users WHERE role = 'admin' AND active = 1) > 1)", (role, int(user_id), role))

    def deactivate_keeping_an_admin(self, user_id: int) -> bool:
        """Turn an account off in one statement that refuses to turn off the last active admin."""
        return self._update_where(
            "UPDATE users SET active = 0 WHERE id = ? AND active = 1 AND (role <> 'admin' OR "
            "(SELECT COUNT(*) FROM users WHERE role = 'admin' AND active = 1) > 1)", (int(user_id),))

    # ---- sessions ----------------------------------------------------------------------------
    def create_session(self, user_id: int, ttl: timedelta, method: str = "password") -> str:
        token, now = secrets.token_urlsafe(32), _now()
        with self._lock, self._db:
            self._db.execute("DELETE FROM sessions WHERE expires_at < ?", (now.isoformat(),))
            self._db.execute("INSERT INTO sessions (token_hash, user_id, created_at, expires_at, method, last_seen) "
                             "VALUES (?, ?, ?, ?, ?, ?)",
                             (_hash(token), int(user_id), now.isoformat(), (now + ttl).isoformat(), method,
                              now.isoformat()))
        return token

    def session_method(self, token: str) -> str | None:
        """How this session was started (see PROVEN_METHODS); None when there is no such session."""
        row = self._one("SELECT method FROM sessions WHERE token_hash = ?", (_hash(token),)) if token else None
        return row[0] if row else None

    def session_user(self, token: str, idle: timedelta | None = None, now: datetime | None = None) -> User | None:
        """The active person signed in with this session. With `idle`, a session unused for longer ends (and is
        deleted); using it keeps it alive (last_seen is refreshed, at most every SEEN_EVERY)."""
        if not token or len(token) > 200:
            return None
        now = now or _now()
        row = self._one("SELECT user_id, expires_at, last_seen FROM sessions WHERE token_hash = ?", (_hash(token),))
        if row is None or datetime.fromisoformat(row[1]) <= now:
            return None
        seen = datetime.fromisoformat(row[2]) if row[2] else None
        if idle is not None and seen is not None and now - seen > idle:
            self.delete_session(token)
            return None
        if seen is None or now - seen >= SEEN_EVERY:
            with self._lock, self._db:
                self._db.execute("UPDATE sessions SET last_seen = ? WHERE token_hash = ?", (now.isoformat(), _hash(token)))
        user = self.by_id(row[0])
        return user if user is not None and user.active else None

    def sessions_of(self, user_id: int) -> list[dict]:
        """This person's unexpired sessions, newest first: {key, method, created_at, last_seen} (key: the stored
        hash, so a caller can tell which one is the browser asking)."""
        rows = self._all("SELECT token_hash, method, created_at, last_seen FROM sessions WHERE user_id = ? "
                         "AND expires_at > ? ORDER BY created_at DESC", (int(user_id), _now().isoformat()))
        return [dict(zip(("key", "method", "created_at", "last_seen"), r)) for r in rows]

    @staticmethod
    def session_key(token: str) -> str:
        return _hash(token) if token else ""

    def delete_session(self, token: str) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM sessions WHERE token_hash = ?", (_hash(token),))

    def delete_sessions_for(self, user_id: int, keep: str = "") -> None:
        """Sign a person out everywhere, except the session `keep` (the browser making the change)."""
        with self._lock, self._db:
            self._db.execute("DELETE FROM sessions WHERE user_id = ? AND token_hash <> ?",
                             (int(user_id), _hash(keep) if keep else ""))

    # ---- audit (audit_log.py: ids and action names only, append-only, kept over a year) -------
    _audit_pruned_on: str = ""        # the day this process last pruned the audit log

    def log(self, actor: str, action: str, target: str, detail: str = "", *, meeting_id: int | None = None,
            actor_id: int | None = None) -> None:
        """One audit row. The meeting id is read from a target or detail like 'meeting 6' when not given, and the
        actor's account id from their address."""
        with self._lock, self._db:
            audit_log.insert(self._db, actor, action, target, detail, at=_now(), meeting_id=meeting_id,
                             actor_id=actor_id)
        if self._audit_pruned_on != _now().date().isoformat():
            try:                              # the row is written: a prune that fails waits for tomorrow's first row
                self.prune_audit()
            except sqlite3.Error as error:
                audit_log.log.warning("couldn't prune the audit log: %s", error.__class__.__name__)

    def audit(self, limit: int = 50) -> list[dict]:
        return self.search_audit(limit=limit)

    def search_audit(self, where: audit_log.AuditFilter | None = None, *, zone=timezone.utc,
                     before_id: int | None = None, limit: int = 200, **fields) -> list[dict]:
        """Rows newest first, filtered by `where` (or by AuditFilter fields given by name)."""
        with self._lock:
            return audit_log.search(self._db, where or audit_log.AuditFilter(**fields), zone, before_id, limit)

    def audit_actions(self) -> list[str]:
        with self._lock:
            return audit_log.actions(self._db)

    def prune_audit(self, now: datetime | None = None, keep_days: int = audit_log.KEEP_DAYS) -> int:
        at = now or _now()
        self._audit_pruned_on = at.date().isoformat()
        with self._lock:
            return audit_log.prune(self._db, at, keep_days)
