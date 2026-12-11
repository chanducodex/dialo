"""The deal warnings Dialo has raised, and the admin's settings for warnings and Teams posting.

One row per warning key (account, rule, evidence meeting; see `deal_alerts`). A key is recorded the first time it is
seen and never again, so a warning is notified once; when the warning no longer shows, the row is marked resolved and
stays so, which is why a resolved warning never fires again. Rows keep what the notices need (labels, the question,
the meeting's title) so a later email or Teams post doesn't rebuild every account.

The settings live in `dialo_settings` (settings_store) under alerts.* and teams.* names.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from dialo_intel.db import connect
from dialo_intel.deal_alerts import QUIET_DAYS, DealWarning, clean_quiet_days
from dialo_intel.settings_store import SettingsStore

SCHEMA = """
CREATE TABLE IF NOT EXISTS deal_warnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL UNIQUE, domain TEXT NOT NULL, code TEXT NOT NULL,
    severity TEXT NOT NULL, confidence TEXT NOT NULL, label TEXT NOT NULL, detail TEXT NOT NULL, question TEXT NOT NULL,
    account_name TEXT NOT NULL, meeting_id INTEGER, meeting_title TEXT NOT NULL, owner_id INTEGER,
    first_seen TEXT NOT NULL, resolved_at TEXT);
CREATE INDEX IF NOT EXISTS deal_warnings_open ON deal_warnings (resolved_at, first_seen);
CREATE TABLE IF NOT EXISTS deal_alert_prefs (user_id INTEGER PRIMARY KEY, email INTEGER NOT NULL);
"""
FIELDS = ("code", "label", "severity", "confidence", "detail", "question", "domain", "account_name", "meeting_id",
          "meeting_title", "owner_id")
MAX_TEXT = 300


@dataclass(frozen=True)
class StoredWarning(DealWarning):
    id: int = 0
    first_seen: str = ""
    resolved_at: str | None = None


def _row_to_warning(row: tuple) -> StoredWarning:
    (wid, code, label, severity, confidence, detail, question, domain, account_name, meeting_id, meeting_title,
     owner_id, first_seen, resolved_at) = row
    return StoredWarning(code, label, severity, confidence, detail, question, domain, account_name, meeting_id,
                         meeting_title, owner_id, id=wid, first_seen=first_seen, resolved_at=resolved_at)


SELECT = f"SELECT id, {', '.join(FIELDS)}, first_seen, resolved_at FROM deal_warnings"


class DealAlertStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = connect(path)
        with self._lock, self._db:
            self._db.executescript(SCHEMA)

    def _rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def _write(self, sql: str, params: tuple = ()) -> int:
        with self._lock, self._db:
            return self._db.execute(sql, params).rowcount

    def record(self, warning: DealWarning, now: datetime | None = None) -> StoredWarning | None:
        """Keep a warning; the stored row when its key is new, None when it was seen before (open or resolved)."""
        at = (now or datetime.now(timezone.utc)).isoformat()
        values = tuple((getattr(warning, f)[:MAX_TEXT] if isinstance(getattr(warning, f), str) else getattr(warning, f))
                       for f in FIELDS)
        added = self._write(f"INSERT OR IGNORE INTO deal_warnings (key, {', '.join(FIELDS)}, first_seen) "
                            f"VALUES (?, {', '.join('?' * len(FIELDS))}, ?)", (warning.key, *values, at))
        return self.by_key(warning.key) if added else None

    def resolve_except(self, keys: set[str], now: datetime | None = None) -> int:
        """Mark every open warning not among `keys` (what shows now) resolved; returns how many."""
        at = (now or datetime.now(timezone.utc)).isoformat()
        gone = [k for (k,) in self._rows("SELECT key FROM deal_warnings WHERE resolved_at IS NULL") if k not in keys]
        with self._lock, self._db:
            self._db.executemany("UPDATE deal_warnings SET resolved_at = ? WHERE key = ?", [(at, k) for k in gone])
        return len(gone)

    def by_key(self, key: str) -> StoredWarning | None:
        found = self._rows(f"{SELECT} WHERE key = ?", (key,))
        return _row_to_warning(found[0]) if found else None

    def get(self, warning_id: int) -> StoredWarning | None:
        found = self._rows(f"{SELECT} WHERE id = ?", (int(warning_id),))
        return _row_to_warning(found[0]) if found else None

    def active(self) -> list[StoredWarning]:
        return [_row_to_warning(r) for r in self._rows(f"{SELECT} WHERE resolved_at IS NULL ORDER BY id")]

    def open_since(self, since: datetime) -> list[StoredWarning]:
        """Open warnings first seen at or after `since`: the ones whose emails and posts may still be due."""
        return [_row_to_warning(r) for r in self._rows(f"{SELECT} WHERE resolved_at IS NULL AND first_seen >= ? "
                                                       "ORDER BY id", (since.isoformat(),))]

    def forget_meeting(self, meeting_id: int) -> int:
        """A deleted meeting: drop the warnings it was the evidence for."""
        return self._write("DELETE FROM deal_warnings WHERE meeting_id = ?", (int(meeting_id),))

    # ---- each person's choice -------------------------------------------------------------------------------
    def emails_wanted(self, user_id: int) -> bool:
        found = self._rows("SELECT email FROM deal_alert_prefs WHERE user_id = ?", (int(user_id),))
        return bool(found[0][0]) if found else True

    def set_emails_wanted(self, user_id: int, on: bool) -> None:
        self._write("INSERT INTO deal_alert_prefs VALUES (?, ?) ON CONFLICT(user_id) DO UPDATE SET email = excluded.email",
                    (int(user_id), int(bool(on))))


# ---- the admin's settings ----------------------------------------------------------------------------------------
@dataclass(frozen=True)
class AlertSettings:
    warnings: bool = True              # raise deal warnings (bell)
    quiet_days: int = QUIET_DAYS
    email: bool = False                # email them too (needs Dialo's email set up)
    teams_recaps: bool = True          # post recaps to saved Teams channels
    teams_warnings: bool = True        # post deal warnings to saved Teams channels
    teams_quotes: bool = False         # include words said in the call
    teams_scores: bool = False         # include lead score and sentiment


SWITCHES = {"warnings": "alerts.warnings", "email": "alerts.email", "teams_recaps": "teams.recaps",
            "teams_warnings": "teams.warnings", "teams_quotes": "teams.quotes", "teams_scores": "teams.scores"}
LAST_DAILY = "alerts.last_daily"


def load_settings(store: SettingsStore) -> AlertSettings:
    base = AlertSettings()
    stored = {name: store.get(key) for name, key in SWITCHES.items()}
    switches = {name: value == "1" if value in ("0", "1") else getattr(base, name) for name, value in stored.items()}
    return AlertSettings(quiet_days=clean_quiet_days(store.get("alerts.quiet_days")) or base.quiet_days, **switches)


def save_settings(store: SettingsStore, chosen: AlertSettings) -> None:
    if clean_quiet_days(chosen.quiet_days) is None:
        raise ValueError("Choose between 3 and 60 days without a meeting.")
    for name, key in SWITCHES.items():
        store.set(key, "1" if getattr(chosen, name) else "0")
    store.set("alerts.quiet_days", str(chosen.quiet_days))
