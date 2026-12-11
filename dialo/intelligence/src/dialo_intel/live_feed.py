"""Real-time transcript for a live meeting.

Dialo's server subscribes to the meeting engine's live feed (its /ws WebSocket) for one meeting and relays what the
browser needs as server-sent events: transcript segments (drafts, then confirmed text), withdrawn drafts, and status
changes. The engine key never leaves the server, and frames about any other meeting are dropped (the engine's socket
also carries the account's other meetings' status)."""
from __future__ import annotations

import json
import threading

from dialo_intel.segment_time import offset_seconds
from dialo_intel.transcript import UNKNOWN

MAX_TEXT = 4_000
MAX_SPEAKER = 120
MAX_ID = 200
TERMINAL = frozenset({"completed", "failed"})
QUIET = frozenset({"subscribed", "unsubscribed", "pong"})


def _meeting_of(frame: dict) -> int | None:
    meeting = frame.get("meeting")
    for value in (frame.get("meeting_id"), meeting.get("id") if isinstance(meeting, dict) else None):
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return None


def segment(raw, meeting_start: float | None = None) -> dict | None:
    """One engine segment, bounded and in the shape the page uses; None when it says nothing. Start times are
    seconds from the meeting's start (clock time is converted with `meeting_start`, see segment_time), turned into
    ms exactly like the server-rendered transcript (int(seconds * 1000)), so the page can tell them apart."""
    if not isinstance(raw, dict):
        return None
    text = str(raw.get("text") or "").strip()
    if not text:
        return None
    start_ms = int(offset_seconds(raw.get("start"), meeting_start) * 1000)
    speaker = str(raw.get("speaker") or "").strip()[:MAX_SPEAKER] or UNKNOWN
    sid = str(raw.get("segment_id") or "").strip()[:MAX_ID] or f"{speaker}@{start_ms}"[:MAX_ID]
    return {"id": sid, "speaker": speaker, "text": text[:MAX_TEXT], "start_ms": start_ms,
            "completed": raw.get("completed") is not False}


def events(raw: str | bytes, meeting_id: int, meeting_start: float | None = None) -> list[tuple[str, dict]]:
    """The events one engine frame means for this meeting's page. `meeting_start` (epoch seconds) times live
    segments that carry clock time."""
    try:
        frame = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(frame, dict):
        return []
    kind = frame.get("type")
    if kind == "error":                                   # the details can name internals: pass the code only
        return [("unavailable", {"reason": str(frame.get("error") or "error")[:80]})]
    if kind in QUIET or _meeting_of(frame) != meeting_id:
        return []
    if kind == "transcript_retract":
        raw_ids = frame.get("segment_ids")
        if not isinstance(raw_ids, list):
            return []
        ids = [str(i)[:MAX_ID] for i in raw_ids if i]
        return [("retract", {"ids": ids})] if ids else []
    if kind == "meeting.status":
        payload = frame.get("payload") if isinstance(frame.get("payload"), dict) else {}
        status = str(payload.get("status") or frame.get("status") or "").strip().lower()[:40]
        return [("status", {"status": status, "ended": status in TERMINAL})] if status else []
    raws: list = []
    for key in ("segments", "confirmed", "pending"):
        if isinstance(frame.get(key), list):
            raws.extend(frame[key])
    if isinstance(frame.get("segment"), dict):
        raws.append(frame["segment"])
    found = [s for s in (segment(r, meeting_start) for r in raws) if s]
    return [("segments", {"segments": found})] if found else []


def sse(event: str, data: dict, event_id: int | None = None) -> str:
    """One server-sent event. JSON escapes newlines, so the data is always a single line. A segments event carries
    the latest start time it holds as its id, so a reconnecting browser says where it got to (Last-Event-ID)."""
    head = f"id: {int(event_id)}\n" if event_id is not None else ""
    return f"{head}event: {event}\ndata: {json.dumps(data, separators=(',', ':'), ensure_ascii=False)}\n\n"


def last_start(data: dict) -> int | None:
    """The latest start time in a segments event: the id the browser hands back on reconnect."""
    starts = [s["start_ms"] for s in data.get("segments") or []]
    return max(starts) if starts else None


BACKFILL_MARGIN_MS = 120_000          # lines this far before the last one seen are sent again (the page drops repeats)
BACKFILL_BATCH = 200


def backfill(raw_segments: list, since_ms: int) -> list[dict]:
    """Confirmed lines from the engine's transcript at or after `since_ms` (minus a margin), oldest first, in
    batches: what the page may have missed before the live socket was subscribed, or while it reconnected."""
    floor = max(0, since_ms - BACKFILL_MARGIN_MS)
    found = sorted((s for s in map(segment, raw_segments or []) if s and s["completed"] and s["start_ms"] >= floor),
                   key=lambda s: s["start_ms"])
    return [{"segments": found[i:i + BACKFILL_BATCH]} for i in range(0, len(found), BACKFILL_BATCH)]


class StreamSlots:
    """At most `per_person` open live streams per person and `total` for the server: each one holds an engine
    socket, so an open tab can't exhaust them."""

    def __init__(self, per_person: int = 4, total: int = 200) -> None:
        self.per_person, self.total = per_person, total
        self._held: dict[int, int] = {}
        self._lock = threading.Lock()

    def acquire(self, person_id: int) -> bool:
        with self._lock:
            if sum(self._held.values()) >= self.total or self._held.get(person_id, 0) >= self.per_person:
                return False
            self._held[person_id] = self._held.get(person_id, 0) + 1
            return True

    def release(self, person_id: int) -> None:
        with self._lock:
            held = self._held.get(person_id, 0)
            if held <= 1:
                self._held.pop(person_id, None)
            else:
                self._held[person_id] = held - 1
