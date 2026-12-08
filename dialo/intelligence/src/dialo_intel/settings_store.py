"""Dialo settings admins change on a page (kept in SQLite), and the Claude backend that reads them.

Today: which Claude model analyses meetings and which answers Dialo AI, and how long each may take.
`StoredModelBackend` looks the choice up on every call, so a change applies to the next meeting
without a restart.
"""
from __future__ import annotations

import re
import sqlite3
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path

from dialo_intel.llm import ClaudeCliBackend

MODELS = ("sonnet", "opus", "haiku")                     # the Claude Code CLI's model aliases
FULL_MODEL = re.compile(r"claude-[a-z0-9][a-z0-9.\-]{2,60}")
# purpose -> (label, default timeout in seconds, allowed range)
PURPOSES = {
    "analysis": ("Meeting analysis", 600, (60, 1800)),
    "ask": ("Dialo AI (chat and quick ask)", 120, (30, 300)),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS dialo_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
"""


def clean_model(value: str | None) -> str | None:
    """A Claude CLI model alias, or a full Claude model id. Anything else is refused."""
    name = (value or "").strip().lower()
    return name if name in MODELS or FULL_MODEL.fullmatch(name) else None


def clean_timeout(purpose: str, value) -> int | None:
    if purpose not in PURPOSES:
        return None
    try:
        seconds = int(str(value).strip())
    except ValueError:
        return None
    low, high = PURPOSES[purpose][2]
    return seconds if low <= seconds <= high else None


class SettingsStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False, timeout=10)
        with self._lock, self._db:
            self._db.executescript(SCHEMA)

    def get(self, key: str) -> str | None:
        with self._lock:
            found = self._db.execute("SELECT value FROM dialo_settings WHERE key = ?", (key,)).fetchone()
        return found[0] if found else None

    def set(self, key: str, value: str) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT INTO dialo_settings VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE "
                             "SET value = excluded.value, updated_at = excluded.updated_at",
                             (key, value, datetime.now(timezone.utc).isoformat()))

    def model(self, purpose: str, default: str) -> str:
        return clean_model(self.get(f"ai.{purpose}.model")) or default

    def timeout(self, purpose: str, default: int) -> int:
        return clean_timeout(purpose, self.get(f"ai.{purpose}.timeout_s") or "") or default

    def save_ai(self, purpose: str, model: str, timeout_s) -> None:
        name, seconds = clean_model(model), clean_timeout(purpose, timeout_s)
        if purpose not in PURPOSES or name is None or seconds is None:
            raise ValueError("Pick a Claude model and a time limit in range.")
        self.set(f"ai.{purpose}.model", name)
        self.set(f"ai.{purpose}.timeout_s", str(seconds))


class StoredModelBackend:
    """The Claude CLI backend, with the model and time limit an admin chose (read on every call)."""

    def __init__(self, store: SettingsStore, purpose: str, default_model: str, default_timeout_s: int,
                 runner=subprocess.run, executable: str | None = None, timeout_cap: int | None = None) -> None:
        self.store, self.purpose = store, purpose
        self.default_model, self.default_timeout_s = default_model, default_timeout_s
        self.runner, self.executable, self.timeout_cap = runner, executable, timeout_cap

    @property
    def model(self) -> str:
        return self.store.model(self.purpose, self.default_model)

    @property
    def timeout_s(self) -> int:
        chosen = self.store.timeout(self.purpose, self.default_timeout_s)
        return min(chosen, self.timeout_cap) if self.timeout_cap else chosen

    def capped(self, seconds: int) -> "StoredModelBackend":
        """The same model, but each call ends after at most `seconds` (writing help answers within a minute)."""
        return StoredModelBackend(self.store, self.purpose, self.default_model, self.default_timeout_s,
                                  runner=self.runner, executable=self.executable, timeout_cap=int(seconds))

    def complete_json(self, *, system: str, prompt: str, stdin_text: str, schema: dict) -> dict:
        backend = ClaudeCliBackend(model=self.model, timeout_s=self.timeout_s, runner=self.runner,
                                   executable=self.executable)
        return backend.complete_json(system=system, prompt=prompt, stdin_text=stdin_text, schema=schema)
