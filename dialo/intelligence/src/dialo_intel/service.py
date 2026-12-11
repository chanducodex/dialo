"""The Dialo pipeline: meeting -> transcript (Whisper or Teams captions) -> Claude analysis -> store."""
from __future__ import annotations

import logging
import threading
from collections import OrderedDict
from concurrent.futures import wait
from datetime import datetime, timedelta, timezone
from functools import partial
from time import monotonic
from typing import Callable, Iterable

from dialo_intel.analysis_attempts import AttemptStore, FailureMap, failure_kind
from dialo_intel.analysis_queue import AnalysisQueue
from dialo_intel.analyze import analyze_meeting
from dialo_intel.engine_fanout import fan_out
from dialo_intel.context_store import analysis_context
from dialo_intel.followup_store import style_prompt
from dialo_intel.hubspot import build_sync_plan, meeting_logged, plan_as_dict, property_setup_plan, send_plan
from dialo_intel.llm import JsonModel
from dialo_intel.log_redact import describe_error
from dialo_intel.meeting_view import NOTHING_RECORDED
from dialo_intel.models import Line, StoredAnalysis
from dialo_intel.notes_overlay import outbound
from dialo_intel.segment_time import has_clock_time, lines_in_meeting_time
from dialo_intel.speakers_store import named_transcript
from dialo_intel.store import Store
from dialo_intel.transcript import choose_transcript, lines_from_engine_segments, word_count
from dialo_intel.engine_client import CaptionsSource, EngineClient, EngineError, meeting_ref

log = logging.getLogger("dialo")
DONE_STATES = {"completed", "failed", "ended"}
SETTLE_AFTER_END = timedelta(minutes=3)      # the last Whisper segments land after the call ends
PASS_WAIT_S = 15 * 60                        # the automatic pass waits this long for its analyses, then moves on
READ_DEADLINE_S = 30.0                       # the pass reads everyone's recent meetings at once, within this
TRANSCRIPT_CACHE_SIZE = 64
LIVE_SWITCH_FACTOR, LIVE_SWITCH_MIN_WORDS = 1.5, 20   # a live meeting switches source only when the other is clearly better


class AlreadyAnalysing(RuntimeError):
    """This meeting's analysis is already running."""


def is_finished(row: dict) -> bool:
    return (row.get("status") or "").lower() in DONE_STATES


def pass_clock(now: datetime) -> Callable[[], datetime]:
    """The time as a pass that started at `now` sees it: a try that waited its turn in the queue is stamped (and its
    next try counted) from when it ran, not from when the pass began."""
    started = monotonic()
    return lambda: now + timedelta(seconds=monotonic() - started)


def never_got_in(row: dict) -> bool:
    """The notetaker never got into the call (left in the lobby, refused, couldn't join): nothing to analyse."""
    return str((row.get("data") or {}).get("completion_reason") or "").lower() in NOTHING_RECORDED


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
        self.company_context = None                   # the admin's company context (a ContextStore; web_context.py)
        self.notes_overlay = None                     # people's edits to the notes (NotesOverlayStore; web_notes_edit)
        self.model_name, self.hubspot_token, self.lookback_h = model_name, hubspot_token, lookback_h
        self._busy: set[int] = set()                               # being analysed right now
        # failed tries and when to try again, in dialo.db beside the analyses (survives restarts)
        self.attempts = AttemptStore(getattr(store, "path", None) or ":memory:")
        self.queue = AnalysisQueue()                               # every analysis, automatic or asked for
        self._transcripts: OrderedDict[int, tuple[str, list[Line]]] = OrderedDict()
        self._live_source: OrderedDict[int, str] = OrderedDict()   # live meetings: the source the page shows
        self._lock = threading.Lock()
        self.last_error = FailureMap(self.attempts)               # meeting id -> why its last analysis failed

    # ---- transcripts -------------------------------------------------------------------------
    def transcript(self, engine: EngineClient, meeting_id: int, settled: bool = False) -> tuple[str, list[Line]]:
        """Best transcript for a meeting, with people's names for its speakers once it has settled (speakers_store)."""
        return named_transcript(self, meeting_id, self._platform_transcript(engine, meeting_id, settled), settled)

    def _platform_transcript(self, engine: EngineClient, meeting_id: int, settled: bool = False) -> tuple[str, list[Line]]:
        """Best transcript for a meeting, as the platform labelled its speakers. A settled meeting's
        transcript can't change, so it's cached: reading captions means copying them out of the bot container, which takes seconds.
        The cache is shared by everyone, so callers must check access to the meeting first."""
        with self._lock:
            if settled and meeting_id in self._transcripts:
                self._transcripts.move_to_end(meeting_id)
                return self._transcripts[meeting_id]
        whisper = lines_from_engine_segments(engine.segments(meeting_id))
        captions = self._captions(engine, meeting_id)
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

    def _captions(self, engine: EngineClient, meeting_id: int) -> list[Line]:
        """The meeting's Teams captions, timed from the meeting's start (the bot stamps them with clock time)."""
        lines = self.captions.lines(meeting_id)
        return lines_in_meeting_time(lines, engine.meeting_start(meeting_id)) if has_clock_time(lines) else lines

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
                raise AlreadyAnalysing("This meeting is already being analysed.")
            self._busy.add(meeting_id)
        try:
            row = engine.meeting(meeting_id)
            source, lines = self.transcript(engine, meeting_id, settled=is_settled(row))
            context, chosen_type = analysis_context(self, meeting_id)
            stored = analyze_meeting(meeting_ref(row), lines, source, self.llm, model_name=self.model_name,
                                     fields=self.field_definitions(),
                                     follow_up_style=self.follow_up_style(meeting_ref(row).owner_id),
                                     context=context, meeting_type=chosen_type)
            self.store.save(stored)
            self.attempts.succeeded(meeting_id)
            self._tell_listeners(meeting_id, source, lines)
            log.info("analysed meeting %s (%s, %d lines, score %d)", meeting_id, source, len(lines),
                     stored.analysis.lead_score.score)
            return stored
        finally:
            with self._lock:
                self._busy.discard(meeting_id)

    def _tell_listeners(self, meeting_id: int, source: str, lines: list[Line]) -> None:
        """Every listener hears about saved notes (e.g. the talk-stats cache, the notes-ready notice); one that fails
        is logged and leaves the notes, and the other listeners, alone."""
        for listener in self.analysis_listeners:
            try:
                listener(meeting_id, source, lines)
            except Exception as error:
                log.warning("after analysing meeting %s, a follow-on step failed: %s", meeting_id,
                            describe_error(error))

    def analyze_in_background(self, engine: EngineClient, meeting_id: int) -> None:
        """Queue an analysis someone asked for, ahead of the automatic ones; the page shows 'analysing…'."""
        self.queue.submit(meeting_id, partial(self._attempt, engine, meeting_id, None), asked=True)

    def _attempt(self, engine: EngineClient, meeting_id: int, clock: Callable[[], datetime] | None) -> bool:
        """One try: True when the notes landed. A failure is recorded (shown on the meeting page, Home and System
        health) with when the automatic pass tries again."""
        try:
            self.analyze(engine, meeting_id)
            return True
        except AlreadyAnalysing:
            return False
        except Exception as error:      # every failure is recorded and retried by kind (analysis_attempts)
            when = clock() if clock is not None else datetime.now(timezone.utc)
            technical = error.detail if isinstance(error, EngineError) else str(error)   # System health shows it
            attempt = self.attempts.failed(meeting_id, technical, failure_kind(error), when)
            log.warning("analysis of meeting %s failed (%s, try %d, %s): %s", meeting_id, attempt.kind, attempt.tries,
                        f"next try {attempt.retry_at:%H:%M} UTC" if attempt.retry_at else "no more automatic tries",
                        describe_error(error))
            return False

    @property
    def busy_count(self) -> int:
        """How many analyses are running right now (System health)."""
        with self._lock:
            return len(self._busy)

    def forget(self, meeting_id: int) -> None:
        """Drop everything Dialo holds about a deleted meeting, on disk and in memory."""
        self.store.forget_meeting(meeting_id)
        if self.company_context is not None:
            self.company_context.forget_choice(meeting_id)
        with self._lock:
            self._transcripts.pop(meeting_id, None)
        self.attempts.forget(meeting_id)

    def is_busy(self, meeting_id: int) -> bool:
        """Being analysed, or waiting in the queue to be."""
        with self._lock:
            if meeting_id in self._busy:
                return True
        return self.queue.holds(meeting_id)

    def _due_for_auto(self, row: dict, analysed: dict[str, datetime], now: datetime) -> bool:
        """Finished and settled within the look-back, with no notes written after it ended, and its turn to try."""
        mid = row.get("id")
        if mid is None or not is_settled(row, now) or never_got_in(row):
            return False
        ended = meeting_ref(row).ended_at
        if ended is not None and now - ended > timedelta(hours=self.lookback_h):
            return False                    # old meetings are analysed on request, not in bulk
        at = analysed.get(str(mid))
        if at is not None and (ended is None or at >= ended):
            return False                    # notes written mid-call (at < ended) are redone once it has ended
        return self.attempts.due(int(mid), now)

    def analyze_pending(self, engines: Iterable[EngineClient], now: datetime | None = None) -> list[int]:
        """Analyse recently finished meetings that have no notes yet (the background loop), for everyone: their
        recent meetings are read at once, then analysed through the queue, earliest-ended first. Returns the
        meetings whose notes landed in this pass."""
        now = now or datetime.now(timezone.utc)
        clock = pass_clock(now)
        due = sorted(self._due_rows(list(engines), now),
                     key=lambda pair: meeting_ref(pair[1]).ended_at or now)
        runs = {int(row["id"]): self.queue.submit(int(row["id"]), partial(self._attempt, engine, int(row["id"]), clock),
                                                  ended_at=meeting_ref(row).ended_at)
                for engine, row in due}
        wait(runs.values(), timeout=PASS_WAIT_S)
        return [mid for mid, run in runs.items() if run.done() and not run.exception() and run.result()]

    def _due_rows(self, engines: list[EngineClient], now: datetime) -> list[tuple[EngineClient, dict]]:
        due: list[tuple[EngineClient, dict]] = []
        reads = fan_out([partial(engine.meetings, limit=50) for engine in engines], deadline_s=READ_DEADLINE_S)
        for engine, read in zip(engines, reads):
            if not read.ok:                  # one person's dead key or slow account must not stop everyone else's
                log.warning("auto-analysis skipped one account: %s",
                            describe_error(read.error) if read.error else "no answer in time")
                continue
            rows = [r for r in read.value or [] if isinstance(r, dict)]
            self.store.remember_meetings(rows)             # who recorded what, for meeting attendees
            analysed = self.store.analyzed_times(r["id"] for r in rows if r.get("id") is not None)
            due += [(engine, row) for row in rows if self._due_for_auto(row, analysed, now)]
        return due

    # ---- HubSpot -----------------------------------------------------------------------------
    def hubspot(self, meeting_id: int, deal_id: str | None, live: bool) -> dict:
        stored = outbound(self, self.store.get(meeting_id))       # with people's edits to the notes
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
        create the meeting and tasks twice. A fully sent plan is refused, and so is a changed plan
        (edited notes, another deal) once the last send put the meeting in HubSpot."""
        previous = self.store.last_live_sync(meeting_id)
        if not previous or previous["deal_id"] != deal_id or previous["plan"]["steps"] != record["steps"]:
            if previous and all(r.get("ok") for r in previous["results"]):
                raise RuntimeError(f"Already sent to HubSpot ({previous['created_at'][:16]} UTC). "
                                   "Edit it in HubSpot, or re-analyse first if the meeting changed.")
            if previous and meeting_logged(previous["results"]):
                raise RuntimeError(f"Already partly sent to HubSpot ({previous['created_at'][:16]} UTC), "
                                   "so the meeting is there. Finish the rest in HubSpot.")
            return 0
        done = int(previous["results"][0].get("index", 0)) if previous["results"] else 0   # where that send started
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
