"""Weekly digest: what happened in the last seven days of analysed meetings."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo

from dialo_intel.accounts_view import MeetingFact, action_key, due_date
from dialo_intel.models import ActionItem, StoredAnalysis
from dialo_intel.user_tz import as_datetime, server_zone

UNASSIGNED = "Unassigned"
NOT_STATED = frozenset({"", "-", "—", "n/a", "na", "none", "unknown", "tbd", "not stated", "unassigned"})


@dataclass(frozen=True)
class Owed:
    """One open action item, with the date its due words mean and whether that date has passed."""
    stored: StoredAnalysis
    item: ActionItem
    due_on: date | None
    overdue: bool


@dataclass(frozen=True)
class OwnerGroup:
    owner: str
    rows: tuple[Owed, ...]
    overdue: int
    mine: bool


@dataclass
class Digest:
    since: datetime
    until: datetime
    meetings: list[StoredAnalysis] = field(default_factory=list)
    action_items: list[tuple[StoredAnalysis, ActionItem]] = field(default_factory=list)
    top_risks: list[tuple[str, int]] = field(default_factory=list)
    hottest: list[StoredAnalysis] = field(default_factory=list)

    @property
    def meeting_count(self) -> int:
        return len(self.meetings)

    def action_keys(self) -> list[str]:
        """The `accounts_view.action_key` of every action item here, to ask which are done."""
        return [action_key(MeetingFact(stored=a, row=None), item) for a, item in self.action_items]

    def grouped_actions(self, mine: str = "", today: date | None = None,
                        zone: tzinfo | None = None) -> tuple[OwnerGroup, ...]:
        """The open action items by owner: the person's own first, then owners with overdue items, then the
        most to do; inside a group overdue items first (oldest due first), then dated, then undated. Days are
        counted in `zone`, the reader's (the server's when None)."""
        zone = zone or server_zone()
        return group_actions(self.action_items, mine, today or datetime.now(zone).date(), zone)


def _norm(text: str) -> str:
    return " ".join((text or "").lower().split())


def _is_mine(owner: str, mine: str) -> bool:
    """The owner is the person: their full name (with anything after it, like a company) or just their first name
    (3+ letters). A surname alone, or a first name inside a longer description, is not enough."""
    name, who = _norm(mine), _norm(owner)
    if not name or not who:
        return False
    first = name.split()[0]
    return who == name or who.startswith(name + " ") or (len(first) >= 3 and who == first)


def _owed(stored: StoredAnalysis, item: ActionItem, today: date, zone: tzinfo | None) -> Owed:
    """The due words read against the meeting's own day in the reader's zone ('today' in a call at 01:30 in India
    is that Indian day)."""
    when = as_datetime(stored.meeting.started_at or stored.analyzed_at)
    due_on = due_date(item.due, when.astimezone(zone or server_zone()).date())
    return Owed(stored, item, due_on, due_on is not None and due_on < today)


def group_actions(items: list[tuple[StoredAnalysis, ActionItem]], mine: str, today: date,
                  zone: tzinfo | None = None) -> tuple[OwnerGroup, ...]:
    grouped: dict[str, tuple[str, list[Owed]]] = {}
    for stored, item in items:
        key = _norm(item.owner)
        key = "" if key in NOT_STATED else key
        shown, rows = grouped.setdefault(key, (item.owner.strip() if key else UNASSIGNED, []))
        rows.append(_owed(stored, item, today, zone))
    groups = []
    for key, (shown, rows) in grouped.items():
        order = {id(r): n for n, r in enumerate(rows)}
        ranked = tuple(sorted(rows, key=lambda r: (not r.overdue, r.due_on is None, r.due_on or date.max, order[id(r)])))
        groups.append(OwnerGroup(shown, ranked, sum(1 for r in rows if r.overdue), bool(key) and _is_mine(shown, mine)))
    return tuple(sorted(groups, key=lambda g: (not g.mine, -g.overdue, -len(g.rows), g.owner.lower())))


def build_digest(analyses: list[StoredAnalysis], now: datetime | None = None, days: int = 7,
                 done: frozenset[str] = frozenset()) -> Digest:
    """The last `days` of reports. `done` holds the action keys (`accounts_view.action_key`) people ticked off."""
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    recent = sorted((a for a in analyses if since <= a.analyzed_at <= now),
                    key=lambda a: a.analyzed_at, reverse=True)
    risks = Counter(flag.flag.lower().strip() for a in recent for flag in a.analysis.risk_flags)
    return Digest(
        since=since, until=now, meetings=recent,
        action_items=[(a, item) for a in recent for item in a.analysis.action_items
                      if action_key(MeetingFact(stored=a, row=None), item) not in done],
        top_risks=risks.most_common(5),
        hottest=sorted(recent, key=lambda a: a.analysis.lead_score.score, reverse=True)[:5],
    )
