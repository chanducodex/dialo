"""Sharing a meeting: read grants to colleagues, and expiring links for anyone (or only named people).

A link's token is 32 random bytes, shown once and stored only as a SHA-256 hash, so the database never
holds a working link. Passwords are argon2id hashes. Every open is counted, with the address hashed
under a per-install salt. Forgetting a meeting removes its grants and links.

A clip link that includes the recording gets its own media file, cut on the server to only that range
(share_clips.py). The files live in clips/ next to the database (Dialo's data dir), named by link id, and
are deleted when their link is turned off, its meeting's recording is deleted or its meeting is forgotten; expired
ones are swept.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from dialo_intel.db import connect

EXPIRY_DAYS = (1, 7, 30, 90)
MIN_PASSWORD = 8
MAX_RESTRICTIONS = 50
MAX_CLIP_S = 12 * 3600
MAX_CLIP_LENGTH_S = 10 * 60
CLIP_STATES = ("preparing", "ready", "failed")
TOO_LONG_TO_CUT = "Clips longer than 10 minutes aren't cut. Make a new, shorter clip link."
log = logging.getLogger("dialo.share")
_EMAIL = re.compile(r"^[a-z0-9._%+'-]+@[a-z0-9-]+(\.[a-z0-9-]+)*\.[a-z]{2,}$")
_DOMAIN = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)*\.[a-z]{2,}$")
_hasher = PasswordHasher()

SCHEMA = """
CREATE TABLE IF NOT EXISTS share_grants (
    meeting_id INTEGER NOT NULL, user_id INTEGER NOT NULL, owner_id INTEGER NOT NULL,
    granted_by INTEGER NOT NULL, granted_at TEXT NOT NULL, PRIMARY KEY (meeting_id, user_id));
CREATE INDEX IF NOT EXISTS share_grants_by_user ON share_grants (user_id);
CREATE TABLE IF NOT EXISTS share_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT, token_hash TEXT NOT NULL UNIQUE, meeting_id INTEGER NOT NULL,
    owner_id INTEGER NOT NULL, created_by INTEGER NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
    revoked_at TEXT, password_hash TEXT, show_recording INTEGER NOT NULL, allow_download INTEGER NOT NULL,
    restrict_to TEXT NOT NULL, clip_start REAL, clip_end REAL, uses INTEGER NOT NULL DEFAULT 0, last_opened_at TEXT);
CREATE INDEX IF NOT EXISTS share_links_by_meeting ON share_links (meeting_id);
CREATE TABLE IF NOT EXISTS share_opens (
    id INTEGER PRIMARY KEY AUTOINCREMENT, link_id INTEGER NOT NULL, opened_at TEXT NOT NULL, ip_hash TEXT NOT NULL,
    viewer_user_id INTEGER);
CREATE TABLE IF NOT EXISTS share_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS share_clips (
    link_id INTEGER PRIMARY KEY, state TEXT NOT NULL, kind TEXT, error TEXT, updated_at TEXT NOT NULL);
"""
_FROM = "share_links LEFT JOIN share_clips ON share_clips.link_id = share_links.id"


class ShareError(ValueError):
    """A share request that can't be honoured, in words for the person."""


@dataclass(frozen=True)
class LinkOptions:
    days: int
    password: str
    show_recording: bool
    allow_download: bool
    restrict_to: tuple[str, ...]
    clip_start: float | None
    clip_end: float | None


@dataclass(frozen=True)
class Link:
    id: int
    meeting_id: int
    owner_id: int
    created_by: int
    created_at: str
    expires_at: str
    revoked_at: str | None
    has_password: bool
    show_recording: bool
    allow_download: bool
    restrict_to: tuple[str, ...]
    clip_start: float | None
    clip_end: float | None
    uses: int
    last_opened_at: str | None
    password_hash: str = ""
    clip_state: str = ""          # a clip with the recording: preparing, ready or failed ("" for anything else)
    clip_kind: str = ""           # what was cut: audio or video
    clip_error: str = ""          # why the cut failed, for the owner

    @property
    def is_clip(self) -> bool:
        return self.clip_start is not None and self.clip_end is not None

    @property
    def clip_ready(self) -> bool:
        return self.is_clip and self.show_recording and self.clip_state == "ready"

    def status(self, now: datetime) -> str:
        if self.revoked_at:
            return "revoked"
        return "expired" if datetime.fromisoformat(self.expires_at) <= now else "active"


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def clean_restriction(text: str) -> tuple[str, ...]:
    """'sam@acme.test, @globex.test' -> ('sam@acme.test', 'globex.test'). Raises on anything else."""
    items = [part.strip().lower().lstrip("@") if "@" not in part.strip()[1:] else part.strip().lower()
             for part in re.split(r"[,\s;]+", text or "") if part.strip()]
    if len(items) > MAX_RESTRICTIONS:
        raise ShareError(f"List at most {MAX_RESTRICTIONS} emails or domains.")
    for item in items:
        if len(item) > 254 or not (_EMAIL.match(item) or _DOMAIN.match(item)):
            raise ShareError("Use full email addresses or domains such as acme.com.")
    return tuple(dict.fromkeys(items))


def viewer_allowed(restrict_to: tuple[str, ...], email: str | None) -> bool:
    """Anyone, when the link names nobody; else a signed-in email that is listed or under a listed domain."""
    if not restrict_to:
        return True
    wanted = (email or "").strip().lower()
    if "@" not in wanted:
        return False
    domain = wanted.rsplit("@", 1)[1]
    return any(wanted == item if "@" in item else (domain == item or domain.endswith("." + item))
               for item in restrict_to)


def _clip(options: LinkOptions) -> tuple[float | None, float | None]:
    start, end = options.clip_start, options.clip_end
    if start is None and end is None:
        return None, None
    if start is None or end is None or start < 0 or end <= start or end > MAX_CLIP_S:
        raise ShareError("A clip needs a start before its end, inside the recording.")
    start, end = round(float(start), 1), round(float(end), 1)
    if end <= start:
        raise ShareError("A clip needs a start before its end, inside the recording.")
    if end - start > MAX_CLIP_LENGTH_S:
        raise ShareError(f"A clip can be at most {MAX_CLIP_LENGTH_S // 60} minutes long.")
    return start, end


class ShareStore:
    def __init__(self, path: Path, clips_dir: Path | None = None) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.clips_dir = clips_dir or path.parent / "clips"
        self._lock = threading.Lock()
        self._db = connect(path)
        with self._lock, self._db:
            self._db.executescript(SCHEMA)
            for key in ("ip_salt", "cookie_key"):
                self._db.execute("INSERT OR IGNORE INTO share_meta VALUES (?, ?)", (key, secrets.token_hex(32)))
            # clip links made before clips were cut on the server: cut them too (too long ones can't be)
            self._db.execute(
                "INSERT OR IGNORE INTO share_clips (link_id, state, error, updated_at) "
                "SELECT id, CASE WHEN clip_end - clip_start > ? THEN 'failed' ELSE 'preparing' END, "
                "CASE WHEN clip_end - clip_start > ? THEN ? END, ? FROM share_links WHERE clip_start IS NOT NULL "
                "AND clip_end IS NOT NULL AND show_recording = 1 AND revoked_at IS NULL",
                (MAX_CLIP_LENGTH_S, MAX_CLIP_LENGTH_S, TOO_LONG_TO_CUT, datetime.now(timezone.utc).isoformat()))
        meta = dict(self._rows("SELECT key, value FROM share_meta"))
        self._salt, self._cookie_key = meta["ip_salt"], meta["cookie_key"].encode("ascii")

    def unlock_value(self, link: Link) -> str:
        """The cookie value that proves this browser gave the link's password (valid until the link expires)."""
        return hmac.new(self._cookie_key, f"{link.id}|{link.expires_at}".encode("utf-8"), hashlib.sha256).hexdigest()

    def unlocked(self, link: Link, cookie: str) -> bool:
        return not link.has_password or hmac.compare_digest(cookie or "", self.unlock_value(link))

    def _rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def _write(self, sql: str, params: tuple = ()) -> int:
        with self._lock, self._db:
            return self._db.execute(sql, params).lastrowid

    # ---- grants to colleagues -------------------------------------------------------------------
    def grant(self, meeting_id: int, *, user_id: int, owner_id: int, granted_by: int, now: datetime) -> None:
        self._write("INSERT OR IGNORE INTO share_grants VALUES (?, ?, ?, ?, ?)",
                    (int(meeting_id), int(user_id), int(owner_id), int(granted_by), now.isoformat()))

    def revoke_grant(self, meeting_id: int, user_id: int) -> None:
        self._write("DELETE FROM share_grants WHERE meeting_id = ? AND user_id = ?", (int(meeting_id), int(user_id)))

    def granted(self, meeting_id: int, user_id: int) -> bool:
        return bool(self._rows("SELECT 1 FROM share_grants WHERE meeting_id = ? AND user_id = ?",
                               (int(meeting_id), int(user_id))))

    def grants_for(self, meeting_id: int) -> list[dict]:
        rows = self._rows("SELECT user_id, granted_by, granted_at FROM share_grants WHERE meeting_id = ? ORDER BY granted_at",
                          (int(meeting_id),))
        return [{"user_id": u, "granted_by": by, "granted_at": at} for u, by, at in rows]

    def meetings_for(self, user_id: int) -> list[int]:
        return [r[0] for r in self._rows("SELECT meeting_id FROM share_grants WHERE user_id = ? ORDER BY meeting_id",
                                         (int(user_id),))]

    # ---- links ----------------------------------------------------------------------------------
    def create_link(self, meeting_id: int, *, owner_id: int, created_by: int, options: LinkOptions,
                    now: datetime) -> tuple[str, Link]:
        """A new link: (the token, shown once; the stored link)."""
        if options.days not in EXPIRY_DAYS:
            raise ShareError("Choose how long the link works: 1, 7, 30 or 90 days.")
        if options.password and len(options.password) < MIN_PASSWORD:
            raise ShareError(f"A link password needs at least {MIN_PASSWORD} characters.")
        start, end = _clip(options)
        token = secrets.token_urlsafe(32)
        with self._lock, self._db:
            link_id = self._db.execute(
                "INSERT INTO share_links (token_hash, meeting_id, owner_id, created_by, created_at, expires_at, "
                "password_hash, show_recording, allow_download, restrict_to, clip_start, clip_end) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (_hash_token(token), int(meeting_id), int(owner_id), int(created_by), now.isoformat(),
                 (now + timedelta(days=options.days)).isoformat(),
                 _hasher.hash(options.password) if options.password else None, int(options.show_recording),
                 int(options.allow_download), "\n".join(options.restrict_to), start, end)).lastrowid
            if start is not None and options.show_recording:      # its recording is cut before it plays
                self._db.execute("INSERT INTO share_clips (link_id, state, updated_at) VALUES (?, 'preparing', ?)",
                                 (link_id, now.isoformat()))
        return token, self._link(link_id)

    _COLUMNS = ("id, meeting_id, owner_id, created_by, created_at, expires_at, revoked_at, password_hash, show_recording, "
                "allow_download, restrict_to, clip_start, clip_end, uses, last_opened_at, state, kind, error")

    @staticmethod
    def _from_row(row: tuple) -> Link:
        (link_id, meeting_id, owner_id, created_by, created_at, expires_at, revoked_at, password_hash, show, download,
         restrict, start, end, uses, last, clip_state, clip_kind, clip_error) = row
        return Link(link_id, meeting_id, owner_id, created_by, created_at, expires_at, revoked_at, bool(password_hash),
                    bool(show), bool(download), tuple(x for x in (restrict or "").split("\n") if x), start, end, uses,
                    last, password_hash or "", clip_state or "", clip_kind or "", clip_error or "")

    def _link(self, link_id: int) -> Link:
        return self._from_row(self._rows(f"SELECT {self._COLUMNS} FROM {_FROM} WHERE id = ?", (int(link_id),))[0])

    def link_by_id(self, link_id: int) -> Link | None:
        rows = self._rows(f"SELECT {self._COLUMNS} FROM {_FROM} WHERE id = ?", (int(link_id),))
        return self._from_row(rows[0]) if rows else None

    def find(self, token: str, now: datetime) -> Link | None:
        """The live link for this token: None when unknown, expired or revoked."""
        if not token or len(token) > 200:
            return None
        wanted = _hash_token(token)
        rows = self._rows(f"SELECT {self._COLUMNS}, token_hash FROM {_FROM} WHERE token_hash = ?", (wanted,))
        if not rows or not hmac.compare_digest(rows[0][-1], wanted):
            return None
        link = self._from_row(rows[0][:-1])
        return link if link.status(now) == "active" else None

    def links_for(self, meeting_id: int) -> list[Link]:
        rows = self._rows(f"SELECT {self._COLUMNS} FROM {_FROM} WHERE meeting_id = ? ORDER BY id DESC", (int(meeting_id),))
        return [self._from_row(r) for r in rows]

    def revoke_link(self, link_id: int, *, meeting_id: int, now: datetime) -> bool:
        """Turn a link off (its clip file goes with it)."""
        with self._lock, self._db:
            done = self._db.execute("UPDATE share_links SET revoked_at = ? WHERE id = ? AND meeting_id = ? "
                                    "AND revoked_at IS NULL", (now.isoformat(), int(link_id), int(meeting_id)))
        if done.rowcount == 1:
            self.drop_clip_files([link_id])
        return done.rowcount == 1

    # ---- clip files -----------------------------------------------------------------------------
    def clip_path(self, link_id: int) -> Path:
        """Where a clip link's own cut of the recording lives once it is ready."""
        return self.clips_dir / f"{int(link_id)}.webm"

    def set_clip(self, link_id: int, state: str, *, kind: str = "", error: str = "", now: datetime) -> bool:
        """Record a clip's state; returns whether it changed. A clip becomes ready only while it is still being cut,
        never once its cut was ended (its recording deleted)."""
        if state not in CLIP_STATES:
            raise ValueError(f"unknown clip state {state!r}")
        still_cutting = " AND state = 'preparing'" if state == "ready" else ""
        with self._lock, self._db:
            done = self._db.execute(f"UPDATE share_clips SET state = ?, kind = ?, error = ?, updated_at = ? "
                                    f"WHERE link_id = ?{still_cutting}",
                                    (state, kind or None, error[:300] or None, now.isoformat(), int(link_id)))
        return done.rowcount == 1

    def preparing_clips(self) -> list[Link]:
        rows = self._rows(f"SELECT {self._COLUMNS} FROM {_FROM} WHERE state = 'preparing' ORDER BY id")
        return [self._from_row(r) for r in rows]

    def kept_clips(self, now: datetime) -> set[int]:
        """Ids of the links whose clip file may stay: live links with a clip that is ready or being cut."""
        rows = self._rows(f"SELECT {self._COLUMNS} FROM {_FROM} WHERE state IN ('preparing', 'ready') "
                          "AND revoked_at IS NULL")
        return {link.id for link in map(self._from_row, rows) if link.status(now) == "active"}

    def drop_clip_files(self, link_ids) -> None:
        """Delete these links' clip files, finished or partial. A file that can't go yet (Windows keeps an
        open file) is left for the next sweep."""
        if not self.clips_dir.is_dir():
            return
        for link_id in link_ids:
            for path in self.clips_dir.glob(f"{int(link_id)}.*"):
                try:
                    path.unlink(missing_ok=True)
                except OSError as error:
                    log.warning("Couldn't delete clip file %s yet: %s", path.name, error)

    def drop_meeting_clips(self, meeting_id: int, reason: str, now: datetime) -> list[int]:
        """The meeting's recording is deleted: its clip links' cuts stop playing, with `reason` for their owners, a cut
        under way stops, and the clip files go. The links stay on for the transcript part. Returns the links ended."""
        with self._lock, self._db:
            link_ids = [r[0] for r in self._db.execute("SELECT id FROM share_links WHERE meeting_id = ?",
                                                       (int(meeting_id),)).fetchall()]
            ended = [r[0] for r in self._db.execute(
                "SELECT link_id FROM share_clips WHERE state IN ('preparing', 'ready') AND link_id IN "
                "(SELECT id FROM share_links WHERE meeting_id = ?)", (int(meeting_id),)).fetchall()]
            self._db.executemany("UPDATE share_clips SET state = 'failed', kind = NULL, error = ?, updated_at = ? "
                                 "WHERE link_id = ?", [(reason[:300], now.isoformat(), i) for i in ended])
        self.drop_clip_files(link_ids)
        return ended

    @staticmethod
    def check_password(link: Link, password: str) -> bool:
        if not link.password_hash:
            return True
        try:
            return _hasher.verify(link.password_hash, password or "")
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False

    def opened(self, link: Link, address: str, *, viewer_user_id: int | None, now: datetime) -> None:
        ip_hash = hashlib.sha256(f"{self._salt}:{address}".encode("utf-8")).hexdigest()[:32]
        with self._lock, self._db:
            self._db.execute("INSERT INTO share_opens (link_id, opened_at, ip_hash, viewer_user_id) VALUES (?, ?, ?, ?)",
                             (link.id, now.isoformat(), ip_hash, viewer_user_id))
            self._db.execute("UPDATE share_links SET uses = uses + 1, last_opened_at = ? WHERE id = ?",
                             (now.isoformat(), link.id))

    def forget_meeting(self, meeting_id: int) -> None:
        """A deleted meeting takes its grants, links, their open log and their clip files with it."""
        with self._lock, self._db:
            link_ids = [r[0] for r in self._db.execute("SELECT id FROM share_links WHERE meeting_id = ?",
                                                       (int(meeting_id),)).fetchall()]
            self._db.execute("DELETE FROM share_opens WHERE link_id IN (SELECT id FROM share_links WHERE meeting_id = ?)",
                             (int(meeting_id),))
            self._db.execute("DELETE FROM share_clips WHERE link_id IN (SELECT id FROM share_links WHERE meeting_id = ?)",
                             (int(meeting_id),))
            self._db.execute("DELETE FROM share_links WHERE meeting_id = ?", (int(meeting_id),))
            self._db.execute("DELETE FROM share_grants WHERE meeting_id = ?", (int(meeting_id),))
        self.drop_clip_files(link_ids)
