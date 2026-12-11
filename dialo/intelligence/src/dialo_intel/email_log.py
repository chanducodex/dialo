"""Which emails Dialo sent, the admin's automatic-sending settings, and each person's email preferences.

A send is claimed in the database before Microsoft is called (`reserve`), so two passes, two threads or two
Dialo processes can never send the same email twice. A claim left in "sending" (a crash, or a timeout after
Microsoft may have taken the email) is never retried by itself: the Emails page shows it as unknown and an
admin can retry it. Failures are retried after 5 minutes, 30 minutes and 2 hours, then given up.
One automatic sender runs at a time across processes (`acquire_lease`).
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dialo_intel.db import connect

SCHEMA = """
CREATE TABLE IF NOT EXISTS email_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, key TEXT NOT NULL, recipients TEXT NOT NULL,
    subject TEXT NOT NULL, sent_by TEXT NOT NULL, sent_at TEXT NOT NULL, ok INTEGER NOT NULL, error TEXT);
CREATE TABLE IF NOT EXISTS email_sends (
    key TEXT PRIMARY KEY, kind TEXT NOT NULL, recipients TEXT NOT NULL, subject TEXT NOT NULL, sent_by TEXT NOT NULL,
    status TEXT NOT NULL, attempts INTEGER NOT NULL, error TEXT, next_try_at TEXT, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS email_lease (name TEXT PRIMARY KEY, owner TEXT NOT NULL, expires_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS email_settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS email_prefs (user_id INTEGER PRIMARY KEY, recaps INTEGER NOT NULL, weekly INTEGER NOT NULL);
"""
DEFAULTS = {"auto_recaps": False, "recap_audience": "rep", "auto_weekly": False, "auto_prep": False,
            "prep_hours": 24, "prep_half_hour": False}
PREP_HOURS = (2, 4, 12, 24, 48)
AUDIENCES = {"rep": "The rep who recorded it",
             "attendees": "The rep and colleagues with Dialo accounts who were invited"}
BACKOFF = (timedelta(minutes=5), timedelta(minutes=30), timedelta(hours=2))
STALE_SENDING = timedelta(minutes=2)         # longer than any send takes: the outcome is unknown
INTERRUPTED = ("Dialo stopped while sending this email: it may or may not have gone. "
               "Check the mailbox before sending it again.")
REFUSALS = {"sent": "That email was already sent.", "sending": "That email may already have gone: check the mailbox.",
            "waiting": "That email failed and will be tried again later.", "gave up": "Dialo gave up on that email."}


def _now(now: datetime | None = None) -> datetime:
    return now or datetime.now(timezone.utc)


class EmailLog:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = connect(path)
        with self._lock, self._db:
            self._db.executescript(SCHEMA)
            columns = {c[1] for c in self._db.execute("PRAGMA table_info(email_prefs)")}
            if "prep" not in columns:
                self._db.execute("ALTER TABLE email_prefs ADD COLUMN prep INTEGER NOT NULL DEFAULT 1")

    def _rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def _write(self, sql: str, params: tuple = ()) -> int:
        with self._lock, self._db:
            return self._db.execute(sql, params).rowcount

    # ---- one send at a time per email -------------------------------------------------------------
    def reserve(self, key: str, kind: str, recipients, subject: str, sent_by: str, now: datetime | None = None,
                manual: bool = False) -> str | None:
        """Claim this email for sending. None means go ahead; otherwise why not ('sent', 'sending',
        'waiting', 'gave up'). An admin's manual retry may take over an unknown or given-up email."""
        at = _now(now).isoformat()
        values = (json.dumps(list(recipients)), subject[:250], sent_by, at)
        try:
            self._write("INSERT INTO email_sends VALUES (?, ?, ?, ?, ?, 'sending', 1, '', NULL, ?)",
                        (key, kind, *values))
            return None
        except sqlite3.IntegrityError:
            pass
        retry = ("status IN ('sending', 'failed', 'gave_up')" if manual
                 else "status = 'failed' AND next_try_at <= ?")
        params = (*values, key) if manual else (*values, key, at)
        claimed = self._write("UPDATE email_sends SET recipients = ?, subject = ?, sent_by = ?, updated_at = ?, "
                              "error = '', status = 'sending', attempts = attempts + 1 "
                              f"WHERE key = ? AND {retry}", params)
        if claimed:
            return None
        state = self.send_state(key) or {}
        return {"sent": "sent", "sending": "sending", "failed": "waiting"}.get(state.get("status"), "gave up")

    def finish(self, key: str, ok: bool, error: str = "", now: datetime | None = None,
               uncertain: bool = False) -> None:
        """Record how a claimed send ended (and keep the history the Emails page shows)."""
        state = self.send_state(key)
        if state is None:
            return
        at = _now(now)
        if ok:
            status, retry_at = "sent", None
        elif uncertain:
            status, retry_at = "sending", None          # unknown: never retried by itself
        elif state["attempts"] <= len(BACKOFF):
            status, retry_at = "failed", (at + BACKOFF[state["attempts"] - 1]).isoformat()
        else:
            status, retry_at = "gave_up", None
        self._write("UPDATE email_sends SET status = ?, error = ?, next_try_at = ?, updated_at = ? WHERE key = ?",
                    (status, (error or "")[:300], retry_at, at.isoformat(), key))
        self.record(state["kind"], key, state["to"], state["subject"], state["sent_by"], ok=ok, error=error)

    def send_state(self, key: str) -> dict | None:
        found = self._rows("SELECT kind, recipients, subject, sent_by, status, attempts, error, next_try_at, "
                           "updated_at FROM email_sends WHERE key = ?", (key,))
        if not found:
            return None
        kind, to, subject, sent_by, status, attempts, error, retry_at, updated = found[0]
        return {"key": key, "kind": kind, "to": json.loads(to), "subject": subject, "sent_by": sent_by,
                "status": status, "attempts": attempts, "error": error or "", "next_try_at": retry_at,
                "updated_at": updated}

    def already_sent(self, key: str) -> bool:
        return bool(self._rows("SELECT 1 FROM email_sends WHERE key = ? AND status = 'sent'", (key,)))

    def unsettled(self, now: datetime | None = None) -> list[dict]:
        """Emails an admin should look at: unknown outcome, waiting to retry, or given up."""
        stale = (_now(now) - STALE_SENDING).isoformat()
        keys = self._rows("SELECT key FROM email_sends WHERE status IN ('failed', 'gave_up') "
                          "OR (status = 'sending' AND updated_at < ?) ORDER BY updated_at DESC LIMIT 50", (stale,))
        return [self.send_state(k) for (k,) in keys]

    def mark_interrupted(self) -> int:
        """At startup: claims a stopped Dialo left in "sending" with no outcome get the reason. They stay unknown
        (the email may have gone), so an admin decides on Emails; returns how many."""
        return self._write("UPDATE email_sends SET error = ? "
                           "WHERE status = 'sending' AND (error IS NULL OR error = '')", (INTERRUPTED,))

    # ---- one automatic sender across processes ------------------------------------------------------
    def acquire_lease(self, owner: str, ttl: timedelta, now: datetime | None = None) -> bool:
        at = _now(now)
        self._write("INSERT OR IGNORE INTO email_lease VALUES ('sender', ?, ?)", (owner, (at + ttl).isoformat()))
        return bool(self._write("UPDATE email_lease SET owner = ?, expires_at = ? WHERE name = 'sender' "
                                "AND (owner = ? OR expires_at < ?)",
                                (owner, (at + ttl).isoformat(), owner, at.isoformat())))

    def release_lease(self, owner: str) -> None:
        self._write("DELETE FROM email_lease WHERE name = 'sender' AND owner = ?", (owner,))

    # ---- history ------------------------------------------------------------------------------
    def record(self, kind: str, key: str, recipients, subject: str, sent_by: str, ok: bool, error: str = "") -> None:
        self._write("INSERT INTO email_log (kind, key, recipients, subject, sent_by, sent_at, ok, error) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (kind, key, json.dumps(list(recipients)), subject[:250], sent_by,
                     datetime.now(timezone.utc).isoformat(), int(ok), (error or "")[:300]))

    def entries(self, email: str | None = None, limit: int = 50) -> list[dict]:
        """Newest first; with `email`, only what was sent to or by that person."""
        found = self._rows("SELECT kind, key, recipients, subject, sent_by, sent_at, ok, error FROM email_log "
                           "ORDER BY id DESC LIMIT ?", (500,))
        out = []
        for kind, key, recipients, subject, sent_by, sent_at, ok, error in found:
            to = json.loads(recipients)
            if email is not None and email.lower() not in [t.lower() for t in to] and sent_by.lower() != email.lower():
                continue
            out.append({"kind": kind, "key": key, "to": to, "subject": subject, "sent_by": sent_by,
                        "sent_at": sent_at, "ok": bool(ok), "error": error or ""})
        return out[:limit]

    # ---- the admin's settings ------------------------------------------------------------------
    def settings(self) -> dict:
        stored = dict(self._rows("SELECT name, value FROM email_settings"))
        hours = int(stored.get("prep_hours", DEFAULTS["prep_hours"]))
        return {"auto_recaps": stored.get("auto_recaps", "0") == "1",
                "recap_audience": stored.get("recap_audience", DEFAULTS["recap_audience"]),
                "auto_weekly": stored.get("auto_weekly", "0") == "1",
                "auto_prep": stored.get("auto_prep", "0") == "1",
                "prep_hours": hours if hours in PREP_HOURS else DEFAULTS["prep_hours"],
                "prep_half_hour": stored.get("prep_half_hour", "0") == "1"}

    def save_settings(self, *, auto_recaps: bool, recap_audience: str, auto_weekly: bool, auto_prep: bool = False,
                      prep_hours: int = 24, prep_half_hour: bool = False) -> None:
        if recap_audience not in AUDIENCES:
            raise ValueError("Unknown recap audience.")
        if prep_hours not in PREP_HOURS:
            raise ValueError("Unknown prep lead time.")
        values = {"auto_recaps": "1" if auto_recaps else "0", "recap_audience": recap_audience,
                  "auto_weekly": "1" if auto_weekly else "0", "auto_prep": "1" if auto_prep else "0",
                  "prep_hours": str(prep_hours), "prep_half_hour": "1" if prep_half_hour else "0"}
        with self._lock, self._db:
            self._db.executemany("INSERT OR REPLACE INTO email_settings VALUES (?, ?)", list(values.items()))

    # ---- each person's preferences ---------------------------------------------------------------
    def preferences(self, user_id: int) -> dict:
        found = self._rows("SELECT recaps, weekly, prep FROM email_prefs WHERE user_id = ?", (user_id,))
        if not found:
            return {"recaps": True, "weekly": True, "prep": True}
        return {"recaps": bool(found[0][0]), "weekly": bool(found[0][1]), "prep": bool(found[0][2])}

    def save_preferences(self, user_id: int, *, recaps: bool, weekly: bool, prep: bool = True) -> None:
        self._write("INSERT OR REPLACE INTO email_prefs (user_id, recaps, weekly, prep) VALUES (?, ?, ?, ?)",
                    (user_id, int(recaps), int(weekly), int(prep)))
