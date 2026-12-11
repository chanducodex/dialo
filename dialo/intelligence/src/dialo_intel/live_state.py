"""A live meeting page's state in one short token, so the page can ask "has anything changed?" without the whole page.

While the real-time transcript streams, the page compares this token with the one it was drawn with and fetches
itself again only when they differ: the notetaker's state changed, an analysis started, finished or failed, the live
notes were updated, or a minute passed (time left, and the side panels). Pure."""
from __future__ import annotations

import hashlib
from datetime import datetime


def signature(status: str, busy: bool, failed: bool, analyzed_at, notes, now: datetime) -> str:
    """`notes`: the meeting's `LiveState` (or None)."""
    analysed = str(int(analyzed_at.timestamp())) if isinstance(analyzed_at, datetime) else ""
    parts = [(status or "").lower(), "busy" if busy else "", "failed" if failed else "", analysed,
             f"{notes.status}:{notes.passes}:{notes.updated_at}:{bool(notes.error)}" if notes is not None else "",
             str(int(now.timestamp() // 60))]
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:16]
