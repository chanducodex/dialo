"""Which notetaker joins which meeting.

Everyone's calendar meetings are planned rows in the engine, one per person. Each person picks a rule
(all meetings, only meetings with people outside the company, or only the ones they switch on) and can
switch any single meeting on or off. When several colleagues want the same meeting, exactly one
notetaker joins: the one already chosen if that person still wants it, else the earliest account. The
others still get the recording, because they were in the meeting (see `sharing`).

Everything here is pure: the scheduler reads the engine, calls `plan`, and arms or disarms each row.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from dialo_intel.engine_client import parse_time

RULES = {
    "all": "All my meetings that have a Teams, Meet or Zoom link",
    "external": "Only meetings with people from outside the company",
    "manual": "Only the meetings I switch on",
}
DEFAULT_RULE = "all"
OCCURRENCE_WINDOW = timedelta(minutes=30)      # two calendars' copies of one meeting start together
LIVE_WINDOW = timedelta(hours=3)               # a notetaker in the room now covers this sitting only
EARLIEST = datetime.min.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class Planned:
    """One person's planned calendar meeting, as the engine holds it."""
    row_id: int
    user_id: int                  # the Dialo account whose calendar it is
    platform: str
    native_id: str                # "" when the invite has no meeting link
    at: datetime | None
    attendees: tuple[str, ...]    # lower-case emails of invitees who haven't declined
    armed: bool                   # the engine will send a notetaker when it starts
    pinned: bool                  # set per meeting (by Dialo), so calendar sync leaves it alone


@dataclass(frozen=True)
class Decision:
    row_id: int
    user_id: int
    record: bool                  # arm this row's notetaker
    reason: str
    recorder_id: int | None       # whose notetaker covers the meeting (None: nobody's)


def planned_from_row(row: dict, user_id: int) -> Planned:
    data = row.get("data") or {}
    platform = (row.get("platform") or "").lower()
    native = str(row.get("native_meeting_id") or "")
    guests = tuple(str(a.get("email") or "").strip().lower() for a in data.get("attendees") or []
                   if isinstance(a, dict) and str(a.get("partstat") or "").lower() != "declined")
    return Planned(row_id=int(row["id"]), user_id=user_id,
                   platform=platform if native and platform not in ("", "unknown") else "",
                   native_id=native if platform not in ("", "unknown") else "",
                   at=parse_time(data.get("scheduled_at") or row.get("start_time")),
                   attendees=tuple(g for g in guests if "@" in g), armed=data.get("auto_join") is not False,
                   pinned=bool(data.get("auto_join_user_set")))


def company_domains(configured, emails) -> frozenset[str]:
    """The company's email domains: the configured ones plus everyone who has a Dialo account."""
    found = {d.strip().lower() for d in configured if d and d.strip()}
    found |= {e.rsplit("@", 1)[1].strip().lower() for e in emails if e and "@" in e}
    return frozenset(found)


def _inside(email: str, domains: frozenset[str]) -> bool:
    domain = email.rsplit("@", 1)[-1]
    return any(domain == d or domain.endswith("." + d) for d in domains)


def is_external(attendees, domains: frozenset[str]) -> bool | None:
    """True when someone from outside the company is invited; None when the invite lists nobody."""
    guests = [a for a in attendees if "@" in a]
    if not guests:
        return None
    return any(not _inside(g, domains) for g in guests)


def wants(rule: str, switch: bool | None, item: Planned, domains: frozenset[str]) -> tuple[bool, str]:
    """Whether this person wants a notetaker in this meeting, and why, in their words."""
    if not item.native_id:
        return False, "No Teams, Google Meet or Zoom link in the invite"
    if switch is not None:
        return switch, "You switched it on" if switch else "You switched it off"
    if rule == "manual":
        return False, "Your rule: only the meetings you switch on"
    if rule == "external":
        outside = is_external(item.attendees, domains)
        if outside is None:
            return False, ("Dialo can't see who's invited, so it can't tell if this is external. "
                           "Publish your calendar with all details.")
        return (True, "People from outside the company are invited") if outside else (
            False, "An internal meeting, and your rule records only meetings with outside guests")
    return True, "Your rule: all your meetings"


def occurrences(items: list[Planned]) -> list[list[Planned]]:
    """Group everyone's rows into meetings: the same link at (about) the same time."""
    groups: list[list[Planned]] = []
    for item in sorted(items, key=lambda i: (i.platform, i.native_id, i.at is None, i.at or EARLIEST)):
        last = groups[-1][-1] if groups else None
        same = (last is not None and item.native_id and (last.platform, last.native_id) == (item.platform, item.native_id)
                and last.at is not None and item.at is not None and abs(item.at - last.at) <= OCCURRENCE_WINDOW)
        if same:
            groups[-1].append(item)
        else:
            groups.append([item])
    return groups


def _covered_now(group: list[Planned], live: set[tuple[str, str]], now: datetime) -> bool:
    first = group[0]
    return ((first.platform, first.native_id) in live and first.at is not None
            and abs(first.at - now) <= LIVE_WINDOW)


def _recorder(wanting: dict[int, Planned], earlier: list[int], unknown: frozenset[int]) -> int | None:
    for previous in earlier:
        if previous in wanting or previous in unknown:
            return previous               # keep the chosen notetaker; never double up while we can't see them
    return min(wanting) if wanting else None


def plan(items: list[Planned], *, rules: dict[int, str], switches: dict[int, bool], domains: frozenset[str],
         live: set[tuple[str, str]], previous: dict[int, int], unknown_users: frozenset[int],
         names: dict[int, str], now: datetime) -> list[Decision]:
    """One decision per row: at most one armed row per meeting."""
    decisions: list[Decision] = []
    for group in occurrences(items):
        wishes = {i.row_id: wants(rules.get(i.user_id, DEFAULT_RULE), switches.get(i.row_id), i, domains)
                  for i in group}
        if _covered_now(group, live, now):
            decisions += [Decision(i.row_id, i.user_id, False, "A Dialo notetaker is already in this meeting", None)
                          for i in group]
            continue
        wanting = {i.user_id: i for i in group if wishes[i.row_id][0]}
        earlier = [previous[i.row_id] for i in group if previous.get(i.row_id) is not None]
        chosen = _recorder(wanting, earlier, unknown_users)
        armed_row = wanting[chosen].row_id if chosen in wanting else None    # one row, even if it's in two calendars
        for i in group:
            record, reason = wishes[i.row_id]
            mine = i.row_id == armed_row
            if chosen is not None and chosen != i.user_id:
                who = names.get(chosen, "A colleague")
                reason = (f"{who}'s notetaker records it (one notetaker per meeting); you get the recording too"
                          if record else f"{reason}. {who}'s notetaker records it, and you get the recording too")
            decisions.append(Decision(i.row_id, i.user_id, mine, reason, chosen))
    return decisions
