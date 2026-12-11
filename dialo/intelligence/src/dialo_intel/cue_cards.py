"""Live cue cards: while a call's transcript streams, each confirmed line is matched against the phrases of the
trackers that carry a card, and the rep is sent that card as a `cue` event on the same stream.

A card for one tracker is sent at most once a minute of the call (by the line's own time), and never for a line older
than the last card sent for it, so a reconnect that resends recent lines shows nothing twice. Every card sent is logged
(`tracker_cues`), which is also how a new stream knows what was already shown. Drafts never send a card: only lines the
engine has confirmed. Which pages get cues is the stream's decision (web_live_feed): only the rep's own live page.
"""
from __future__ import annotations

from datetime import datetime

from dialo_intel.tracker_defs import Tracker
from dialo_intel.tracker_scan import excerpt, phrase_matcher

WINDOW_MS = 60_000


def payload(tracker: Tracker, segment: dict, phrase: str) -> dict:
    """The event the page shows: the card and the moment that set it off."""
    return {"tracker": tracker.id, "name": tracker.name, "category": tracker.category_label, "phrase": phrase,
            "at_ms": int(segment["start_ms"]), "speaker": str(segment.get("speaker") or ""),
            "quote": excerpt(str(segment.get("text") or "")), "points": list(tracker.card.points),
            "proof": list(tracker.card.proof),
            "links": [{"label": label, "href": href} for label, href in tracker.card.links]}


class CueWatch:
    """One live stream's cues: the trackers with a card, and the cards this person was already shown in this call."""

    def __init__(self, store, meeting_id: int, user_id: int, window_ms: int = WINDOW_MS) -> None:
        self.store, self.meeting_id, self.user_id, self.window_ms = store, int(meeting_id), int(user_id), window_ms
        self.trackers = [t for t in store.enabled() if t.phrases and not t.card.empty]
        self.shown = store.cue_times(self.meeting_id, self.user_id)

    def _due(self, tracker_id: int, at_ms: int) -> bool:
        times = self.shown.get(tracker_id)
        return not times or at_ms - max(times) >= self.window_ms

    def _first_match(self, tracker: Tracker, text: str) -> str | None:
        matcher = phrase_matcher(tuple(tracker.phrases))
        match = matcher.search(text) if matcher is not None else None
        return match.group(0) if match is not None else None

    def cues(self, segments: list[dict], now: datetime | None = None) -> list[dict]:
        """The cards these streamed lines set off, logged as shown. Blocking (the log is written): run in a thread."""
        found = []
        for segment in segments:
            text, at_ms = segment.get("text"), segment.get("start_ms")
            if not segment.get("completed") or not isinstance(text, str) or not isinstance(at_ms, int):
                continue
            for tracker in self.trackers:
                phrase = self._first_match(tracker, text)
                if phrase is None or not self._due(tracker.id, at_ms):
                    continue
                self.store.log_cue(self.meeting_id, user_id=self.user_id, tracker_id=tracker.id, at_ms=at_ms, now=now)
                self.shown.setdefault(tracker.id, []).append(at_ms)
                found.append(payload(tracker, segment, phrase))
        return found


class CueCards:
    def __init__(self, store) -> None:
        self.store = store

    def watch(self, meeting_id: int, user_id: int) -> CueWatch:
        """For one stream. Reads the database: run in a thread."""
        return CueWatch(self.store, meeting_id, user_id)

    def any_cards(self) -> bool:
        """Whether any enabled tracker has a card (the live page shows the cue panel only then)."""
        return any(t.phrases and not t.card.empty for t in self.store.enabled())
