"""What other stores keep about a meeting, for deleting it completely (by hand or by the retention run).

Most stores forget a meeting themselves (web_meeting_tools.meeting_forgetters and service.forget_listeners). These
are the traces kept by stores that are keyed by something else:
  chats              a chat about the meeting, and Dialo AI answers that cite it
  email log          the subjects of emails and Teams posts about it (recap, customer draft, prep, recording notices,
                     Teams recaps, lobby alerts, admins' test sends, mentions in its comments); the send claims stay,
                     so nothing is sent again
  planner            the decisions on its calendar occurrence, with the meeting's title, and people's switches for it
  retention          what the retention run already deleted of it
  follow-ups         its action items people ticked off (keyed by a hash of the meeting and the task)
  week stories       the week's story written from it: rewritten the next time someone opens it
The first four are found by the meeting's id (`forget`); mention emails need its comments and the last two need its
notes, so `forget_first` runs before the comments and notes are deleted. Like the audit log, the recording notices guests were sent and their objections stay
(consent.py): they are the record of what each guest was told and asked, and hold no title.
"""
from __future__ import annotations

import threading
from datetime import datetime, timezone
from pathlib import Path

from dialo_intel.accounts_view import MeetingFact, action_key
from dialo_intel.db import connect, table_exists
from dialo_intel.models import StoredAnalysis

DELETED_SUBJECT = "(meeting deleted)"
EMAIL_KEYS = ("recap:{id}", "customer:{id}")                    # exact keys
EMAIL_PREFIXES = ("prep:{id}:", "disclose:{id}:", "teams:recap:{id}:")   # keys of each occurrence or channel
EMAIL_PREFIXES += ("tracker:{id}:",)                                # tracker alerts, one per person (tracker_alerts)
EMAIL_PREFIXES += ("lobby:{id}:",)                                  # "your notetaker is waiting" (live_watch)
EMAIL_PREFIXES += tuple(f"test:{p}" for p in ("recap:{id}:", "customer:{id}:", "prep:{id}:"))   # admins' test sends
MENTION_PREFIX = "mention:{comment}:"                               # mention emails, keyed by the comment
CITES = ("EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(links) THEN links ELSE '{}' END) WHERE value = ?) "
         "OR EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(citations) THEN citations ELSE '[]' END) "
         "WHERE json_extract(value, '$.meeting_id') = ?)")


class MeetingTraces:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = connect(path)

    _OPEN: dict[str, "MeetingTraces"] = {}
    _OPEN_LOCK = threading.Lock()

    @classmethod
    def at(cls, data_dir: Path) -> "MeetingTraces":
        """One per database file for the process (each delete and each retention run uses it)."""
        key = str((Path(data_dir) / "dialo.db").resolve())
        with cls._OPEN_LOCK:
            if key not in cls._OPEN:
                cls._OPEN[key] = cls(Path(data_dir) / "dialo.db")
            return cls._OPEN[key]

    def _has(self, table: str) -> bool:
        return table_exists(self._db, table)

    def forget(self, meeting_id: int) -> None:
        """Every trace found by the meeting's id. A store that was never opened has no table, and nothing to forget."""
        mid = int(meeting_id)
        with self._lock, self._db:
            if self._has("chats"):
                self._forget_chats(mid)
            if self._has("email_log"):
                self._scrub_emails(mid)
            for table in ("recording_decisions", "meeting_switches"):
                if self._has(table):
                    self._db.execute(f"DELETE FROM {table} WHERE row_id = ? AND at <= ?", (mid, _now_stamp()))
            if self._has("retention_done"):
                self._db.execute("DELETE FROM retention_done WHERE meeting_id = ?", (mid,))

    def _forget_chats(self, mid: int) -> None:
        about = "SELECT id FROM chats WHERE json_valid(context) AND json_extract(context, '$.meeting') = ?"
        for table in ("chat_messages", "chat_attachments"):
            if self._has(table):
                self._db.execute(f"DELETE FROM {table} WHERE chat_id IN ({about})", (mid,))
        self._db.execute(f"DELETE FROM chats WHERE id IN ({about})", (mid,))
        if self._has("chat_messages"):
            self._db.execute(f"DELETE FROM chat_messages WHERE {CITES}", (mid, mid))

    def _scrub_emails(self, mid: int, comments: tuple[int, ...] = ()) -> None:
        exact = [k.format(id=mid) for k in EMAIL_KEYS]
        like = ([p.format(id=mid) + "%" for p in EMAIL_PREFIXES]
                + [MENTION_PREFIX.format(comment=c) + "%" for c in comments])
        where = " OR ".join(["key = ?"] * len(exact) + ["key LIKE ?"] * len(like))
        for table in ("email_log", "email_sends"):
            if self._has(table):
                self._db.execute(f"UPDATE {table} SET subject = ? WHERE {where}", (DELETED_SUBJECT, *exact, *like))

    def forget_first(self, meeting_id: int, stored: StoredAnalysis | None) -> None:
        """What has to go while the meeting's other rows are still there: emails about its comments (found through the
        comments), and the traces made from its notes."""
        with self._lock, self._db:
            if self._has("meeting_comments") and self._has("email_log"):
                comments = tuple(r[0] for r in self._db.execute("SELECT id FROM meeting_comments WHERE meeting_id = ?",
                                                                (int(meeting_id),)))
                if comments:
                    self._scrub_emails(int(meeting_id), comments)
        self.forget_analysis(stored)

    def forget_analysis(self, stored: StoredAnalysis | None) -> None:
        """The traces made from the meeting's notes: its ticked action items, and week stories written since it."""
        if stored is None:
            return
        keys = [action_key(MeetingFact(stored=stored, row=None), item) for item in stored.analysis.action_items]
        started = stored.meeting.started_at or stored.meeting.ended_at
        with self._lock, self._db:
            if keys and self._has("action_items_done"):
                self._db.execute(f"DELETE FROM action_items_done WHERE item_key IN ({', '.join('?' * len(keys))})",
                                 tuple(keys))
            if self._has("week_stories"):
                self._db.execute("DELETE FROM week_stories WHERE made_at >= ?",
                                 (started.isoformat() if started else "",))


def _now_stamp() -> str:
    return datetime.now(timezone.utc).isoformat()
