"""How long Dialo keeps meetings, and legal holds: the admin's limits, the holds, and which meetings are due.

Three limits, each off (keep forever) until an admin sets a number of days, counted from when the meeting ended:
  recordings   the video and audio files, and clip links' cuts of them; the transcript and notes stay
  transcripts  the whole meeting: the engine's transcript and recording, and everything Dialo keeps about it
  notes        Dialo's AI notes on it (the analysis, Dialo AI answers, live notes) and what was made from them (deal
               warnings, week stories, ticked action items); the transcript stays
Recordings usually go first and notes last (for example 90, 365 and 730 days); when the transcript limit comes first
the notes go with the meeting, since Dialo can't show notes for a meeting the engine no longer has.

A legal hold keeps everything about a meeting: set on one meeting, or for every meeting with an invitee at a domain
or address. Held meetings are never due, and can't be deleted by hand either. `due` is pure; the run that deletes
is retention_job.py.
"""
from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dialo_intel.db import connect
from dialo_intel.engine_client import parse_time
from dialo_intel.policy_store import clean_domains, clean_emails
from dialo_intel.recording_plan import is_external
from dialo_intel.settings_store import SettingsStore

KINDS = ("recordings", "transcripts", "notes")
LABELS = {"recordings": "Recordings (video and audio)", "transcripts": "Meetings with their transcripts",
          "notes": "AI notes"}
SHORT = {"recordings": "Recording", "transcripts": "Meeting and transcript", "notes": "AI notes"}
SUGGESTED = {"recordings": 90, "transcripts": 365, "notes": 730}
MIN_DAYS, MAX_DAYS = 7, 3650
FINISHED = ("completed", "failed")             # only a finished meeting's data is ever due
ON_HOLD = "This meeting is on legal hold, so it can't be deleted. An admin can lift the hold first."
SCHEMA = """
CREATE TABLE IF NOT EXISTS retention_holds (meeting_id INTEGER PRIMARY KEY, held_by TEXT NOT NULL, held_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS retention_done (
    meeting_id INTEGER NOT NULL, kind TEXT NOT NULL, done_at TEXT NOT NULL, PRIMARY KEY (meeting_id, kind));
CREATE TABLE IF NOT EXISTS retention_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL, actor TEXT NOT NULL, dry_run INTEGER NOT NULL,
    deleted TEXT NOT NULL, failed INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS retention_lease (name TEXT PRIMARY KEY, holder TEXT NOT NULL, until TEXT NOT NULL);
"""


@dataclass(frozen=True)
class Limits:
    recordings: int | None = None              # days; None keeps forever
    transcripts: int | None = None
    notes: int | None = None
    hold_domains: frozenset[str] = frozenset()
    hold_emails: frozenset[str] = frozenset()

    @property
    def on(self) -> bool:
        return any(self.days(kind) for kind in KINDS)

    def days(self, kind: str) -> int | None:
        return getattr(self, kind)


@dataclass(frozen=True)
class Candidate:
    """Something due for deletion: `kind` of one meeting."""
    meeting_id: int
    owner_id: int | None                       # the engine account that recorded it
    kind: str
    ended: datetime
    title: str = ""


def _days(value) -> int | None:
    text = str(value or "").strip()
    if not text:
        return None
    if not text.isdigit() or not MIN_DAYS <= int(text) <= MAX_DAYS:
        raise ValueError(f"Keep things for {MIN_DAYS} to {MAX_DAYS} days, or leave the box empty to keep them forever.")
    return int(text)


def limits_from_form(*, recordings: str, transcripts: str, notes: str, hold_domains: str, hold_emails: str) -> Limits:
    return Limits(recordings=_days(recordings), transcripts=_days(transcripts), notes=_days(notes),
                  hold_domains=clean_domains(hold_domains), hold_emails=clean_emails(hold_emails))


# ---- which meetings are due -------------------------------------------------------------------------------------
def ended_at(row: dict) -> datetime | None:
    data = row.get("data") if isinstance(row.get("data"), dict) else {}
    return parse_time(row.get("end_time")) or parse_time(row.get("start_time")) or parse_time(data.get("scheduled_at"))


def invitees(row: dict) -> tuple[str, ...]:
    data = row.get("data") if isinstance(row.get("data"), dict) else {}
    people = data.get("attendees") if isinstance(data.get("attendees"), list) else []
    return tuple(str(p.get("email") or "").strip().lower() for p in people if isinstance(p, dict) and p.get("email"))


def is_held(meeting_id: int, guests, limits: Limits, holds: frozenset[int]) -> bool:
    """A legal hold covers this meeting: on the meeting itself, or on one of its invitees' domains or addresses."""
    return (int(meeting_id) in holds or any(g in limits.hold_emails for g in guests)
            or any(is_external((g,), limits.hold_domains) is False for g in guests if "@" in g))


def _kinds_due(ended: datetime, limits: Limits, done: frozenset, meeting_id: int, analysed: bool,
               now: datetime) -> list[str]:
    past = {k for k in KINDS if limits.days(k) and ended + timedelta(days=limits.days(k)) <= now}
    if "transcripts" in past:
        return ["transcripts"]                  # the whole meeting goes: its recording and notes with it
    recordings = ["recordings"] if "recordings" in past and (meeting_id, "recordings") not in done else []
    return recordings + (["notes"] if "notes" in past and analysed else [])


def due(rows: list[dict], analysed: dict[int, datetime], limits: Limits, holds: frozenset[int], done: frozenset,
        now: datetime, titles: dict[int, str] | None = None) -> list[Candidate]:
    """What is due now. `rows`: every account's finished engine meetings; `analysed`: {meeting id: meeting end} of
    Dialo's notes, including notes whose meeting the engine no longer has."""
    if not limits.on:
        return []
    titles, found, seen = titles or {}, [], set()
    for row in rows:
        mid, ended = row.get("id"), ended_at(row)
        if mid is None or ended is None or str(row.get("status") or "").lower() not in FINISHED:
            continue
        seen.add(int(mid))
        if is_held(int(mid), invitees(row), limits, holds):
            continue
        for kind in _kinds_due(ended, limits, done, int(mid), int(mid) in analysed, now):
            found.append(Candidate(int(mid), row.get("user_id"), kind, ended, titles.get(int(mid), "")))
    for mid, ended in analysed.items():          # notes whose meeting is gone from the engine
        if (mid in seen or mid in holds or not limits.notes or ended is None
                or ended + timedelta(days=limits.notes) > now):
            continue
        found.append(Candidate(mid, None, "notes", ended, titles.get(mid, "")))
    return sorted(found, key=lambda c: (c.ended, c.meeting_id, KINDS.index(c.kind)))


def next_deletions(ended: datetime | None, limits: Limits, done: frozenset, meeting_id: int) -> list[tuple[str, datetime]]:
    """When each kept part of a meeting goes, soonest first (what the meeting page shows)."""
    if ended is None:
        return []
    when = {k: ended + timedelta(days=limits.days(k)) for k in KINDS
            if limits.days(k) and (meeting_id, k) not in done}
    if "transcripts" in when:
        when = {k: min(at, when["transcripts"]) for k, at in when.items()}
    return sorted(((SHORT[k], at) for k, at in when.items()), key=lambda pair: pair[1])


# ---- the store --------------------------------------------------------------------------------------------------
def _now() -> datetime:
    return datetime.now(timezone.utc)


class RetentionStore:
    """Limits (in dialo_settings), holds, what was already deleted, the run history and the run lease."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = connect(path)
        self._settings = SettingsStore(path)
        with self._lock, self._db:
            self._db.executescript(SCHEMA)

    _OPEN: dict[str, "RetentionStore"] = {}
    _OPEN_LOCK = threading.Lock()

    @classmethod
    def at(cls, data_dir: Path) -> "RetentionStore":
        """One per database file for the process (the meeting page and the Delete button ask it about holds)."""
        key = str((Path(data_dir) / "dialo.db").resolve())
        with cls._OPEN_LOCK:
            if key not in cls._OPEN:
                cls._OPEN[key] = cls(Path(data_dir) / "dialo.db")
            return cls._OPEN[key]

    def _rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def _write(self, sql: str, params: tuple = ()) -> int:
        with self._lock, self._db:
            return self._db.execute(sql, params).rowcount

    # ---- limits ----------------------------------------------------------------------------------------
    def limits(self) -> Limits:
        get = self._settings.get

        def days(kind: str) -> int | None:
            value = get(f"retention.{kind}_days") or ""
            return int(value) if value.isdigit() and MIN_DAYS <= int(value) <= MAX_DAYS else None

        def listed(key: str) -> str:
            try:
                found = json.loads(get(key) or "[]")
            except ValueError:
                return ""
            return "\n".join(str(v) for v in found) if isinstance(found, list) else ""

        return Limits(recordings=days("recordings"), transcripts=days("transcripts"), notes=days("notes"),
                      hold_domains=clean_domains(listed("retention.hold_domains")),
                      hold_emails=clean_emails(listed("retention.hold_emails")))

    def save_limits(self, limits: Limits) -> None:
        for kind in KINDS:
            self._settings.set(f"retention.{kind}_days", str(limits.days(kind) or ""))
        self._settings.set("retention.hold_domains", json.dumps(sorted(limits.hold_domains)))
        self._settings.set("retention.hold_emails", json.dumps(sorted(limits.hold_emails)))

    # ---- legal holds -------------------------------------------------------------------------------------
    def hold(self, meeting_id: int, actor: str, now: datetime | None = None) -> bool:
        return self._write("INSERT OR IGNORE INTO retention_holds VALUES (?, ?, ?)",
                           (int(meeting_id), actor, (now or _now()).isoformat())) > 0

    def release(self, meeting_id: int) -> bool:
        return self._write("DELETE FROM retention_holds WHERE meeting_id = ?", (int(meeting_id),)) > 0

    def holds(self) -> frozenset[int]:
        return frozenset(r[0] for r in self._rows("SELECT meeting_id FROM retention_holds"))

    def held_list(self) -> list[dict]:
        found = self._rows("SELECT meeting_id, held_by, held_at FROM retention_holds ORDER BY held_at DESC")
        return [{"meeting_id": m, "held_by": by, "held_at": at} for m, by, at in found]

    # ---- what was deleted, and the runs -----------------------------------------------------------------------
    def mark_done(self, meeting_id: int, kind: str, now: datetime | None = None) -> None:
        self._write("INSERT OR REPLACE INTO retention_done VALUES (?, ?, ?)",
                    (int(meeting_id), kind, (now or _now()).isoformat()))

    def done(self) -> frozenset[tuple[int, str]]:
        return frozenset((m, k) for m, k in self._rows("SELECT meeting_id, kind FROM retention_done"))

    def forget_meeting(self, meeting_id: int) -> None:
        """A deleted meeting's bookkeeping goes with it."""
        self._write("DELETE FROM retention_done WHERE meeting_id = ?", (int(meeting_id),))

    def record_run(self, actor: str, dry_run: bool, deleted: dict[str, int], failed: int,
                   now: datetime | None = None) -> None:
        self._write("INSERT INTO retention_runs (started_at, actor, dry_run, deleted, failed) VALUES (?, ?, ?, ?, ?)",
                    ((now or _now()).isoformat(), actor, int(dry_run), json.dumps(deleted), int(failed)))

    def runs(self, limit: int = 10) -> list[dict]:
        found = self._rows("SELECT started_at, actor, dry_run, deleted, failed FROM retention_runs ORDER BY id DESC "
                           "LIMIT ?", (int(limit),))
        return [{"at": at, "actor": actor, "dry_run": bool(dry), "deleted": json.loads(deleted), "failed": failed}
                for at, actor, dry, deleted, failed in found]

    def last_automatic(self) -> datetime | None:
        found = self._rows("SELECT started_at FROM retention_runs WHERE actor = 'Dialo' AND dry_run = 0 "
                           "ORDER BY id DESC LIMIT 1")
        return parse_time(found[0][0]) if found else None

    def lease(self, holder: str, ttl: timedelta, now: datetime | None = None) -> bool:
        """Take or renew the run lease; False while another process holds an unexpired one."""
        at = now or _now()
        self._write("INSERT OR IGNORE INTO retention_lease VALUES ('run', ?, ?)", (holder, (at + ttl).isoformat()))
        return self._write("UPDATE retention_lease SET holder = ?, until = ? WHERE name = 'run' "
                           "AND (holder = ? OR until < ?)", (holder, (at + ttl).isoformat(), holder, at.isoformat())) > 0

    def release_lease(self, holder: str) -> None:
        self._write("DELETE FROM retention_lease WHERE name = 'run' AND holder = ?", (holder,))


def on_hold(data_dir: Path, meeting_id: int, row: dict | None) -> bool:
    """Whether a legal hold keeps this meeting (the Delete button asks before deleting)."""
    store = RetentionStore.at(data_dir)
    return is_held(int(meeting_id), invitees(row or {}), store.limits(), store.holds())
