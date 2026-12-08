"""What the CEO asked for: how each rep's calls are going, whether they follow up, and how prospects respond.

A call's account is the customer company on its invite (see `accounts_view`); a follow-up is the next visit
with the same account (a re-run of the call, or another call within 12 hours, is the same visit), counted by
`accounts_view.visits`. A call's follow-up is judged once its 14 days are up. Prospect sentiment and talk
leave colleagues out (see `account_people`). Pure: the web layer reads the stores and passes them in.
"""
from __future__ import annotations

import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta

from dialo_intel.account_people import is_colleague, prospect_labels, score_of
from dialo_intel.accounts_view import Account, MeetingFact, guest_names, guests, outside_domains, visits
from dialo_intel.analytics_view import Rep
from dialo_intel.stats_store import CachedStats

FOLLOW_UP_WINDOW = timedelta(days=14)
WAITING_FOR = timedelta(days=90)           # older single meetings are history, not a to-do
CALL_SORTS = ("calls", "customer", "hours", "length")


@dataclass(frozen=True)
class Call:
    """One analysed meeting, as the CEO's numbers count it."""
    fact: MeetingFact
    owner_id: int | None
    accounts: tuple[str, ...]              # customer domains on the invite
    customer: bool
    minutes: float | None
    prospect_labels: tuple[str, ...]       # positive / neutral / negative, colleagues left out
    prospect_share: int | None             # % of talk time
    prospect_questions: int | None
    follow_up: bool                        # an earlier meeting with one of its accounts exists
    gap: timedelta | None                  # until the next meeting with one of its accounts

    @property
    def when(self) -> datetime:
        return self.fact.when

    @property
    def prospect_score(self) -> int | None:
        return score_of(self.prospect_labels) if self.prospect_labels else None


@dataclass(frozen=True)
class RepCalls:
    user_id: int
    name: str
    calls: int
    customer_calls: int
    hours: float
    customer_hours: float
    avg_minutes: int | None


@dataclass(frozen=True)
class RepFollowUps:
    user_id: int
    name: str
    follow_up_calls: int
    rate: int | None                       # % followed up within 14 days, of the calls whose 14 days are up
    median_days: float | None
    waiting: int                           # accounts whose only meeting is over a week old


@dataclass(frozen=True)
class RepProspects:
    user_id: int
    name: str
    score: int | None
    label: str
    positive: int
    neutral: int
    negative: int
    share: int | None
    questions: float | None
    drops: int


@dataclass(frozen=True)
class Waiting:
    domain: str
    name: str
    days: int
    owner: str
    owner_id: int | None
    meeting_id: int | None


@dataclass(frozen=True)
class Drop:
    domain: str
    name: str
    before: str
    after: str
    owner: str
    owner_id: int | None
    meeting_id: int | None
    title: str
    before_score: int = 0
    after_score: int = 0


@dataclass(frozen=True)
class CeoTile:
    key: str
    label: str
    value: float | int | None
    delta: float | int | None
    unit: str
    note: str
    link: str
    up_is_good: bool = True


def mood_word(score: int | None) -> str:
    if score is None:
        return ""
    return "positive" if score >= 67 else "negative" if score <= 33 else "neutral"


# ---- one call --------------------------------------------------------------------------------------------
def _minutes(fact: MeetingFact, stats: CachedStats | None) -> float | None:
    ref = fact.stored.meeting
    if ref.started_at and ref.ended_at and ref.ended_at > ref.started_at:
        return (ref.ended_at - ref.started_at).total_seconds() / 60
    return stats.total_ms / 60_000 if stats else None


def _is_customer(fact: MeetingFact, accounts: tuple[str, ...]) -> bool:
    if guests(fact.row):
        return bool(accounts)
    return fact.stored.analysis.meeting_type.strip().lower() != "internal"


def _gaps(accounts: list[Account]) -> tuple[dict[int, timedelta], set[int]]:
    soonest: dict[int, timedelta] = {}
    later: set[int] = set()
    for account in accounts:
        for index, visit in enumerate(visits(account.meetings)):
            for mid in (m.meeting_id for m in visit.meetings if m.meeting_id is not None):
                if index:
                    later.add(mid)
                if visit.gap is not None and (mid not in soonest or visit.gap < soonest[mid]):
                    soonest[mid] = visit.gap
    return soonest, later


def calls_by_meeting(facts: list[MeetingFact], accounts: list[Account], colleagues,
                     stats: dict[int, CachedStats]) -> dict[int, Call]:
    """Every fact as a Call, keyed by meeting id. `accounts` must be built from the same facts."""
    soonest, later = _gaps(accounts)
    customers = {a.domain for a in accounts}        # the company's own domains never become accounts
    out: dict[int, Call] = {}
    for fact in facts:
        mid = fact.meeting_id
        if mid is None:
            continue
        cached = stats.get(mid)
        domains = tuple(d for d in _domains(fact) if d in customers)
        invited = guest_names(fact.row, domains)        # a customer who shares a colleague's first name
        prospects = [s for s in (cached.speakers if cached else ()) if not is_colleague(s.name, colleagues, invited)]
        out[mid] = Call(fact, fact.stored.meeting.owner_id, domains, _is_customer(fact, domains),
                        _minutes(fact, cached), prospect_labels(fact.stored, colleagues, invited),
                        sum(s.share for s in prospects) if cached and prospects else None,
                        sum(s.questions for s in prospects) if cached and prospects else None,
                        mid in later, soonest.get(mid))
    return out


def _domains(fact: MeetingFact) -> tuple[str, ...]:
    """The invite's customer domains; the account list decides which of them are customers."""
    return outside_domains(fact.row, frozenset())


# ---- follow-ups ------------------------------------------------------------------------------------------
def _judged(calls: list[Call], now: datetime) -> list[Call]:
    """Customer calls with an account whose 14 days are up by `now`, followed or not. Counting a younger call only
    once it has been followed would leave out exactly the ones still waiting, and lift the rate (to 100% on a
    7-day view)."""
    return [c for c in calls if c.accounts and now - c.when >= FOLLOW_UP_WINDOW]


def follow_up_rate(calls: list[Call], now: datetime) -> int | None:
    """% of the calls whose 14 days are up by `now` that were followed within them; None when there are none."""
    judged = _judged(calls, now)
    if not judged:
        return None
    followed = sum(1 for c in judged if c.gap is not None and c.gap <= FOLLOW_UP_WINDOW)
    return round(followed * 100 / len(judged))


def median_days(calls: list[Call]) -> float | None:
    gaps = [c.gap.total_seconds() / 86_400 for c in calls if c.accounts and c.gap is not None]
    return round(statistics.median(gaps), 1) if gaps else None


def waiting_accounts(accounts: list[Account], names: dict[int, str], now: datetime) -> list[Waiting]:
    """Accounts whose only meeting is over a week old (and not ancient), longest waiting first."""
    out = []
    for account in accounts:
        only = account.meetings[0]
        if account.awaiting_follow_up is not None and now - only.when <= WAITING_FOR:
            owner = only.stored.meeting.owner_id
            out.append(Waiting(account.domain, account.name, account.awaiting_follow_up,
                               names.get(owner, "A colleague"), owner, only.meeting_id))
    return sorted(out, key=lambda w: -w.days)


def dropped_accounts(accounts: list[Account], names: dict[int, str]) -> list[Drop]:
    """Accounts whose prospects sounded worse in the latest meeting than in the one before."""
    out = []
    for account in accounts:
        moods = account.prospect.by_meeting
        if account.prospect.dropped:
            latest = next((m for m in account.meetings if m.meeting_id == moods[-1].meeting_id), account.latest)
            owner = latest.stored.meeting.owner_id
            out.append(Drop(account.domain, account.name, moods[-2].label, moods[-1].label,
                            names.get(owner, "A colleague"), owner, moods[-1].meeting_id, moods[-1].title,
                            moods[-2].score, moods[-1].score))
    return out


# ---- per rep ----------------------------------------------------------------------------------------------
def _hours(calls: list[Call]) -> float:
    return round(sum(c.minutes or 0 for c in calls) / 60, 1)


def rep_calls(calls: list[Call], reps: list[Rep], sort: str = "calls") -> list[RepCalls]:
    rows = []
    for rep in reps:
        mine = [c for c in calls if c.owner_id == rep.engine_user_id]
        if not mine:
            continue
        timed = [c.minutes for c in mine if c.minutes is not None]
        customer = [c for c in mine if c.customer]
        rows.append(RepCalls(rep.user_id, rep.name, len(mine), len(customer), _hours(mine), _hours(customer),
                             round(sum(timed) / len(timed)) if timed else None))
    keys = {"customer": lambda r: r.customer_calls, "hours": lambda r: r.customer_hours,
            "length": lambda r: r.avg_minutes or 0}
    return sorted(rows, key=lambda r: (keys.get(sort, lambda x: x.calls)(r), r.calls), reverse=True)


def rep_follow_ups(calls: list[Call], reps: list[Rep], waiting: list[Waiting], now: datetime) -> list[RepFollowUps]:
    rows = []
    for rep in reps:
        mine = [c for c in calls if c.owner_id == rep.engine_user_id]
        if mine:
            rows.append(RepFollowUps(rep.user_id, rep.name, sum(1 for c in mine if c.follow_up),
                                     follow_up_rate(mine, now), median_days(mine),
                                     sum(1 for w in waiting if w.owner_id == rep.engine_user_id)))
    return sorted(rows, key=lambda r: (-1 if r.rate is None else r.rate, r.follow_up_calls), reverse=True)


def rep_prospects(calls: list[Call], reps: list[Rep], drops: list[Drop]) -> list[RepProspects]:
    rows = []
    for rep in reps:
        mine = [c for c in calls if c.owner_id == rep.engine_user_id]
        if not mine:
            continue
        scores = [c.prospect_score for c in mine if c.prospect_score is not None]
        labels = [label for c in mine for label in c.prospect_labels]
        shares = [c.prospect_share for c in mine if c.prospect_share is not None]
        asked = [c.prospect_questions for c in mine if c.prospect_questions is not None]
        score = round(sum(scores) / len(scores)) if scores else None
        pct = {k: round(labels.count(k) * 100 / len(labels)) if labels else 0 for k in ("positive", "neutral", "negative")}
        rows.append(RepProspects(rep.user_id, rep.name, score, mood_word(score), pct["positive"], pct["neutral"],
                                 pct["negative"], round(sum(shares) / len(shares)) if shares else None,
                                 round(sum(asked) / len(asked), 1) if asked else None,
                                 sum(1 for d in drops if d.owner_id == rep.engine_user_id)))
    return sorted(rows, key=lambda r: (-1 if r.score is None else r.score), reverse=True)


# ---- the summary strip ------------------------------------------------------------------------------------
def _prospect_avg(calls: list[Call]) -> int | None:
    scores = [c.prospect_score for c in calls if c.prospect_score is not None]
    return round(sum(scores) / len(scores)) if scores else None


def _change(now_value, before_value, had_before: bool):
    if not had_before or now_value is None or before_value is None:
        return None
    change = now_value - before_value
    return round(change, 1) if isinstance(change, float) else change


def _follow_up_note(rate: int | None, span: timedelta) -> str:
    """What the follow-up tile measures, and why it shows "—" when it can't say yet."""
    if rate is not None:
        return "met again within 14 days, of calls at least 14 days old"
    if span < FOLLOW_UP_WINDOW:
        return "a call counts once it is 14 days old: choose a longer period"
    return "no customer call in this period is 14 days old yet"


def ceo_tiles(current: list[Call], previous: list[Call], at_risk: int, at_risk_before: int,
              now: datetime, previous_end: datetime) -> list[CeoTile]:
    """Calls, customer hours, follow-up rate, prospect sentiment and deals at risk, each against the
    previous period of the same length. Each period's follow-ups are judged as of its own end."""
    had = bool(previous)
    hours = _hours([c for c in current if c.customer])
    hours_before = _hours([c for c in previous if c.customer])
    rate, rate_before = follow_up_rate(current, now), follow_up_rate(previous, previous_end)
    mood, mood_before = _prospect_avg(current), _prospect_avg(previous)
    return [
        CeoTile("calls", "Calls", len(current), _change(len(current), len(previous), had), "",
                f"{sum(1 for c in current if c.customer)} with customers", "meetings:all"),
        CeoTile("hours", "Customer hours", hours, _change(hours, hours_before, had), " h", "time in customer calls",
                "meetings:external"),
        CeoTile("follow_up", "Follow-up rate", rate, _change(rate, rate_before, had), "%",
                _follow_up_note(rate, now - previous_end), "#ceo-follow-ups"),
        CeoTile("prospect", "Prospect sentiment", mood, _change(mood, mood_before, had), "", mood_word(mood),
                "#ceo-prospects"),
        CeoTile("risk", "Deals at risk", at_risk, _change(at_risk, at_risk_before, had), "",
                "accounts Dialo marks at risk", "/accounts", up_is_good=False),
    ]
