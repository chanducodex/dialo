"""The recording notice and guests' objections.

An admin writes the notice (what is recorded, why, how to object, a privacy contact) and the sentence the rep says at
the start of a call. The live meeting banner and the rep's prep email show it. When the admin switches it on, every
outside guest of a meeting Dialo will record also gets the notice by email shortly before the call (consent_email.py),
with a signed one-click "Please don't record me" link.

Each disclosure is a row in `consent_notices` (one per meeting occurrence and guest); its link is the row id signed
with a key kept in this database, so a changed link is refused. A guest's objection (`consent_objections`) keeps
the planner from recording that occurrence; an objection that comes after the recording is flagged to the owner and
admins to review.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dialo_intel.db import connect
from dialo_intel.email_layout import Section
from dialo_intel.engine_client import parse_time
from dialo_intel.plan_store import stamp
from dialo_intel.recording_plan import same_occurrence
from dialo_intel.settings_store import SettingsStore

SCHEMA = """
CREATE TABLE IF NOT EXISTS consent_notices (
    id INTEGER PRIMARY KEY AUTOINCREMENT, row_id INTEGER NOT NULL, owner_id INTEGER NOT NULL, platform TEXT NOT NULL,
    native_id TEXT NOT NULL, at TEXT NOT NULL, email TEXT NOT NULL, created_at TEXT NOT NULL,
    UNIQUE (row_id, at, email));
CREATE TABLE IF NOT EXISTS consent_objections (
    notice_id INTEGER PRIMARY KEY, row_id INTEGER NOT NULL, owner_id INTEGER NOT NULL, at TEXT NOT NULL,
    email TEXT NOT NULL, state TEXT NOT NULL, objected_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS consent_objections_by_time ON consent_objections (at);
CREATE TABLE IF NOT EXISTS consent_meta (name TEXT PRIMARY KEY, value TEXT NOT NULL);
"""
MAX_NOTICE, MAX_SAY = 2000, 400
STATES = ("planned", "recorded")      # objected before the call (the notetaker stays away) or after it was recorded
KEEP_OBJECTIONS = timedelta(hours=6)  # past the start, an objection no longer steers the planner
TOKEN = re.compile(r"^(\d{1,12})\.([0-9a-f]{32})$")
DEFAULT_SAY = ("Before we start: {bot_name} is recording and transcribing this call so I can keep accurate notes. "
               "Is everyone all right with that?")
EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{3,253}$")


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class Notice:
    """The admin's recording notice. Empty text means no notice: nothing is shown or sent."""
    text: str = ""
    say: str = ""
    contact: str = ""                 # a privacy contact address
    disclose: bool = False            # email outside guests before the call

    @property
    def active(self) -> bool:
        return bool(self.text.strip())

    def say_for(self, bot_name: str) -> str:
        return (self.say or DEFAULT_SAY).replace("{bot_name}", bot_name)


def notice_sections(notice: Notice, bot_name: str) -> tuple[Section, ...]:
    """The notice in the rep's prep email: what to say at the start, and the notice itself (none when unset)."""
    if not notice.active:
        return ()
    paragraphs = [f"Say at the start: \"{notice.say_for(bot_name)}\"", notice.text]
    if notice.contact:
        paragraphs.append(f"Privacy questions: {notice.contact}")
    return (Section("🎙 Recording notice", paragraphs=paragraphs),)


def clean_notice(text: str, say: str, contact: str, disclose: str) -> Notice:
    address = (contact or "").strip().lower()
    if address and not EMAIL.fullmatch(address):
        raise ValueError("The privacy contact must be an email address, or left empty.")
    return Notice(text=(text or "").strip()[:MAX_NOTICE], say=" ".join((say or "").split())[:MAX_SAY],
                  contact=address, disclose=disclose == "on")


@dataclass(frozen=True)
class Disclosure:
    id: int
    row_id: int
    owner_id: int                     # the Dialo account whose calendar has the meeting
    platform: str
    native_id: str
    at: str
    email: str


@dataclass(frozen=True)
class Objection:
    notice_id: int
    row_id: int
    owner_id: int
    at: str
    email: str
    state: str
    objected_at: str


class ConsentStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = connect(path)
        self._settings = SettingsStore(path)
        with self._lock, self._db:
            self._db.executescript(SCHEMA)

    _OPEN: dict[str, "ConsentStore"] = {}
    _OPEN_LOCK = threading.Lock()

    @classmethod
    def at(cls, data_dir: Path) -> "ConsentStore":
        """One store per database file for the process (the planner and the email worker read it every pass)."""
        key = str((Path(data_dir) / "dialo.db").resolve())
        with cls._OPEN_LOCK:
            if key not in cls._OPEN:
                cls._OPEN[key] = cls(Path(data_dir) / "dialo.db")
            return cls._OPEN[key]

    def _rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    # ---- the admin's notice ----------------------------------------------------------------------------
    def notice(self) -> Notice:
        get = self._settings.get
        return Notice(text=get("consent.notice") or "", say=get("consent.say") or "",
                      contact=get("consent.contact") or "", disclose=get("consent.disclose") == "1")

    def save_notice(self, notice: Notice) -> None:
        for key, value in (("consent.notice", notice.text), ("consent.say", notice.say),
                           ("consent.contact", notice.contact), ("consent.disclose", "1" if notice.disclose else "0")):
            self._settings.set(key, value)

    # ---- signed links ------------------------------------------------------------------------------------
    def _key(self) -> bytes:
        with self._lock, self._db:
            self._db.execute("INSERT OR IGNORE INTO consent_meta VALUES ('signing_key', ?)", (secrets.token_hex(32),))
            found = self._db.execute("SELECT value FROM consent_meta WHERE name = 'signing_key'").fetchone()
        return bytes.fromhex(found[0])

    def _signature(self, notice_id: int) -> str:
        return hmac.new(self._key(), f"optout:{int(notice_id)}".encode(), hashlib.sha256).hexdigest()[:32]

    def token(self, notice_id: int) -> str:
        return f"{int(notice_id)}.{self._signature(notice_id)}"

    def verify(self, token: str) -> Disclosure | None:
        """The disclosure a link names, or None when the link was changed or never issued."""
        found = TOKEN.fullmatch((token or "").strip())
        if not found or not hmac.compare_digest(found.group(2), self._signature(int(found.group(1)))):
            return None
        return self.disclosure(int(found.group(1)))

    # ---- disclosures -------------------------------------------------------------------------------------
    def disclose(self, *, row_id: int, owner_id: int, platform: str, native_id: str, at: datetime,
                 email: str) -> Disclosure:
        """The disclosure for this occurrence and guest, made the first time it is asked for."""
        with self._lock, self._db:
            self._db.execute("INSERT OR IGNORE INTO consent_notices (row_id, owner_id, platform, native_id, at, email, "
                             "created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                             (int(row_id), int(owner_id), platform, native_id, stamp(at), email.lower(),
                              _now().isoformat()))
        found = self._rows("SELECT id FROM consent_notices WHERE row_id = ? AND at = ? AND email = ?",
                           (int(row_id), stamp(at), email.lower()))
        return self.disclosure(found[0][0])

    def told_elsewhere(self, *, row_id: int, platform: str, native_id: str, at: datetime | None, email: str) -> bool:
        """The guest already has a notice for this meeting through a colleague's copy of the invite."""
        found = self._rows("SELECT at FROM consent_notices WHERE platform = ? AND native_id = ? AND email = ? "
                           "AND row_id != ?", (platform, native_id, email.lower(), int(row_id)))
        return any(same_occurrence(stored, at) for (stored,) in found)

    def disclosure(self, notice_id: int) -> Disclosure | None:
        found = self._rows("SELECT id, row_id, owner_id, platform, native_id, at, email FROM consent_notices "
                           "WHERE id = ?", (int(notice_id),))
        return Disclosure(*found[0]) if found else None

    # ---- objections --------------------------------------------------------------------------------------
    def objection(self, notice_id: int) -> Objection | None:
        found = self._rows("SELECT notice_id, row_id, owner_id, at, email, state, objected_at FROM consent_objections "
                           "WHERE notice_id = ?", (int(notice_id),))
        return Objection(*found[0]) if found else None

    def record_objection(self, disclosure: Disclosure, state: str, now: datetime | None = None) -> bool:
        """Keep the guest's objection; False when they had already objected."""
        if state not in STATES:
            raise ValueError(f"Unknown objection state {state!r}.")
        with self._lock, self._db:
            return self._db.execute(
                "INSERT OR IGNORE INTO consent_objections VALUES (?, ?, ?, ?, ?, ?, ?)",
                (disclosure.id, disclosure.row_id, disclosure.owner_id, disclosure.at, disclosure.email, state,
                 (now or _now()).isoformat())).rowcount > 0

    def objected_occurrences(self, now: datetime) -> frozenset[tuple[int, str]]:
        """(row id, start time) of the upcoming occurrences a guest asked not to be recorded in."""
        found = self._rows("SELECT row_id, at FROM consent_objections WHERE state = 'planned' AND at >= ?",
                           (stamp(now - KEEP_OBJECTIONS),))
        return frozenset((int(row_id), at) for row_id, at in found)

    def objected(self, row_id: int, at: datetime | None, platform: str = "", native_id: str = "") -> bool:
        """Whether a guest objected to this occurrence, before or after it was recorded: on this row, or on any
        colleague's copy of the invite (the same meeting link)."""
        found = self._rows("SELECT o.at FROM consent_objections o JOIN consent_notices n ON n.id = o.notice_id "
                           "WHERE o.row_id = ? OR (? != '' AND n.platform = ? AND n.native_id = ?)",
                           (int(row_id), native_id, platform, native_id))
        return any(same_occurrence(stored, at) for (stored,) in found)

    def objected_between(self, platform: str, native_id: str, earliest: datetime, latest: datetime) -> bool:
        """Whether a guest objected to an occurrence of the meeting with this link that starts between `earliest` and
        `latest`, on anyone's copy of the invite (for a pasted link that names no calendar meeting)."""
        found = self._rows("SELECT o.at FROM consent_objections o JOIN consent_notices n ON n.id = o.notice_id "
                           "WHERE n.platform = ? AND n.native_id = ?", (platform, native_id))
        starts = (parse_time(stored) for (stored,) in found)
        return any(at is not None and earliest <= at <= latest for at in starts)

    def has_objections(self) -> bool:
        return bool(self._rows("SELECT 1 FROM consent_objections LIMIT 1"))

    def objections(self, limit: int = 50) -> list[Objection]:
        found = self._rows("SELECT notice_id, row_id, owner_id, at, email, state, objected_at FROM consent_objections "
                           "ORDER BY objected_at DESC LIMIT ?", (int(limit),))
        return [Objection(*row) for row in found]
