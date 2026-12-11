"""Playlists in dialo.db: a call library of whole meetings and moments, in order, each with a note.

A playlist belongs to one person. It is private (only its owner and the colleagues it is shared with by name) or open
to the team (everyone signed in to Dialo). An item names a meeting and, for a moment, where it starts and ends in the
recording; it never copies the meeting itself. Who may open an item's meeting is decided when the playlist is read
(web_playlists checks MeetingAccess for every item), and private meetings are taken out of team playlists.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from dialo_intel.db import connect

PRIVATE, TEAM = "private", "team"
VISIBILITIES = (PRIVATE, TEAM)
MAX_NAME, MAX_ABOUT, MAX_NOTE = 80, 500, 500
MAX_PLAYLISTS = 100                 # per owner
MAX_ITEMS = 200                     # per playlist
MAX_SECONDS = 12 * 3600             # a moment lies inside a recording no longer than this
SCHEMA = """
CREATE TABLE IF NOT EXISTS playlists (
    id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL, name TEXT NOT NULL, about TEXT NOT NULL,
    visibility TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS playlists_by_owner ON playlists (owner_id);
CREATE TABLE IF NOT EXISTS playlist_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    playlist_id INTEGER NOT NULL REFERENCES playlists (id) ON DELETE CASCADE,
    position INTEGER NOT NULL, meeting_id INTEGER NOT NULL, start_s REAL, end_s REAL, note TEXT NOT NULL,
    added_by INTEGER NOT NULL, added_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS playlist_items_in_order ON playlist_items (playlist_id, position);
CREATE INDEX IF NOT EXISTS playlist_items_by_meeting ON playlist_items (meeting_id);
CREATE TABLE IF NOT EXISTS playlist_shares (
    playlist_id INTEGER NOT NULL REFERENCES playlists (id) ON DELETE CASCADE, user_id INTEGER NOT NULL,
    shared_by INTEGER NOT NULL, shared_at TEXT NOT NULL, PRIMARY KEY (playlist_id, user_id));
CREATE INDEX IF NOT EXISTS playlist_shares_by_user ON playlist_shares (user_id);
"""
_PLAYLIST = "id, owner_id, name, about, visibility, created_at, updated_at"
_ITEM = "id, playlist_id, position, meeting_id, start_s, end_s, note, added_by, added_at"


class PlaylistError(ValueError):
    """A playlist change that can't be made, in words for the person."""


@dataclass(frozen=True)
class Playlist:
    id: int
    owner_id: int
    name: str
    about: str
    visibility: str
    created_at: str
    updated_at: str

    @property
    def team(self) -> bool:
        return self.visibility == TEAM


@dataclass(frozen=True)
class Item:
    id: int
    playlist_id: int
    position: int
    meeting_id: int
    start_s: float | None
    end_s: float | None
    note: str
    added_by: int
    added_at: str

    @property
    def kind(self) -> str:
        """clip (a start and an end), moment (a start only) or meeting (the whole meeting)."""
        if self.start_s is None:
            return "meeting"
        return "clip" if self.end_s is not None else "moment"


def clean_name(name: str) -> str:
    text = " ".join((name or "").split())
    if not text:
        raise PlaylistError("Give the playlist a name.")
    if len(text) > MAX_NAME:
        raise PlaylistError(f"A playlist name can be at most {MAX_NAME} characters.")
    return text


def clean_text(text: str, limit: int, what: str) -> str:
    value = (text or "").strip()
    if len(value) > limit:
        raise PlaylistError(f"{what} can be at most {limit} characters.")
    return value


def clean_visibility(visibility: str) -> str:
    if visibility not in VISIBILITIES:
        raise PlaylistError("Choose who can see the playlist: only you and the people you share it with, or the team.")
    return visibility


def clean_moment(start_s: float | None, end_s: float | None) -> tuple[float | None, float | None]:
    """(start, end) in seconds, rounded to a tenth: both None for the whole meeting, an end only after a start."""
    if start_s is None:
        if end_s is not None:
            raise PlaylistError("A moment needs a start as well as an end.")
        return None, None
    if not 0 <= start_s < MAX_SECONDS:
        raise PlaylistError("A moment's start must be inside the recording.")
    if end_s is not None and not start_s < end_s <= MAX_SECONDS:
        raise PlaylistError("A moment's start must come before its end.")
    return round(float(start_s), 1), None if end_s is None else round(float(end_s), 1)


class PlaylistStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = connect(path)
        with self._lock, self._db:
            self._db.executescript(SCHEMA)

    def _rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def _playlists(self, where: str, params: tuple = ()) -> list[Playlist]:
        return [Playlist(*row) for row in self._rows(f"SELECT {_PLAYLIST} FROM playlists WHERE {where} "
                                                     "ORDER BY lower(name), id", params)]

    # ---- playlists -----------------------------------------------------------------------------------------------
    def create(self, *, owner_id: int, name: str, about: str, visibility: str, now: datetime) -> Playlist:
        values = (clean_name(name), clean_text(about, MAX_ABOUT, "A description"), clean_visibility(visibility))
        with self._lock, self._db:
            owned = self._db.execute("SELECT COUNT(*) FROM playlists WHERE owner_id = ?", (int(owner_id),)).fetchone()[0]
            if owned >= MAX_PLAYLISTS:
                raise PlaylistError(f"You can have at most {MAX_PLAYLISTS} playlists. Delete one you no longer use.")
            new_id = self._db.execute(
                "INSERT INTO playlists (owner_id, name, about, visibility, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (int(owner_id), *values, now.isoformat(), now.isoformat())).lastrowid
        return self.get(new_id)

    def get(self, playlist_id: int) -> Playlist | None:
        found = self._playlists("id = ?", (int(playlist_id),))
        return found[0] if found else None

    def update(self, playlist_id: int, *, name: str, about: str, visibility: str, now: datetime) -> Playlist | None:
        values = (clean_name(name), clean_text(about, MAX_ABOUT, "A description"), clean_visibility(visibility))
        with self._lock, self._db:
            self._db.execute("UPDATE playlists SET name = ?, about = ?, visibility = ?, updated_at = ? WHERE id = ?",
                             (*values, now.isoformat(), int(playlist_id)))
        return self.get(playlist_id)

    def delete(self, playlist_id: int) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM playlists WHERE id = ?", (int(playlist_id),))

    def owned_by(self, user_id: int) -> list[Playlist]:
        return self._playlists("owner_id = ?", (int(user_id),))

    def shared_with(self, user_id: int) -> list[Playlist]:
        """Other people's playlists shared with this person by name."""
        return self._playlists("owner_id <> ? AND id IN (SELECT playlist_id FROM playlist_shares WHERE user_id = ?)",
                               (int(user_id), int(user_id)))

    def team(self, but_owner: int) -> list[Playlist]:
        """Other people's playlists open to the team."""
        return self._playlists("visibility = ? AND owner_id <> ?", (TEAM, int(but_owner)))

    def can_view(self, playlist: Playlist, user_id: int) -> bool:
        return playlist.owner_id == user_id or playlist.team or self.is_shared(playlist.id, user_id)

    def item_counts(self, playlist_ids) -> dict[int, int]:
        ids = [int(i) for i in playlist_ids]
        if not ids:
            return {}
        marks = ", ".join("?" * len(ids))
        rows = self._rows(f"SELECT playlist_id, COUNT(*) FROM playlist_items WHERE playlist_id IN ({marks}) "
                          "GROUP BY playlist_id", tuple(ids))
        return {**{i: 0 for i in ids}, **dict(rows)}

    # ---- sharing by name -------------------------------------------------------------------------------------------
    def share(self, playlist_id: int, user_id: int, *, by: int, now: datetime) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT OR IGNORE INTO playlist_shares VALUES (?, ?, ?, ?)",
                             (int(playlist_id), int(user_id), int(by), now.isoformat()))

    def unshare(self, playlist_id: int, user_id: int) -> bool:
        with self._lock, self._db:
            return self._db.execute("DELETE FROM playlist_shares WHERE playlist_id = ? AND user_id = ?",
                                    (int(playlist_id), int(user_id))).rowcount > 0

    def is_shared(self, playlist_id: int, user_id: int) -> bool:
        return bool(self._rows("SELECT 1 FROM playlist_shares WHERE playlist_id = ? AND user_id = ?",
                               (int(playlist_id), int(user_id))))

    def shares(self, playlist_id: int) -> list[int]:
        return [r[0] for r in self._rows("SELECT user_id FROM playlist_shares WHERE playlist_id = ? ORDER BY shared_at",
                                         (int(playlist_id),))]

    # ---- items -----------------------------------------------------------------------------------------------------
    def items(self, playlist_id: int) -> list[Item]:
        return [Item(*row) for row in self._rows(f"SELECT {_ITEM} FROM playlist_items WHERE playlist_id = ? "
                                                 "ORDER BY position, id", (int(playlist_id),))]

    def add_item(self, playlist_id: int, *, meeting_id: int, start_s: float | None, end_s: float | None, note: str,
                 added_by: int, now: datetime) -> Item:
        start, end = clean_moment(start_s, end_s)
        text = clean_text(note, MAX_NOTE, "A note")
        with self._lock, self._db:
            count, last = self._db.execute("SELECT COUNT(*), COALESCE(MAX(position), 0) FROM playlist_items "
                                           "WHERE playlist_id = ?", (int(playlist_id),)).fetchone()
            if count >= MAX_ITEMS:
                raise PlaylistError(f"A playlist can hold at most {MAX_ITEMS} items. Start another one.")
            new_id = self._db.execute(
                "INSERT INTO playlist_items (playlist_id, position, meeting_id, start_s, end_s, note, added_by, added_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (int(playlist_id), last + 1, int(meeting_id), start, end, text, int(added_by), now.isoformat())).lastrowid
            self._db.execute("UPDATE playlists SET updated_at = ? WHERE id = ?", (now.isoformat(), int(playlist_id)))
        return next(i for i in self.items(playlist_id) if i.id == new_id)

    def set_note(self, playlist_id: int, item_id: int, note: str) -> bool:
        text = clean_text(note, MAX_NOTE, "A note")
        with self._lock, self._db:
            return self._db.execute("UPDATE playlist_items SET note = ? WHERE id = ? AND playlist_id = ?",
                                    (text, int(item_id), int(playlist_id))).rowcount > 0

    def move(self, playlist_id: int, item_id: int, direction: str) -> bool:
        """Swap an item with its neighbour above ("up") or below ("down"); False when it can't move that way."""
        order = [i.id for i in self.items(playlist_id)]
        if int(item_id) not in order or direction not in ("up", "down"):
            return False
        at = order.index(int(item_id))
        to = at - 1 if direction == "up" else at + 1
        if not 0 <= to < len(order):
            return False
        moved = [*order]
        moved[at], moved[to] = moved[to], moved[at]
        with self._lock, self._db:
            self._db.executemany("UPDATE playlist_items SET position = ? WHERE id = ?",
                                 [(n + 1, item) for n, item in enumerate(moved)])
        return True

    def remove_item(self, playlist_id: int, item_id: int) -> bool:
        with self._lock, self._db:
            return self._db.execute("DELETE FROM playlist_items WHERE id = ? AND playlist_id = ?",
                                    (int(item_id), int(playlist_id))).rowcount > 0

    def drop_private_from_team(self, private_ids, playlist_id: int | None = None) -> int:
        """Take private meetings out of team playlists (one, or all): how many items went. Pages call this as they
        read, so it only writes when a private meeting is actually in a team playlist."""
        locked = {int(i) for i in private_ids}
        if not locked:
            return 0
        scope, params = ("AND id = ?", (int(playlist_id),)) if playlist_id is not None else ("", ())
        in_team = self._rows("SELECT DISTINCT meeting_id FROM playlist_items WHERE playlist_id IN "
                             f"(SELECT id FROM playlists WHERE visibility = ? {scope})", (TEAM, *params))
        ids = sorted(locked & {row[0] for row in in_team})
        if not ids:
            return 0
        marks = ", ".join("?" * len(ids))
        with self._lock, self._db:
            return self._db.execute(
                f"DELETE FROM playlist_items WHERE meeting_id IN ({marks}) AND playlist_id IN "
                f"(SELECT id FROM playlists WHERE visibility = ? {scope})", (*ids, TEAM, *params)).rowcount

    def forget_meeting(self, meeting_id: int) -> None:
        """A deleted meeting leaves every playlist."""
        with self._lock, self._db:
            self._db.execute("DELETE FROM playlist_items WHERE meeting_id = ?", (int(meeting_id),))
