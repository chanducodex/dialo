"""The retention run: once a day, delete what is past the admin's limits (retention.py says what is due).

It runs only when an admin has turned a limit on, in one process at a time (a lease in the database), and reads every
active account's finished meetings from the engine. Recordings go through the engine's per-recording delete, and clip
links' cuts of them go too; a whole meeting through the engine's meeting delete and then everything Dialo keeps about
it (as the Delete button does); notes from Dialo alone, with what was made from them (deal warnings, week stories,
ticked action items). A delete that fails is tried again on the next run. Every run is on the audit log, with one
row per meeting it deleted from (the kind, never the title).
"""
from __future__ import annotations

import logging
import os
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable

from dialo_intel import audit_log, heartbeat
from dialo_intel.deal_alert_store import DealAlertStore
from dialo_intel.engine_client import EngineError
from dialo_intel.live_notes import LiveNotesStore
from dialo_intel.meeting_purge import MeetingTraces
from dialo_intel.meeting_view import stored_title
from dialo_intel.notes_overlay_store import NotesOverlayStore
from dialo_intel.retention import KINDS, Candidate, RetentionStore, due, invitees, is_held
from dialo_intel.share_store import ShareStore
from dialo_intel.user_tz import as_datetime

log = logging.getLogger("dialo.retention")
DAILY = timedelta(hours=23)                # a run a day, whatever the loop's interval
LEASE = timedelta(hours=2)
ENGINE_PAGE, MAX_PAGES = 100, 100          # up to 10,000 meetings per account per run
DELETED_BY_RETENTION = "deleted by retention"
PRIVATE_TITLE = "Private meeting"
RECORDING_DELETED = "The recording was deleted under the data retention policy."   # for clip links' owners


@dataclass(frozen=True)
class Preview:
    candidates: list[Candidate]
    unreadable: int = 0                    # accounts whose meetings couldn't be read (their meetings wait)


@dataclass(frozen=True)
class RunResult:
    deleted: dict[str, int] = field(default_factory=dict)
    failed: int = 0
    candidates: tuple[Candidate, ...] = ()
    busy: bool = False                     # another run holds the lease: this one deleted nothing


class RetentionJob:
    def __init__(self, service, accounts, forget: Callable[[int], int], is_private: Callable[[int], bool],
                 shares: ShareStore, clock: Callable[[], datetime] | None = None) -> None:
        self.service, self.accounts, self.forget, self.is_private = service, accounts, forget, is_private
        self.shares = shares                       # clip links: their cuts go with the recording
        self.store = RetentionStore.at(accounts.settings.data_dir)
        self.traces = MeetingTraces.at(accounts.settings.data_dir)
        self.live_notes = LiveNotesStore(accounts.settings.data_dir / "dialo.db")
        self.edits = NotesOverlayStore(accounts.settings.data_dir / "dialo.db")
        self.warnings = DealAlertStore(accounts.settings.data_dir / "dialo.db")
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.holder = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self._running = threading.Lock()        # the lease keeps other processes out; this, this job's other threads

    # ---- reading ----------------------------------------------------------------------------------------------
    def _meetings(self, engine) -> list[dict]:
        rows: list[dict] = []
        for page in range(MAX_PAGES):
            batch = engine.meetings(limit=ENGINE_PAGE, offset=page * ENGINE_PAGE)
            rows += [r for r in batch if isinstance(r, dict) and r.get("id") is not None]
            if len(batch) < ENGINE_PAGE:
                break
        return rows

    def _rows(self) -> tuple[dict[int, dict], int]:
        rows, unreadable = {}, 0
        for user in (u for u in self.accounts.users.all() if u.active and u.engine_key):
            try:
                rows.update({int(r["id"]): r for r in self._meetings(self.accounts.engine_for(user))})
            except EngineError as error:
                unreadable += 1
                log.warning("retention: can't read account %s: %s", user.id, error)
        return rows, unreadable

    def preview(self) -> Preview:
        """What a run would delete now (nothing is deleted)."""
        return self._due_now()[0]

    def _due_now(self) -> tuple[Preview, dict[int, dict]]:
        rows, unreadable = self._rows()
        analyses = [s for s in self.service.store.all() if s.meeting.meeting_id is not None]
        analysed = {int(s.meeting.meeting_id): as_datetime(s.meeting.ended_at or s.meeting.started_at or s.analyzed_at)
                    for s in analyses}                          # older notes may hold times without a zone: UTC
        titles = {int(s.meeting.meeting_id): stored_title(s) for s in analyses}
        titles.update({mid: (r.get("data") or {}).get("title") or titles.get(mid, "") for mid, r in rows.items()})
        titles = {mid: PRIVATE_TITLE if self.is_private(mid) else t for mid, t in titles.items()}
        limits, holds = self.store.limits(), self.store.holds()
        remembered = self.service.store.meeting_rows([mid for mid in analysed if mid not in rows])
        analysed = {mid: at for mid, at in analysed.items()         # notes of a gone meeting keep its invitees' holds
                    if mid in rows or not is_held(mid, invitees(remembered.get(mid) or {}), limits, holds)}
        found = due(list(rows.values()), analysed, limits, holds, self.store.done(), self._clock(), titles)
        return Preview(found, unreadable), rows

    # ---- deleting -------------------------------------------------------------------------------------------------
    def _engine(self, candidate: Candidate):
        return self.accounts.engine_for_account(candidate.owner_id) if candidate.owner_id is not None else None

    def _recordings(self, candidate: Candidate) -> None:
        engine = self._engine(candidate)
        if engine is None:
            raise EngineError("The account that recorded it is gone.")
        for recording_id in engine.recording_ids(candidate.meeting_id):
            try:
                engine.delete_recording(recording_id)
            except EngineError as error:
                if error.status != 404:            # already gone is done
                    raise
        self.shares.drop_meeting_clips(candidate.meeting_id, RECORDING_DELETED, self._clock())
        self.store.mark_done(candidate.meeting_id, "recordings", self._clock())

    def _meeting(self, candidate: Candidate) -> None:
        engine = self._engine(candidate)
        if engine is not None:
            try:
                engine.delete_meeting(candidate.meeting_id)
            except EngineError as error:
                if error.status != 404:
                    raise
        if self.forget(candidate.meeting_id):
            raise RuntimeError("some of Dialo's stores couldn't forget it")

    def _notes(self, candidate: Candidate, row: dict | None) -> None:
        # what was made from the notes goes first, while the notes are still there to find it (and to retry)
        self.traces.forget_analysis(self.service.store.get(candidate.meeting_id))
        self.warnings.forget_meeting(candidate.meeting_id)
        self.service.store.forget_meeting(candidate.meeting_id)
        self.live_notes.forget(candidate.meeting_id)
        self.edits.forget_meeting(candidate.meeting_id)        # people's edits to those notes
        if row is not None:                        # the meeting stays: colleagues still reach it through its row
            self.service.store.remember_meetings([row])

    def _delete(self, candidate: Candidate, row: dict | None, actor: str) -> bool:
        try:
            if candidate.kind == "notes":
                self._notes(candidate, row)
            else:
                (self._recordings if candidate.kind == "recordings" else self._meeting)(candidate)
        except Exception as error:                 # tried again on the next run
            log.warning("retention: %s of meeting %s not deleted: %s", candidate.kind, candidate.meeting_id, error)
            return False
        self.accounts.users.log(actor, DELETED_BY_RETENTION, f"meeting {candidate.meeting_id}", candidate.kind,
                                meeting_id=candidate.meeting_id)
        return True

    def run(self, actor: str = "Dialo", dry_run: bool = False) -> RunResult:
        """Delete everything due now (or, as a dry run, only list it). Every real run is on the audit log, and holds
        the lease, so the daily run, Run now and `dialo retention` never delete side by side."""
        if dry_run:
            found = self._due_now()[0]
            self.store.record_run(actor, True, {k: 0 for k in KINDS}, 0, self._clock())
            return RunResult({k: 0 for k in KINDS}, 0, tuple(found.candidates))
        if not self._running.acquire(blocking=False):
            return RunResult({k: 0 for k in KINDS}, busy=True)
        try:
            if not self.store.lease(self.holder, LEASE, self._clock()):
                return RunResult({k: 0 for k in KINDS}, busy=True)
            try:
                return self._delete_due(actor)
            finally:
                self.store.release_lease(self.holder)
        finally:
            self._running.release()

    def _delete_due(self, actor: str) -> RunResult:
        found, rows = self._due_now()
        deleted, failed = {k: 0 for k in KINDS}, found.unreadable
        for candidate in found.candidates:
            heartbeat.progress("retention")
            if self._delete(candidate, rows.get(candidate.meeting_id), actor):
                deleted[candidate.kind] += 1
            else:
                failed += 1
        self.store.record_run(actor, False, deleted, failed, self._clock())
        summary = ", ".join(f"{'meetings' if k == 'transcripts' else k} {n}" for k, n in deleted.items())
        self.accounts.users.log(actor, audit_log.RETENTION_RUN, "meetings", f"{summary}; {failed} failed")
        return RunResult(deleted, failed, tuple(found.candidates))

    def run_if_due(self) -> RunResult | None:
        """The daily run, when a limit is on, a day has passed and no other run holds the lease."""
        now = self._clock()
        last = self.store.last_automatic()
        if not self.store.limits().on or (last is not None and now - last < DAILY):
            return None
        result = self.run()
        return None if result.busy else result


def build_job(service, accounts, settings, clock: Callable[[], datetime] | None = None) -> RetentionJob:
    """The job with the same complete delete as the meeting page's Delete button."""
    from dialo_intel.web_meeting_tools import forget_meeting_everywhere, meeting_forgetters
    from dialo_intel.web_meetings import MeetingAccess

    access = MeetingAccess(service, accounts)
    forgetters = meeting_forgetters(access)
    return RetentionJob(service, accounts, lambda mid: forget_meeting_everywhere(service, access, mid, forgetters),
                        access.private.is_private, access.grants, clock)


def retention_loop(job: RetentionJob, every_s: int, done: threading.Event) -> None:
    while not done.wait(every_s):
        heartbeat.beat("retention", every_s, stale_after_s=max(3 * every_s, 4 * 3600))
        try:
            job.run_if_due()
        except Exception as error:               # the loop must survive anything one run hits
            log.warning("retention run failed: %s", error, exc_info=True)

