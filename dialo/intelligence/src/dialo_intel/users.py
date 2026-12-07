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

ROLES = ("admin", "manager", "member")
ROLE_LABELS = {"admin": "Admin", "manager": "Manager", "member": "Member"}
PERMISSIONS = {
    "member": frozenset({"meetings.own", "calendar.own"}),
    "manager": frozenset({"meetings.own", "calendar.own", "team.read"}),
    "admin": frozenset({"meetings.own", "calendar.own", "team.read", "users.manage", "hubspot.setup"}),
}
USER_FIELDS = ("id", "email", "name", "role", "active", "engine_user_id", "engine_key", "engine_key_id",
               "created_at", "last_login_at", "vouched")
UPDATABLE = frozenset({"name", "role", "active", "engine_key", "engine_key_id", "last_login_at", "vouched"})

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
    return User(**{**values, "active": bool(values["active"]), "vouched": bool(values["vouched"])})


class UserStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=10)
        self._db.executescript(SCHEMA)
        if "vouched" not in {row[1] for row in self._db.execute("PRAGMA table_info(users)")}:
            with self._db:
                self._db.execute("ALTER TABLE users ADD COLUMN vouched INTEGER NOT NULL DEFAULT 0")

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
    def create_session(self, user_id: int, ttl: timedelta) -> str:
        token, now = secrets.token_urlsafe(32), _now()
        with self._lock, self._db:
            self._db.execute("DELETE FROM sessions WHERE expires_at < ?", (now.isoformat(),))
            self._db.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)",
                             (_hash(token), int(user_id), now.isoformat(), (now + ttl).isoformat()))
        return token

    def session_user(self, token: str) -> User | None:
        if not token or len(token) > 200:
            return None
        row = self._one("SELECT user_id, expires_at FROM sessions WHERE token_hash = ?", (_hash(token),))
        if row is None or datetime.fromisoformat(row[1]) <= _now():
            return None
        user = self.by_id(row[0])
        return user if user is not None and user.active else None

    def delete_session(self, token: str) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM sessions WHERE token_hash = ?", (_hash(token),))

    def delete_sessions_for(self, user_id: int) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM sessions WHERE user_id = ?", (int(user_id),))

    # ---- audit -------------------------------------------------------------------------------
    def log(self, actor: str, action: str, target: str, detail: str = "") -> None:
        with self._lock, self._db:
            self._db.execute("INSERT INTO audit (at, actor, action, target, detail) VALUES (?, ?, ?, ?, ?)",
                             (_now().isoformat(), actor, action, target, detail[:300]))

    def audit(self, limit: int = 50) -> list[dict]:
        rows = self._all("SELECT at, actor, action, target, detail FROM audit ORDER BY id DESC LIMIT ?", (int(limit),))
        return [dict(zip(("at", "actor", "action", "target", "detail"), r)) for r in rows]
