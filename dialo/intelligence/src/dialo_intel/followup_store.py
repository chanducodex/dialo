"""Each person's follow-up email template: the tone, opening, sign-off and must-haves Claude writes their
customer follow-up drafts in. Keyed by the engine account, because that is what a meeting knows.

Beside it: which action items people ticked off, and which meetings' customer follow-ups the rep marked as sent
(or dismissed)."""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from dialo_intel.db import connect
from dialo_intel.engine_client import parse_time

TONES = {"warm": "Warm and friendly", "formal": "Formal", "brief": "Brief and to the point",
         "consultative": "Consultative (lead with their goals)"}
MAX_GREETING, MAX_SIGN_OFF, MAX_EXTRA, MAX_URL = 80, 300, 500, 300
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
SCHEMA = """
CREATE TABLE IF NOT EXISTS followup_styles (
    engine_user_id INTEGER PRIMARY KEY, tone TEXT NOT NULL, greeting TEXT NOT NULL, sign_off TEXT NOT NULL,
    next_steps INTEGER NOT NULL, calendar_url TEXT NOT NULL, extra TEXT NOT NULL, updated_at TEXT NOT NULL);
"""
# Action items a person has ticked off, shared by everyone who can see the account (the key names the meeting and the task)
DONE_SCHEMA = """
CREATE TABLE IF NOT EXISTS action_items_done (
    item_key TEXT PRIMARY KEY, done_by INTEGER NOT NULL, done_at TEXT NOT NULL);
"""
# The rep's word on a meeting's customer follow-up: they sent it from their own mail app, or don't need to. Dialo
# never sends it itself; Home stops nudging about a follow-up with either mark.
SENT, DISMISSED = "sent", "dismissed"
SENT_SCHEMA = """
CREATE TABLE IF NOT EXISTS followups_sent (
    meeting_id INTEGER PRIMARY KEY, state TEXT NOT NULL, user_id INTEGER NOT NULL, marked_at TEXT NOT NULL);
"""


class StyleError(ValueError):
    """A template that can't be saved; the message says what to fix."""


@dataclass(frozen=True)
class FollowUpMark:
    state: str                     # SENT or DISMISSED
    user_id: int
    at: datetime | None


@dataclass(frozen=True)
class FollowUpStyle:
    tone: str = "warm"
    greeting: str = ""
    sign_off: str = ""
    next_steps: bool = True
    calendar_url: str = ""
    extra: str = ""


def _text(value: str, limit: int, what: str) -> str:
    text = CONTROL.sub("", str(value or "")).strip()
    if len(text) > limit:
        raise StyleError(f"Keep the {what} under {limit} characters.")
    return text


def clean_style(form: dict) -> FollowUpStyle:
    tone = str(form.get("tone") or "warm")
    if tone not in TONES:
        raise StyleError("Choose a tone.")
    url = _text(form.get("calendar_url"), MAX_URL, "calendar link")
    if url and not re.fullmatch(r"https://[^\s<>\"']+", url):
        raise StyleError("The calendar link must be an https link, like your Bookings or Calendly page.")
    return FollowUpStyle(tone=tone, greeting=_text(form.get("greeting"), MAX_GREETING, "opening"),
                         sign_off=_text(form.get("sign_off"), MAX_SIGN_OFF, "sign-off"),
                         next_steps=str(form.get("next_steps") or "") == "on", calendar_url=url,
                         extra=_text(form.get("extra"), MAX_EXTRA, "extra instructions"))


def style_prompt(style: FollowUpStyle | None) -> str:
    """The rep's template, as instructions for the follow_up_email (their own words, so their link may go in)."""
    if style is None:
        return ""
    lines = ["", "", "follow_up_email: write it in the Atlas rep's own template:", f"- Tone: {TONES[style.tone]}."]
    if style.greeting:
        lines.append(f"- Open with: {style.greeting}")
    if style.next_steps:
        lines.append("- Always list the agreed next steps, with owners and dates.")
    if style.calendar_url:
        lines.append(f"- Include the rep's own booking link to set up the next meeting: {style.calendar_url}")
    if style.sign_off:
        lines.append(f"- End with exactly this sign-off: {style.sign_off}")
    if style.extra:
        lines.append(f"- Also: {style.extra}")
    return "\n".join(lines)


class FollowUpStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = connect(path)
        with self._lock, self._db:
            self._db.executescript(SCHEMA + DONE_SCHEMA + SENT_SCHEMA)

    def get(self, engine_user_id: int | None) -> FollowUpStyle | None:
        if engine_user_id is None:
            return None
        with self._lock:
            row = self._db.execute("SELECT tone, greeting, sign_off, next_steps, calendar_url, extra FROM "
                                   "followup_styles WHERE engine_user_id = ?", (int(engine_user_id),)).fetchone()
        if row is None:
            return None
        tone, greeting, sign_off, next_steps, url, extra = row
        return FollowUpStyle(tone, greeting, sign_off, bool(next_steps), url, extra)

    def save(self, engine_user_id: int, style: FollowUpStyle) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT OR REPLACE INTO followup_styles VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                             (int(engine_user_id), style.tone, style.greeting, style.sign_off, int(style.next_steps),
                              style.calendar_url, style.extra, datetime.now(timezone.utc).isoformat()))

    def clear(self, engine_user_id: int) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM followup_styles WHERE engine_user_id = ?", (int(engine_user_id),))

    def done_keys(self, keys) -> frozenset[str]:
        """Which of these action items are done."""
        asked = list(dict.fromkeys(str(k) for k in keys))
        if not asked:
            return frozenset()
        with self._lock:
            rows = self._db.execute(f"SELECT item_key FROM action_items_done WHERE item_key IN "
                                    f"({','.join('?' * len(asked))})", asked).fetchall()
        return frozenset(r[0] for r in rows)

    def set_done(self, item_key: str, engine_user_id: int, done: bool) -> None:
        with self._lock, self._db:
            if done:
                self._db.execute("INSERT OR REPLACE INTO action_items_done VALUES (?, ?, ?)",
                                 (str(item_key), int(engine_user_id), datetime.now(timezone.utc).isoformat()))
            else:
                self._db.execute("DELETE FROM action_items_done WHERE item_key = ?", (str(item_key),))

    # ---- the customer follow-up: sent from the rep's own mail app, or dismissed ----------------------------------
    def mark_follow_up(self, meeting_id: int, state: str, user_id: int) -> None:
        if state not in (SENT, DISMISSED):
            raise ValueError(f"unknown follow-up state {state!r}")
        with self._lock, self._db:
            self._db.execute("INSERT OR REPLACE INTO followups_sent VALUES (?, ?, ?, ?)",
                             (int(meeting_id), state, int(user_id), datetime.now(timezone.utc).isoformat()))

    def clear_follow_up(self, meeting_id: int) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM followups_sent WHERE meeting_id = ?", (int(meeting_id),))

    def follow_up_mark(self, meeting_id: int) -> FollowUpMark | None:
        with self._lock:
            row = self._db.execute("SELECT state, user_id, marked_at FROM followups_sent WHERE meeting_id = ?",
                                   (int(meeting_id),)).fetchone()
        return FollowUpMark(row[0], int(row[1]), parse_time(row[2])) if row else None

    def settled_follow_ups(self, meeting_ids) -> frozenset[int]:
        """Which of these meetings' follow-ups were marked sent or dismissed."""
        asked = sorted({int(i) for i in meeting_ids if i is not None})
        if not asked:
            return frozenset()
        with self._lock:
            rows = self._db.execute(f"SELECT meeting_id FROM followups_sent WHERE meeting_id IN "
                                    f"({','.join('?' * len(asked))})", asked).fetchall()
        return frozenset(int(r[0]) for r in rows)

    def forget_meeting(self, meeting_id: int) -> None:
        """A deleted meeting's follow-up mark goes with it."""
        self.clear_follow_up(meeting_id)
