"""Trackers in SQLite (dialo.db): the trackers themselves, the hits found in each meeting, which analysis each meeting
was last scanned for, and the log of cue cards shown while calls were live.

A meeting's hits are replaced whole on every scan (phrase hits and concept hits separately), so a rescan never adds
twice. Any change to the trackers moves `version` on, which makes the next look at a meeting scan it again. Deleting a
tracker deletes its hits and cue log; deleting a meeting (`forget_meeting`) deletes everything kept about it.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from dialo_intel.db import connect
from dialo_intel.tracker_defs import STARTERS, CueCard, Hit, Tracker, TrackerError, starter

SCHEMA = """
CREATE TABLE IF NOT EXISTS trackers (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, category TEXT NOT NULL, phrases TEXT NOT NULL,
    concept TEXT NOT NULL DEFAULT '', alert_to TEXT NOT NULL DEFAULT '[]', card TEXT NOT NULL DEFAULT '{}',
    enabled INTEGER NOT NULL DEFAULT 1, starter TEXT, saved_at TEXT NOT NULL, saved_by TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS trackers_by_name ON trackers (name COLLATE NOCASE);
CREATE TABLE IF NOT EXISTS tracker_hits (
    meeting_id INTEGER NOT NULL, tracker_id INTEGER NOT NULL, start_ms INTEGER NOT NULL, seconds REAL NOT NULL,
    speaker TEXT NOT NULL, phrase TEXT NOT NULL, quote TEXT NOT NULL, kind TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS tracker_hits_by_meeting ON tracker_hits (meeting_id, kind);
CREATE INDEX IF NOT EXISTS tracker_hits_by_tracker ON tracker_hits (tracker_id, meeting_id);
CREATE TABLE IF NOT EXISTS tracker_scans (
    meeting_id INTEGER PRIMARY KEY, phrase_key TEXT, concept_key TEXT, scanned_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tracker_cues (
    id INTEGER PRIMARY KEY AUTOINCREMENT, meeting_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
    tracker_id INTEGER NOT NULL, at_ms INTEGER NOT NULL, shown_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS tracker_cues_by_meeting ON tracker_cues (meeting_id, user_id);
CREATE TABLE IF NOT EXISTS tracker_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""
COLUMNS = "id, name, category, phrases, concept, alert_to, card, enabled, starter"
HIT_COLUMNS = "tracker_id, start_ms, seconds, speaker, phrase, quote, kind"
BUMP = ("INSERT INTO tracker_meta (key, value) VALUES ('version', '1') "
        "ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1")
IN_BATCH = 500


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _card_json(card: CueCard) -> str:
    return json.dumps({"points": list(card.points), "proof": list(card.proof), "links": [list(l) for l in card.links]})


def _card(text: str) -> CueCard:
    data = json.loads(text or "{}")
    return CueCard(tuple(data.get("points") or ()), tuple(data.get("proof") or ()),
                   tuple((str(label), str(path)) for label, path in data.get("links") or ()))


def _tracker(row: tuple) -> Tracker:
    tracker_id, name, category, phrases, concept, alert_to, card, enabled, from_starter = row
    return Tracker(int(tracker_id), name, category, tuple(json.loads(phrases)), concept,
                   tuple(int(u) for u in json.loads(alert_to)), _card(card), bool(enabled), from_starter)


def _batches(ids: Iterable[int]) -> list[list[int]]:
    unique = sorted({int(i) for i in ids})
    return [unique[i:i + IN_BATCH] for i in range(0, len(unique), IN_BATCH)]


class TrackerStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = connect(path)
        with self._lock, self._db:
            self._db.executescript(SCHEMA)

    def _rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    # ---- the trackers ----------------------------------------------------------------------------------------
    def all(self) -> list[Tracker]:
        return [_tracker(r) for r in self._rows(f"SELECT {COLUMNS} FROM trackers ORDER BY name COLLATE NOCASE")]

    def enabled(self) -> list[Tracker]:
        return [t for t in self.all() if t.enabled]

    def get(self, tracker_id: int) -> Tracker | None:
        rows = self._rows(f"SELECT {COLUMNS} FROM trackers WHERE id = ?", (int(tracker_id),))
        return _tracker(rows[0]) if rows else None

    def version(self) -> int:
        rows = self._rows("SELECT value FROM tracker_meta WHERE key = 'version'")
        return int(rows[0][0]) if rows else 0

    def save(self, tracker: Tracker, actor: str) -> Tracker:
        """Add a tracker (id 0) or replace one; refuses a second tracker with the same name."""
        values = (tracker.name, tracker.category, json.dumps(list(tracker.phrases)), tracker.concept,
                  json.dumps(list(tracker.alert_to)), _card_json(tracker.card), int(tracker.enabled), _now(), actor)
        try:
            with self._lock, self._db:
                if tracker.id:
                    self._db.execute("UPDATE trackers SET name = ?, category = ?, phrases = ?, concept = ?, "
                                     "alert_to = ?, card = ?, enabled = ?, saved_at = ?, saved_by = ? WHERE id = ?",
                                     (*values, int(tracker.id)))
                    saved_id = int(tracker.id)
                else:
                    saved_id = int(self._db.execute(
                        "INSERT INTO trackers (name, category, phrases, concept, alert_to, card, enabled, saved_at, "
                        "saved_by, starter) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (*values, tracker.starter)).lastrowid)
                self._db.execute(BUMP)
        except sqlite3.IntegrityError as error:
            raise TrackerError(f"There's already a tracker called {tracker.name}.") from error
        return self.get(saved_id) or replace(tracker, id=saved_id)

    def set_enabled(self, tracker_id: int, on: bool) -> bool:
        with self._lock, self._db:
            changed = self._db.execute("UPDATE trackers SET enabled = ? WHERE id = ?",
                                       (int(bool(on)), int(tracker_id))).rowcount
            self._db.execute(BUMP)
        return changed > 0

    def delete(self, tracker_id: int) -> bool:
        with self._lock, self._db:
            gone = self._db.execute("DELETE FROM trackers WHERE id = ?", (int(tracker_id),)).rowcount
            self._db.execute("DELETE FROM tracker_hits WHERE tracker_id = ?", (int(tracker_id),))
            self._db.execute("DELETE FROM tracker_cues WHERE tracker_id = ?", (int(tracker_id),))
            self._db.execute(BUMP)
        return gone > 0

    def starters_left(self) -> list[Tracker]:
        added = {r[0] for r in self._rows("SELECT starter FROM trackers WHERE starter IS NOT NULL")}
        return [s for s in STARTERS if s.starter not in added]

    def add_starter(self, key: str, actor: str) -> Tracker | None:
        """Add a starter tracker, switched on; None when there is no such starter or it is already here."""
        found = starter(key)
        if found is None or found not in self.starters_left():
            return None
        try:
            return self.save(found, actor)
        except TrackerError:                         # a tracker of the admin's own already has its name
            return None

    # ---- hits ----------------------------------------------------------------------------------------------
    def _replace_hits(self, meeting_id: int, hits: list[Hit], kind: str, key_column: str, key: str) -> None:
        mid = int(meeting_id)
        with self._lock, self._db:
            self._db.execute("DELETE FROM tracker_hits WHERE meeting_id = ? AND kind = ?", (mid, kind))
            self._db.executemany(f"INSERT INTO tracker_hits (meeting_id, {HIT_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                 [(mid, h.tracker_id, h.start_ms, h.seconds, h.speaker, h.phrase, h.quote, kind)
                                  for h in hits])
            self._db.execute(f"INSERT INTO tracker_scans (meeting_id, {key_column}, scanned_at) VALUES (?, ?, ?) "
                             f"ON CONFLICT(meeting_id) DO UPDATE SET {key_column} = excluded.{key_column}, "
                             "scanned_at = excluded.scanned_at", (mid, key, _now()))

    def save_scan(self, meeting_id: int, hits: list[Hit], key: str) -> None:
        """A meeting's phrase hits, and the scan they came from (`scan_key`)."""
        self._replace_hits(meeting_id, [h for h in hits if h.kind == "phrase"], "phrase", "phrase_key", key)

    def save_concepts(self, meeting_id: int, hits: list[Hit], key: str) -> None:
        """A meeting's concept hits (found by the AI, quotes checked), and the check they came from."""
        self._replace_hits(meeting_id, [h for h in hits if h.kind == "concept"], "concept", "concept_key", key)

    def keep_concepts(self, meeting_id: int, tracker_ids: Iterable[int]) -> None:
        """Drop a meeting's concept hits for every tracker not listed (switched off, or no longer has a concept)."""
        keep = sorted({int(i) for i in tracker_ids})
        marks = ",".join("?" * len(keep))
        unlisted = f" AND tracker_id NOT IN ({marks})" if keep else ""
        with self._lock, self._db:
            self._db.execute(f"DELETE FROM tracker_hits WHERE meeting_id = ? AND kind = 'concept'{unlisted}",
                             (int(meeting_id), *keep))

    def _key(self, meeting_id: int, column: str) -> str | None:
        rows = self._rows(f"SELECT {column} FROM tracker_scans WHERE meeting_id = ?", (int(meeting_id),))
        return rows[0][0] if rows else None

    def scan_key(self, meeting_id: int) -> str | None:
        return self._key(meeting_id, "phrase_key")

    def concept_key(self, meeting_id: int) -> str | None:
        return self._key(meeting_id, "concept_key")

    def hits_for(self, meeting_id: int) -> list[Hit]:
        rows = self._rows(f"SELECT {HIT_COLUMNS} FROM tracker_hits WHERE meeting_id = ? ORDER BY start_ms, tracker_id",
                          (int(meeting_id),))
        return [Hit(*r) for r in rows]

    def counts(self, meeting_ids: Iterable[int]) -> dict[int, dict[int, int]]:
        """Tracker id -> meeting id -> how many hits, for these meetings."""
        found: dict[int, dict[int, int]] = {}
        for batch in _batches(meeting_ids):
            marks = ",".join("?" * len(batch))
            for tracker_id, meeting_id, n in self._rows(
                    f"SELECT tracker_id, meeting_id, COUNT(*) FROM tracker_hits WHERE meeting_id IN ({marks}) "
                    "GROUP BY tracker_id, meeting_id", tuple(batch)):
                found.setdefault(int(tracker_id), {})[int(meeting_id)] = int(n)
        return found

    def hits_in(self, tracker_id: int, meeting_ids: Iterable[int]) -> dict[int, list[Hit]]:
        """Meeting id -> one tracker's hits, earliest first, for these meetings."""
        found: dict[int, list[Hit]] = {}
        for batch in _batches(meeting_ids):
            marks = ",".join("?" * len(batch))
            for row in self._rows(f"SELECT meeting_id, {HIT_COLUMNS} FROM tracker_hits WHERE tracker_id = ? AND "
                                  f"meeting_id IN ({marks}) ORDER BY start_ms", (int(tracker_id), *batch)):
                found.setdefault(int(row[0]), []).append(Hit(*row[1:]))
        return found

    def forget_meeting(self, meeting_id: int) -> None:
        with self._lock, self._db:
            for table in ("tracker_hits", "tracker_scans", "tracker_cues"):
                self._db.execute(f"DELETE FROM {table} WHERE meeting_id = ?", (int(meeting_id),))

    # ---- cue cards shown while calls were live -------------------------------------------------------------
    def log_cue(self, meeting_id: int, *, user_id: int, tracker_id: int, at_ms: int,
                now: datetime | None = None) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT INTO tracker_cues (meeting_id, user_id, tracker_id, at_ms, shown_at) "
                             "VALUES (?, ?, ?, ?, ?)", (int(meeting_id), int(user_id), int(tracker_id), int(at_ms),
                                                        (now or datetime.now(timezone.utc)).isoformat()))

    def cue_times(self, meeting_id: int, user_id: int) -> dict[int, list[int]]:
        """Tracker id -> when in the call (ms) its card was shown to this person, earliest first."""
        found: dict[int, list[int]] = {}
        for tracker_id, at_ms in self._rows("SELECT tracker_id, at_ms FROM tracker_cues WHERE meeting_id = ? AND "
                                            "user_id = ? ORDER BY at_ms", (int(meeting_id), int(user_id))):
            found.setdefault(int(tracker_id), []).append(int(at_ms))
        return found

    def last_cues(self, meeting_id: int, user_id: int) -> dict[int, int]:
        return {tracker_id: times[-1] for tracker_id, times in self.cue_times(meeting_id, user_id).items()}

    def cues_for(self, meeting_id: int, user_id: int | None = None) -> list[dict]:
        """The cards shown in a meeting (to one person, or to anyone), in the order they were shown."""
        mine, params = ("AND c.user_id = ?", (int(meeting_id), int(user_id))) if user_id is not None else ("", (int(meeting_id),))
        rows = self._rows("SELECT c.user_id, c.tracker_id, t.name, c.at_ms, c.shown_at FROM tracker_cues c "
                          f"JOIN trackers t ON t.id = c.tracker_id WHERE c.meeting_id = ? {mine} ORDER BY c.id", params)
        return [{"user_id": u, "tracker_id": t, "name": n, "at_ms": at, "shown_at": shown} for u, t, n, at, shown in rows]
