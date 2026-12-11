"""Opening dialo.db, and the ordered list of schema changes.

Every store opens its connection with `connect`: write-ahead logging (readers never wait for a writer and a writer
never waits for readers), synchronous=NORMAL (safe with WAL, far fewer disk flushes), a 30 s busy timeout and
foreign keys on. A connection may be used from any thread: each store serialises its own use with a lock.

Schema changes are `MIGRATIONS`, applied in version order and recorded in `schema_version`, each in its own
BEGIN IMMEDIATE transaction (so two processes never apply one twice, and a change that fails halfway is rolled back
and tried again at the next start). A migration waits until its table exists: the store that owns the table creates
it and then calls `migrate`, so stores may open in any order. To change the schema, append a Migration with the next
version number; never edit or renumber one that has shipped.
"""
from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

log = logging.getLogger("dialo.db")
BUSY_TIMEOUT_MS = 30_000
PRAGMAS = (f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}", "PRAGMA synchronous = NORMAL", "PRAGMA foreign_keys = ON")
VERSION_TABLE = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY,
    description TEXT NOT NULL,
    applied_at TEXT NOT NULL
)
"""


def connect(path: Path | str) -> sqlite3.Connection:
    """A connection to the SQLite file at `path`, shareable between threads, with Dialo's settings."""
    db = sqlite3.connect(path, check_same_thread=False, timeout=BUSY_TIMEOUT_MS / 1000)
    try:
        db.execute("PRAGMA journal_mode = WAL")
    except sqlite3.OperationalError as error:       # e.g. a file system without shared memory: keep the default
        log.warning("couldn't switch %s to write-ahead logging: %s", path, error)
    for pragma in PRAGMAS:
        db.execute(pragma)
    return db


def columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}


def table_exists(db: sqlite3.Connection, table: str) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone() is not None


def add_column(table: str, column: str, declaration: str) -> Callable[[sqlite3.Connection], None]:
    """A change that adds a column (unless a database upgraded before migrations were recorded already has it)."""
    def apply(db: sqlite3.Connection) -> None:
        if column not in columns(db, table):
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
    return apply


def create_index(name: str, table: str, indexed: str) -> Callable[[sqlite3.Connection], None]:
    def apply(db: sqlite3.Connection) -> None:
        db.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {table} ({indexed})")
    return apply


@dataclass(frozen=True)
class Migration:
    version: int
    table: str                                      # the table it changes: it waits until that table exists
    description: str
    apply: Callable[[sqlite3.Connection], None]


MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "analyses", "which engine account recorded each analysis", add_column("analyses", "owner_id", "INTEGER")),
    Migration(2, "analyses", "the short AI title of an untitled meeting", add_column("analyses", "ai_title", "TEXT")),
    Migration(3, "analyses", "analyses newest first", create_index("analyses_by_time", "analyses", "analyzed_at")),
    Migration(4, "analyses", "one account's analyses newest first",
              create_index("analyses_by_owner", "analyses", "owner_id, analyzed_at")),
    Migration(5, "questions", "a person's Dialo AI history for one scope",
              create_index("questions_by_scope", "questions", "user_id, scope, id")),
    Migration(6, "hubspot_syncs", "a meeting's HubSpot sends, latest first",
              create_index("hubspot_syncs_by_meeting", "hubspot_syncs", "meeting_key, id")),
)


def applied_versions(db: sqlite3.Connection) -> set[int]:
    db.execute(VERSION_TABLE)
    return {row[0] for row in db.execute("SELECT version FROM schema_version")}


def migrate(db: sqlite3.Connection, migrations: tuple[Migration, ...] = MIGRATIONS) -> list[int]:
    """Apply the migrations not yet recorded whose table exists, in version order. Returns the versions applied."""
    if db.in_transaction:
        db.commit()
    done, applied = applied_versions(db), []
    for migration in sorted(migrations, key=lambda m: m.version):
        if migration.version in done or not table_exists(db, migration.table):
            continue
        if _apply(db, migration):
            applied.append(migration.version)
    return applied


def _apply(db: sqlite3.Connection, migration: Migration) -> bool:
    db.execute("BEGIN IMMEDIATE")
    try:
        if db.execute("SELECT 1 FROM schema_version WHERE version = ?", (migration.version,)).fetchone():
            db.rollback()                           # another process applied it a moment ago
            return False
        migration.apply(db)
        db.execute("INSERT INTO schema_version (version, description, applied_at) VALUES (?, ?, ?)",
                   (migration.version, migration.description, datetime.now(timezone.utc).isoformat()))
        db.commit()
    except BaseException:
        db.rollback()
        raise
    log.info("database: applied change %d (%s)", migration.version, migration.description)
    return True
