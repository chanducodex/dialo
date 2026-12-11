"""System health's "meetings without notes": every meeting Dialo has seen end in the last 24 hours that has no notes
written after it ended, with the reason in plain words. Read from Dialo's own tables (no engine calls): the meetings
the automatic pass and the lists remember, the analyses, and the failed tries (analysis_attempts)."""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from dialo_intel import meeting_view as view
from dialo_intel.analysis_attempts import NO_TRANSCRIPT, OUTAGE
from dialo_intel.engine_client import meeting_ref, parse_time
from dialo_intel.service import is_finished, is_settled

WINDOW = timedelta(hours=24)
PRIVATE_TITLE = "A private meeting"
HIDDEN_FAILURES = {OUTAGE: "Claude or the meeting engine didn't answer.",
                   NO_TRANSCRIPT: "There was no transcript to analyse."}


@dataclass(frozen=True)
class MissingNotes:
    meeting_id: int
    title: str
    owner: str
    ended_at: datetime
    reason: str
    failed: bool                       # an analysis was tried and failed
    retry_at: datetime | None          # its next automatic try (None: none planned, or automatic analysis is off)
    link: bool                         # False for a private meeting the viewer wasn't part of
    then: str = ""                     # after a failure with no automatic try planned: what the admin can do


def _then(failed: bool, retry_at: datetime | None, auto_on: bool, link: bool) -> str:
    if not failed or retry_at is not None:
        return ""
    if auto_on:
        return "no more automatic tries: open it and press Analyse" if link else "no more automatic tries"
    return "open it and press Analyse" if link else ""


def _reason(row: dict, found: tuple, busy: bool, auto_on: bool, now: datetime, link: bool) -> tuple[str, bool]:
    """(why there are no notes, whether a try failed)."""
    analysed_at, kind, error = found
    if busy:
        return "Being analysed now.", False
    unrecorded = view.not_recorded(row)
    if unrecorded is not None and kind in (None, "", NO_TRANSCRIPT):     # nothing to analyse: say why, not "failed"
        return unrecorded or "The notetaker didn't record it.", False
    if kind and not link:                   # a private meeting the viewer wasn't part of: its error can quote it
        return HIDDEN_FAILURES.get(kind, "The analysis failed."), True
    if kind:
        prefix = {OUTAGE: "Claude or the meeting engine didn't answer: ", NO_TRANSCRIPT: ""}.get(kind, "")
        return f"{prefix}{error}", True
    if not is_settled(row, now):
        return "The last of the transcript is still arriving.", False
    waiting = ("Waiting for the next automatic pass." if auto_on
               else "Automatic analysis is off: open it and press Analyse." if link else "Automatic analysis is off.")
    return ("Notes were written during the call; they're redone after it. " if analysed_at else "") + waiting, False


def _title(row: dict, ended: datetime) -> str:
    ref = meeting_ref(row)
    return view.display_title(ref.title, ref.platform, ref.started_at or ended)


def missing_notes(service, accounts, privacy, viewer, auto_on: bool, now: datetime | None = None) -> list[MissingNotes]:
    """Meetings that ended in the last 24 hours without notes, most recent first. A private meeting the viewer
    wasn't part of is listed without its title or a link."""
    now = now or datetime.now(timezone.utc)
    found = []
    for meeting_id, owner_id, payload, analysed, kind, error, _tries, retry in service.attempts.ended_since(now - WINDOW):
        row = json.loads(payload)
        ended = parse_time(row.get("end_time"))
        analysed_at = parse_time(analysed)
        if ended is None or not (now - WINDOW <= ended <= now) or not is_finished(row):
            continue
        if analysed_at is not None and analysed_at >= ended:
            continue
        hidden = privacy.hides(viewer, int(meeting_id), owner_id, row)
        reason, failed = _reason(row, (analysed_at, kind, error or ""), service.is_busy(int(meeting_id)), auto_on, now,
                                 not hidden)
        retry_at = parse_time(retry) if auto_on else None          # with automatic analysis off nothing tries again
        owner = accounts.users.by_engine_account(owner_id) if owner_id is not None else None
        found.append(MissingNotes(int(meeting_id), PRIVATE_TITLE if hidden else _title(row, ended),
                                  owner.display_name if owner else "a colleague", ended, reason, failed,
                                  retry_at, not hidden, _then(failed, retry_at, auto_on, not hidden)))
    return sorted(found, key=lambda m: m.ended_at, reverse=True)
