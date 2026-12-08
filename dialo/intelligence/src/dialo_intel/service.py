"""The Dialo pipeline: meeting -> transcript (Whisper or Teams captions) -> Claude analysis -> store."""
from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import Iterable

from dialo_intel.analyze import analyze_meeting
from dialo_intel.followup_store import style_prompt
from dialo_intel.hubspot import build_sync_plan, plan_as_dict, property_setup_plan, send_plan
from dialo_intel.llm import JsonModel
from dialo_intel.models import Line, StoredAnalysis
from dialo_intel.store import Store
from dialo_intel.transcript import choose_transcript, lines_from_engine_segments, word_count
from dialo_intel.engine_client import CaptionsSource, EngineClient, EngineError, meeting_ref

log = logging.getLogger("dialo")
DONE_STATES = {"completed", "failed", "ended"}
SETTLE_AFTER_END = timedelta(minutes=3)      # the last Whisper segments land after the call ends
RETRY_SKIPPED_AFTER_S = 15 * 60
MAX_NO_TRANSCRIPT_TRIES = 3
TRANSCRIPT_CACHE_SIZE = 64
LIVE_SWITCH_FACTOR, LIVE_SWITCH_MIN_WORDS = 1.5, 20   # a live meeting switches source only when the other is clearly better


def is_finished(row: dict) -> bool:
    return (row.get("status") or "").lower() in DONE_STATES


def is_settled(row: dict, now: datetime | None = None) -> bool:
    """Finished long enough ago that its transcript won't change any more."""
    if not is_finished(row):
        return False
    ended = meeting_ref(row).ended_at
    return ended is None or (now or datetime.now(timezone.utc)) - ended >= SETTLE_AFTER_END


class DialoService:
    """The pipeline. Engine calls are made as the person asking (their own engine key), so the
    engine decides which meetings they may read; the background pass runs once per person."""

    def __init__(self, captions: CaptionsSource, llm: JsonModel, store: Store,
                 model_name: str, hubspot_token: str = "", lookback_h: int = 24,
                 ask_llm: JsonModel | None = None, fields=None, analysis_listeners: Iterable = (),
                 follow_up_styles=None) -> None:
        self.captions, self.llm, self.store = captions, llm, store
        self.ask_llm = ask_llm or llm                  # Dialo AI: a shorter timeout than full analysis
        self.fields = fields                           # the admin's custom AI fields (a FieldStore)
        self.analysis_listeners = tuple(analysis_listeners)   # called with (meeting id, source, lines) after each
        self.follow_up_styles = follow_up_styles      # each rep's follow-up email template (a FollowUpStore)
        self.model_name, self.hubspot_token, self.lookback_h = model_name, hubspot_token, lookback_h
        self._busy: set[int] = set()
        self._tries: dict[int, tuple[int, float]] = {}            # meeting id -> (attempts, last attempt)
        self._transcripts: OrderedDict[int, tuple[str, list[Line]]] = OrderedDict()
        self._live_source: OrderedDict[int, str] = OrderedDict()   # live meetings: the source the page shows
        self._lock = threading.Lock()
        self.last_error: dict[int, str] = {}

    # ---- transcripts -------------------------------------------------------------------------
    def transcript(self, engine: EngineClient, meeting_id: int, settled: bool = False) -> tuple[str, list[Line]]:
        """Best transcript for a meeting. A settled meeting's transcript can't change, so it's
        cached: reading captions means copying them out of the bot container, which takes seconds.
        The cache is shared by everyone, so callers must check access to the meeting first."""
        with self._lock:
            if settled and meeting_id in self._transcripts:
                self._transcripts.move_to_end(meeting_id)
                return self._transcripts[meeting_id]
        whisper = lines_from_engine_segments(engine.segments(meeting_id))
        captions = self.captions.lines(meeting_id)
        result = choose_transcript(whisper, captions) if settled else self._steady(meeting_id, whisper, captions)
        if settled:
            with self._lock:
                self._live_source.pop(meeting_id, None)
        if settled and result[1]:
            with self._lock:
                self._transcripts[meeting_id] = result
                while len(self._transcripts) > TRANSCRIPT_CACHE_SIZE:
                    self._transcripts.popitem(last=False)
        return result

    def _steady(self, meeting_id: int, whisper: list[Line], captions: list[Line]) -> tuple[str, list[Line]]:
        """While a meeting is live, keep the source the page already shows: both grow, and choosing afresh each time
        would flip the page between them. Switch only when the other is clearly better (the bot's audio went silent)."""
        chosen = choose_transcript(whisper, captions)
        with self._lock:
            held = self._live_source.get(meeting_id)
            if held and chosen[0] not in ("none", held):
                current = whisper if held == "whisper" else captions
                if word_count(chosen[1]) < LIVE_SWITCH_FACTOR * word_count(current) + LIVE_SWITCH_MIN_WORDS:
                    return held, current
            if chosen[0] != "none":
                self._live_source[meeting_id] = chosen[0]
                self._live_source.move_to_end(meeting_id)
                while len(self._live_source) > TRANSCRIPT_CACHE_SIZE:
                    self._live_source.popitem(last=False)
        return chosen

    # ---- analysis ----------------------------------------------------------------------------
    def analyze(self, engine: EngineClient, meeting_id: int) -> StoredAnalysis:
        with self._lock:
            if meeting_id in self._busy:
                raise RuntimeError("This meeting is already being analysed.")
            self._busy.add(meeting_id)
        try:
            row = engine.meeting(meeting_id)
            source, lines = self.transcript(engine, meeting_id, settled=is_settled(row))
            stored = analyze_meeting(meeting_ref(row), lines, source, self.llm, model_name=self.model_name,
                                     fields=self.field_definitions(),
                                     follow_up_style=self.follow_up_style(meeting_ref(row).owner_id))
            self.store.save(stored)
            for listener in self.analysis_listeners:    # e.g. the analytics talk-stats cache
                listener(meeting_id, source, lines)
            self.last_error.pop(meeting_id, None)
            log.info("analysed meeting %s (%s, %d lines, score %d)", meeting_id, source, len(lines),
                     stored.analysis.lead_score.score)
            return stored
        finally:
            with self._lock:
                self._busy.discard(meeting_id)

    def analyze_in_background(self, engine: EngineClient, meeting_id: int) -> None:
        """Start an analysis without blocking the web request; the page shows 'analysing…'."""
        def run():
            try:
                self.analyze(engine, meeting_id)
            except Exception as error:      # surfaced on the meeting page
                self.last_error[meeting_id] = str(error)[:300]
                log.warning("analysis of meeting %s failed: %s", meeting_id, error)

        threading.Thread(target=run, daemon=True, name=f"dialo-analyze-{meeting_id}").start()

    def forget(self, meeting_id: int) -> None:
        """Drop everything Dialo holds about a deleted meeting, on disk and in memory."""
        self.store.forget_meeting(meeting_id)
        with self._lock:
            self._transcripts.pop(meeting_id, None)
            self._tries.pop(meeting_id, None)
            self.last_error.pop(meeting_id, None)

    def is_busy(self, meeting_id: int) -> bool:
        with self._lock:
            return meeting_id in self._busy

    def _due_for_auto(self, row: dict, known: set[str], now: datetime) -> bool:
        mid = row.get("id")
        if mid is None or str(mid) in known or not is_settled(row, now):
            return False
        ended = meeting_ref(row).ended_at
        if ended is not None and now - ended > timedelta(hours=self.lookback_h):
            return False                    # old meetings are analysed on request, not in bulk
        tries, last = self._tries.get(int(mid), (0, 0.0))
        return tries < MAX_NO_TRANSCRIPT_TRIES and time.monotonic() - last >= (RETRY_SKIPPED_AFTER_S if tries else 0)

    def analyze_pending(self, engines: Iterable[EngineClient], now: datetime | None = None) -> list[int]:
        """Analyse recently finished meetings that have no analysis yet (the background loop),
        for every person in turn."""
        now, done = now or datetime.now(timezone.utc), []
        for engine in engines:
            try:
                done += self._analyze_pending_for(engine, now)
            except EngineError as error:     # one person's dead key must not stop everyone else's
                log.warning("auto-analysis skipped one account: %s", error)
        return done

    def _analyze_pending_for(self, engine: EngineClient, now: datetime) -> list[int]:
        done, known = [], self.store.keys()
        rows = engine.meetings(limit=50)
        self.store.remember_meetings(rows)             # who recorded what, for meeting attendees
        for row in rows:
            if not self._due_for_auto(row, known, now):
                continue
            mid = int(row["id"])
            try:
                self.analyze(engine, mid)
                done.append(mid)
            except Exception as error:      # keep the loop alive; the page offers a manual retry
                tries, _ = self._tries.get(mid, (0, 0.0))
                self._tries[mid] = (tries + 1, time.monotonic())
                log.warning("auto-analysis of meeting %s skipped (try %d): %s", mid, tries + 1, error)
        return done

    # ---- HubSpot -----------------------------------------------------------------------------
    def hubspot(self, meeting_id: int, deal_id: str | None, live: bool) -> dict:
        stored = self.store.get(meeting_id)
        if stored is None:
            raise RuntimeError("Analyse the meeting before syncing it to HubSpot.")
        plan = build_sync_plan(stored, deal_id or None, fields=self.field_definitions())
        record, results = plan_as_dict(plan), None
        if live:
            skip = self._already_sent(meeting_id, record, deal_id)
            results = send_plan(plan, self.hubspot_token, skip=skip)
        self.store.log_sync(meeting_id, "live" if live else "preview", deal_id, record, results)
        return {"plan": record, "results": results}

    def _already_sent(self, meeting_id: int, record: dict, deal_id: str | None) -> int:
        """Steps the last live send already completed for the same plan, so a retry doesn't
        create the meeting and tasks twice. A fully sent plan is refused."""
        previous = self.store.last_live_sync(meeting_id)
        if not previous or previous["deal_id"] != deal_id or previous["plan"]["steps"] != record["steps"]:
            if previous and all(r.get("ok") for r in previous["results"]):
                raise RuntimeError(f"Already sent to HubSpot ({previous['created_at'][:16]} UTC). "
                                   "Edit it in HubSpot, or re-analyse first if the meeting changed.")
            return 0
        done = 0
        for result in previous["results"]:
            if not result.get("ok"):
                break
            done = int(result.get("index", done)) + 1
        if done >= len(record["steps"]):
            raise RuntimeError(f"Already sent to HubSpot ({previous['created_at'][:16]} UTC).")
        return done

    def hubspot_setup(self) -> list[dict]:
        """Create the Dialo property group and deal properties in HubSpot (idempotent)."""
        if not self.hubspot_token:
            raise RuntimeError("Set HUBSPOT_TOKEN to set up HubSpot.")
        return send_plan(property_setup_plan(self.field_definitions()), self.hubspot_token)

    def follow_up_style(self, owner_id: int | None) -> str:
        """The meeting owner's follow-up template, as instructions for Claude ('' when they have none)."""
        return style_prompt(self.follow_up_styles.get(owner_id)) if self.follow_up_styles is not None else ""

    def field_definitions(self) -> list | None:
        """The active custom AI fields, or None to keep the built-in ones (no field store wired)."""
        return self.fields.active() if self.fields is not None else None
