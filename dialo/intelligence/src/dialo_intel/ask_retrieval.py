"""Which meetings a Dialo AI question across meetings is answered from.

Every meeting report the person may see is a candidate (`visible_analyses`: the team's for managers and admins, minus
other people's private meetings, else their own plus colleagues' recordings of meetings they were in). The question
narrows them by the period and the accounts it names (question_scope). The search index ranks what is left by how
well each report matches the question's words, and the newest reports fill the room left, up to MAX_REPORTS. The
engine's transcript search adds the best matching moments, from exactly the meetings the transcript search page would
show this person. Only these go to Claude, and the answer says how many meetings that was, out of how many the person
may see.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from fastapi import Request

from dialo_intel.accounts_view import outside_domains, own_domains
from dialo_intel.engine_client import SEARCH_QUERY_CAP, EngineError
from dialo_intel.meeting_search import MeetingResult, query_terms
from dialo_intel.models import StoredAnalysis
from dialo_intel.question_scope import Period, key_terms, named_domains, period_in
from dialo_intel.search_answer import Moment, moments_of
from dialo_intel.store import meeting_key
from dialo_intel.user_tz import request_zone
from dialo_intel.web_common import current_user
from dialo_intel.web_meeting_extras import TranscriptSearch
from dialo_intel.web_meeting_tools import visible_analyses

MAX_REPORTS = 40
MAX_MOMENTS = 12
MOMENT_TERMS = 6                 # words sent to the engine's transcript search, any one of which may match

DomainsOf = Callable[[list[StoredAnalysis]], dict[str, tuple[str, ...]]]


@dataclass(frozen=True)
class Retrieved:
    reports: tuple[StoredAnalysis, ...]
    moments: tuple[Moment, ...]
    seen_keys: frozenset[str]          # every meeting with a report the person may see
    period: str = ""                   # the period the question named ("last week"), if any
    accounts: tuple[str, ...] = ()     # the accounts it named

    @property
    def used(self) -> int:
        """How many meetings the answer reads from: reports and moments together."""
        return len({meeting_key(s) for s in self.reports} | {str(m.meeting_id) for m in self.moments})

    @property
    def seen(self) -> int:
        return len(self.seen_keys | {str(m.meeting_id) for m in self.moments})

    def scope(self) -> dict:
        """What the answer says it read: how many meetings of how many, and the period and accounts that narrowed
        them, so a question read as 'last week' or 'Acme' shows it."""
        return {"used": self.used, "seen": self.seen, "period": self.period, "accounts": list(self.accounts)}


def _when(stored: StoredAnalysis) -> datetime:
    return stored.meeting.started_at or stored.analyzed_at


def pick_reports(index, seen: list[StoredAnalysis], question: str, now: datetime, domains_of: DomainsOf | None = None,
                 limit: int = MAX_REPORTS, context: str = "") -> tuple[list[StoredAnalysis], Period | None, tuple[str, ...]]:
    """(the reports to answer from, the period the question names, the accounts it names). The best matches come
    first, then the newest; without the search index (`index.search` gives None) only the newest. `context` (an
    earlier turn of a chat, a skill's prompt) adds words to search for, and its period or accounts count only when the
    question names none of its own."""
    period = period_in(question, now) or period_in(context, now)
    candidates = [s for s in seen if period is None or period.holds(_when(s))]
    accounts: tuple[str, ...] = ()
    if domains_of is not None and candidates:
        domains = domains_of(candidates)
        known = sorted({d for found in domains.values() for d in found})
        accounts = named_domains(question, known) or named_domains(context, known)
        if accounts:
            candidates = [s for s in candidates if set(domains.get(meeting_key(s), ())) & set(accounts)]
    by_key = {meeting_key(s): s for s in candidates}
    terms = key_terms(f"{question} {context}")
    ranked = index.search(terms, by_key, limit) if index is not None and by_key else None
    newest = sorted(candidates, key=_when, reverse=True)
    chosen = {meeting_key(s): s for s in [*(by_key[k] for k in ranked or ()), *newest]}
    return list(chosen.values())[:limit], period, accounts


def keep_moments(results: list[MeetingResult], period: Period | None, within: set[str] | None) -> list[MeetingResult]:
    """Transcript search results in the question's period, and among `within` meetings when that is given."""
    return [r for r in results if (period is None or period.holds(r.when))
            and (within is None or str(r.meeting_id) in within)]


class Retriever:
    """Retrieval for one app: its search index, its people (for the company's own domains) and its access rules."""

    def __init__(self, service, accounts, settings, access) -> None:
        self.service, self.accounts, self.settings, self.access = service, accounts, settings, access
        self.searcher = TranscriptSearch(accounts, access)

    def domains_of(self, reports: list[StoredAnalysis]) -> dict[str, tuple[str, ...]]:
        """Each meeting's customer accounts: the outside email domains on its invite."""
        own = own_domains(self.settings.allowed_email_domains, [u.email for u in self.accounts.users.all()])
        rows = self.service.store.meeting_rows(s.meeting.meeting_id for s in reports if s.meeting.meeting_id is not None)
        return {meeting_key(s): outside_domains(rows.get(s.meeting.meeting_id), own) for s in reports}

    def transcript_results(self, request: Request, terms: tuple[str, ...]) -> list[MeetingResult]:
        """What the transcript search page would find for these words (any of them), for this person: their own
        meetings, colleagues' meetings they were in and, for managers and admins, the team's (never a private meeting
        they weren't part of). Nothing when the engine can't be reached: the reports still answer."""
        query = " or ".join(terms[:MOMENT_TERMS])[:SEARCH_QUERY_CAP]
        if not query:
            return []
        user, words = current_user(request), query_terms(query)
        try:
            results, own_rows = self.searcher.own(request, query, words, user)
            results = [*results, *self.searcher.shared(own_rows, query, words, user)]
            if user.can("team.read"):
                results = [*results, *self.searcher.team(query, words, user, {r.meeting_id for r in results})]
        except EngineError:
            return []
        return list({r.meeting_id: r for r in results}.values())

    def for_question(self, request: Request, question: str, seen: list[StoredAnalysis] | None = None,
                     moments_within_seen: bool = False, context: str = "") -> Retrieved:
        """The reports and moments to answer `question` from. `seen` defaults to every report the person may see;
        `context` (an earlier turn of a chat, a skill's prompt) adds words to search for, and narrows by its period
        or accounts only when the question names none of its own."""
        seen = visible_analyses(self.service, self.access, request) if seen is None else seen
        searched = f"{question} {context}".strip()
        now = datetime.now(request_zone(request))
        reports, period, accounts = pick_reports(self.service.store.search, seen, question, now, self.domains_of,
                                                 context=context)
        within = {meeting_key(s) for s in reports} if accounts else ({meeting_key(s) for s in seen}
                                                                      if moments_within_seen else None)
        results = keep_moments(self.transcript_results(request, key_terms(searched)), period, within)
        return Retrieved(tuple(reports), tuple(moments_of(results, MAX_MOMENTS)),
                         frozenset(meeting_key(s) for s in seen), period.label if period else "", accounts)
