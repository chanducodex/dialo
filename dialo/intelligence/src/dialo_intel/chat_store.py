"""Chat with history: each person's conversations with Dialo, their messages, and attached text files.

Every read and write is scoped to the person who owns the chat; a chat id alone opens nothing.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS chats (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, title TEXT NOT NULL,
    context TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS chats_by_user ON chats (user_id, updated_at);
CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL,
    citations TEXT NOT NULL DEFAULT '[]', links TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS chat_messages_by_chat ON chat_messages (chat_id, id);
CREATE TABLE IF NOT EXISTS chat_attachments (
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, name TEXT NOT NULL, content TEXT NOT NULL,
    created_at TEXT NOT NULL);
"""
ROLES = ("user", "assistant")
MAX_TITLE = 80
MAX_CHATS_LISTED = 100
MAX_ATTACHMENTS = 5


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class Chat:
    id: int
    user_id: int
    title: str
    context: dict = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""


@dataclass(frozen=True)
class Message:
    id: int
    role: str
    content: str
    citations: tuple[dict, ...] = ()
    links: dict = field(default_factory=dict)
    created_at: str = ""


@dataclass(frozen=True)
class Attachment:
    id: int
    name: str
    content: str

    @property
    def size(self) -> int:
        return len(self.content.encode("utf-8"))


def clean_title(raw: str) -> str:
    title = " ".join((raw or "").split())[:MAX_TITLE]
    return title or "New chat"


def _chat(row: tuple) -> Chat:
    chat_id, user_id, title, context, created, updated = row
    try:
        parsed = json.loads(context or "{}")
    except ValueError:
        parsed = {}
    return Chat(chat_id, user_id, title, parsed if isinstance(parsed, dict) else {}, created, updated)


class ChatStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False, timeout=10)
        with self._lock, self._db:
            self._db.executescript(SCHEMA)

    def _rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    # ---- chats ---------------------------------------------------------------------------------
    def create(self, user_id: int, title: str, context: dict | None = None) -> Chat:
        now = _now()
        with self._lock, self._db:
            cursor = self._db.execute("INSERT INTO chats (user_id, title, context, created_at, updated_at) "
                                      "VALUES (?, ?, ?, ?, ?)",
                                      (user_id, clean_title(title), json.dumps(context or {}), now, now))
        return Chat(int(cursor.lastrowid), user_id, clean_title(title), dict(context or {}), now, now)

    def chats(self, user_id: int) -> list[Chat]:
        return [_chat(r) for r in self._rows("SELECT id, user_id, title, context, created_at, updated_at FROM chats "
                                             "WHERE user_id = ? ORDER BY updated_at DESC, id DESC LIMIT ?",
                                             (user_id, MAX_CHATS_LISTED))]

    def chat(self, user_id: int, chat_id: int) -> Chat | None:
        found = self._rows("SELECT id, user_id, title, context, created_at, updated_at FROM chats "
                           "WHERE id = ? AND user_id = ?", (chat_id, user_id))
        return _chat(found[0]) if found else None

    def rename(self, user_id: int, chat_id: int, title: str) -> bool:
        with self._lock, self._db:
            cursor = self._db.execute("UPDATE chats SET title = ?, updated_at = ? WHERE id = ? AND user_id = ?",
                                      (clean_title(title), _now(), chat_id, user_id))
        return cursor.rowcount == 1

    def set_context(self, user_id: int, chat_id: int, context: dict) -> bool:
        """Pin the chat to another meeting, account or file, or to nothing (all the meetings the person may see)."""
        with self._lock, self._db:
            cursor = self._db.execute("UPDATE chats SET context = ?, updated_at = ? WHERE id = ? AND user_id = ?",
                                      (json.dumps(context or {}), _now(), chat_id, user_id))
        return cursor.rowcount == 1

    def delete(self, user_id: int, chat_id: int) -> bool:
        if self.chat(user_id, chat_id) is None:
            return False
        with self._lock, self._db:
            self._db.execute("DELETE FROM chat_messages WHERE chat_id = ?", (chat_id,))
            self._db.execute("DELETE FROM chat_attachments WHERE chat_id = ?", (chat_id,))
            self._db.execute("DELETE FROM chats WHERE id = ? AND user_id = ?", (chat_id, user_id))
        return True

    # ---- messages ------------------------------------------------------------------------------
    def add_message(self, user_id: int, chat_id: int, role: str, content: str,
                    citations: list[dict] | None = None, links: dict | None = None) -> Message | None:
        if role not in ROLES or self.chat(user_id, chat_id) is None:
            return None
        now = _now()
        with self._lock, self._db:
            cursor = self._db.execute(
                "INSERT INTO chat_messages (chat_id, role, content, citations, links, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (chat_id, role, content, json.dumps(citations or []), json.dumps(links or {}), now))
            self._db.execute("UPDATE chats SET updated_at = ? WHERE id = ?", (now, chat_id))
        return Message(int(cursor.lastrowid), role, content, tuple(citations or ()), dict(links or {}), now)

    def messages(self, user_id: int, chat_id: int) -> list[Message]:
        if self.chat(user_id, chat_id) is None:
            return []
        found = self._rows("SELECT id, role, content, citations, links, created_at FROM chat_messages "
                           "WHERE chat_id = ? ORDER BY id", (chat_id,))
        return [Message(i, role, content, tuple(json.loads(cites or "[]")), json.loads(links or "{}"), created)
                for i, role, content, cites, links, created in found]

    # ---- attachments ---------------------------------------------------------------------------
    def attach(self, user_id: int, chat_id: int, name: str, content: str) -> Attachment | None:
        if self.chat(user_id, chat_id) is None or len(self.attachments(user_id, chat_id)) >= MAX_ATTACHMENTS:
            return None
        with self._lock, self._db:
            cursor = self._db.execute("INSERT INTO chat_attachments (chat_id, name, content, created_at) "
                                      "VALUES (?, ?, ?, ?)", (chat_id, name, content, _now()))
        return Attachment(int(cursor.lastrowid), name, content)

    def attachments(self, user_id: int, chat_id: int) -> list[Attachment]:
        if self.chat(user_id, chat_id) is None:
            return []
        return [Attachment(i, name, content) for i, name, content in
                self._rows("SELECT id, name, content FROM chat_attachments WHERE chat_id = ? ORDER BY id", (chat_id,))]

    def detach(self, user_id: int, chat_id: int, attachment_id: int) -> bool:
        if self.chat(user_id, chat_id) is None:
            return False
        with self._lock, self._db:
            cursor = self._db.execute("DELETE FROM chat_attachments WHERE id = ? AND chat_id = ?",
                                      (attachment_id, chat_id))
        return cursor.rowcount == 1
