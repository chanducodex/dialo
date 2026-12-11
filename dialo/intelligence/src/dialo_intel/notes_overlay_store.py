"""People's edits to a meeting's AI notes, kept apart from the stored analysis.

The analysis Claude wrote stays exactly as it was saved (store.py). This overlay holds what people changed on top of
it, one row per changed part, each with who changed it and when:

- "summary": the summary text
- "item:<key>": one of Claude's action items (task, owner, due), or {"removed": true}. <key> is the item's
  `accounts_view.action_key` as Claude wrote it, so an edit follows its item, not its place in the list.
- "added:<n>": an action item someone added
- "followup": the customer follow-up draft (subject and body)

`notes_overlay.apply` lays the overlay over a stored analysis for every place the notes are used. Restoring a part
deletes its row, so Claude's version shows again; a deleted meeting's edits go with it (`forget_meeting`).
"""
from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Iterable, Mapping

from dialo_intel.db import connect
from dialo_intel.engine_client import parse_time

MAX_SUMMARY, MAX_TASK, MAX_OWNER, MAX_DUE = 5_000, 300, 120, 80
MAX_SUBJECT, MAX_BODY = 200, 10_000
MAX_ADDED = 10                     # action items people may add to one meeting
MAX_NAME = 200                     # an editor's name as kept beside their edit
IN_BATCH = 500                     # values per IN (...) list
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
PART = re.compile(r"summary|followup|item:[0-9a-f]{16}|added:\d{1,4}")
SCHEMA = """
CREATE TABLE IF NOT EXISTS notes_overlay (
    meeting_id INTEGER NOT NULL, part TEXT NOT NULL, value TEXT NOT NULL, user_id INTEGER NOT NULL,
    by_name TEXT NOT NULL, edited_at TEXT NOT NULL, PRIMARY KEY (meeting_id, part));
"""


class EditError(ValueError):
    """An edit that can't be kept; the message says what to fix."""


@dataclass(frozen=True)
class Editor:
    user_id: int
    name: str


@dataclass(frozen=True)
class Edit:
    part: str
    value: Mapping[str, object]      # read-only: {"text"}, {"task", "owner", "due"}, {"removed"} or {"subject", "body"}
    user_id: int
    by: str                        # the person's name when they made the edit
    at: datetime | None


@dataclass(frozen=True)
class Overlay:
    meeting_id: int
    edits: tuple[Edit, ...] = ()

    def part(self, name: str) -> Edit | None:
        return next((e for e in self.edits if e.part == name), None)

    @property
    def summary(self) -> Edit | None:
        return self.part("summary")

    @property
    def followup(self) -> Edit | None:
        return self.part("followup")

    def item(self, key: str) -> Edit | None:
        return self.part(f"item:{key}")

    @property
    def added(self) -> tuple[Edit, ...]:
        found = [e for e in self.edits if e.part.startswith("added:")]
        return tuple(sorted(found, key=lambda e: int(e.part.split(":", 1)[1])))

    @property
    def note_editors(self) -> tuple[str, ...]:
        """Who edited the notes themselves (not the follow-up draft), earliest first."""
        notes = sorted((e for e in self.edits if e.part != "followup"),
                       key=lambda e: e.at or datetime.min.replace(tzinfo=timezone.utc))
        return tuple(dict.fromkeys(e.by for e in notes))


# ---- cleaning what people type ------------------------------------------------------------------------------------
def one_line(value, limit: int, what: str) -> str:
    text = " ".join(CONTROL.sub("", str(value or "")).split())
    if len(text) > limit:
        raise EditError(f"Keep the {what} under {limit:,} characters.")
    return text


def text_block(value, limit: int, what: str) -> str:
    text = CONTROL.sub("", str(value or "").replace("\r\n", "\n").replace("\r", "\n")).strip()
    if len(text) > limit:
        raise EditError(f"Keep the {what} under {limit:,} characters.")
    return text


def clean_item(fields: dict) -> dict:
    task = one_line(fields.get("task"), MAX_TASK, "task")
    if not task:
        raise EditError("Write the task.")
    return {"task": task, "owner": one_line(fields.get("owner"), MAX_OWNER, "owner"),
            "due": one_line(fields.get("due"), MAX_DUE, "due date")}


def _checked_part(part: str, kinds: tuple[str, ...]) -> str:
    if not PART.fullmatch(part or "") or not part.startswith(kinds):
        raise EditError("That part of the notes doesn't exist.")
    return part


class NotesOverlayStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = connect(path)
        with self._lock, self._db:
            self._db.executescript(SCHEMA)

    # ---- reading ------------------------------------------------------------------------------------------------
    @staticmethod
    def _edit(row: tuple) -> Edit:
        part, value, user_id, by, at = row
        return Edit(part, MappingProxyType(json.loads(value)), int(user_id), by, parse_time(at))

    def get(self, meeting_id: int) -> Overlay:
        with self._lock:
            rows = self._db.execute("SELECT part, value, user_id, by_name, edited_at FROM notes_overlay "
                                    "WHERE meeting_id = ? ORDER BY part", (int(meeting_id),)).fetchall()
        return Overlay(int(meeting_id), tuple(self._edit(r) for r in rows))

    def for_meetings(self, meeting_ids: Iterable) -> dict[int, Overlay]:
        """The overlays of these meetings, only those with edits."""
        wanted = sorted({int(i) for i in meeting_ids if i is not None})
        found: dict[int, list[Edit]] = {}
        for start in range(0, len(wanted), IN_BATCH):
            chunk = wanted[start:start + IN_BATCH]
            with self._lock:
                rows = self._db.execute("SELECT meeting_id, part, value, user_id, by_name, edited_at "
                                        f"FROM notes_overlay WHERE meeting_id IN ({','.join('?' * len(chunk))}) "
                                        "ORDER BY part", chunk).fetchall()
            for row in rows:
                found.setdefault(int(row[0]), []).append(self._edit(row[1:]))
        return {meeting_id: Overlay(meeting_id, tuple(edits)) for meeting_id, edits in found.items()}

    # ---- writing ------------------------------------------------------------------------------------------------
    @staticmethod
    def _row(meeting_id: int, part: str, value: dict, editor: Editor) -> tuple:
        name = " ".join(CONTROL.sub("", str(editor.name or "")).split())[:MAX_NAME] or "Someone"
        return (int(meeting_id), part, json.dumps(value, ensure_ascii=False), int(editor.user_id), name,
                datetime.now(timezone.utc).isoformat())

    def _put(self, meeting_id: int, part: str, value: dict, editor: Editor) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT OR REPLACE INTO notes_overlay VALUES (?, ?, ?, ?, ?, ?)",
                             self._row(meeting_id, part, value, editor))

    def save_summary(self, meeting_id: int, text: str, editor: Editor) -> None:
        summary = text_block(text, MAX_SUMMARY, "summary")
        if not summary:
            raise EditError("Write the summary, or restore Dialo's.")
        self._put(meeting_id, "summary", {"text": summary}, editor)

    def save_item(self, meeting_id: int, part: str, fields: dict, editor: Editor) -> None:
        self._put(meeting_id, _checked_part(part, ("item:", "added:")), clean_item(fields), editor)

    def remove_item(self, meeting_id: int, part: str, editor: Editor) -> None:
        """Claude's item is marked removed (so it can be restored); an added one is simply deleted."""
        if _checked_part(part, ("item:", "added:")).startswith("added:"):
            self.restore(meeting_id, part)
        else:
            self._put(meeting_id, part, {"removed": True}, editor)

    def add_item(self, meeting_id: int, fields: dict, editor: Editor) -> str:
        """Add an action item; returns its part name. The count and the new number are read and written in one
        transaction (taking the write lock first), so two people adding at once each get their own item."""
        item = clean_item(fields)
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            taken = [int(row[0].split(":", 1)[1]) for row in self._db.execute(
                "SELECT part FROM notes_overlay WHERE meeting_id = ? AND part LIKE 'added:%'", (int(meeting_id),))]
            if len(taken) >= MAX_ADDED:
                raise EditError(f"A meeting can have up to {MAX_ADDED} added action items.")
            part = f"added:{max(taken, default=0) + 1}"
            self._db.execute("INSERT INTO notes_overlay VALUES (?, ?, ?, ?, ?, ?)",
                             self._row(meeting_id, part, item, editor))
        return part

    def save_followup(self, meeting_id: int, subject: str, body: str, editor: Editor) -> None:
        title = one_line(subject, MAX_SUBJECT, "subject")
        text = text_block(body, MAX_BODY, "email")
        if not title or not text:
            raise EditError("Write a subject and the email, or restore Dialo's draft.")
        self._put(meeting_id, "followup", {"subject": title, "body": text}, editor)

    def restore(self, meeting_id: int, part: str) -> bool:
        """Drop one edit, so Claude's version shows again. True when there was one."""
        with self._lock, self._db:
            return self._db.execute("DELETE FROM notes_overlay WHERE meeting_id = ? AND part = ?",
                                    (int(meeting_id), str(part))).rowcount > 0

    def forget_meeting(self, meeting_id: int) -> None:
        """A deleted meeting's edits go with it."""
        with self._lock, self._db:
            self._db.execute("DELETE FROM notes_overlay WHERE meeting_id = ?", (int(meeting_id),))
