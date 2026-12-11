"""Which notetaker joins which meeting.

Everyone's calendar meetings are planned rows in the engine, one per person. Each person picks a rule
(all meetings, only meetings with people outside the company, or only the ones they switch on) and can
switch any single meeting on or off.

When several colleagues want the same meeting, one notetaker joins: the one already chosen if that
person still wants it, else the earliest account. A person's row only stands down for a colleague they
can vouch for: the colleague's email is on that person's own copy of the invite (a copied guest list is
no proof). Anyone else's row stays armed, because two notetakers are better than a recording lost to a
fake calendar entry. The people who stand down are on the recorder's invite, so they get the recording
(see `sharing`).

The company's recording policy (`Policy`, set by an admin) comes first: a meeting it excludes, or one a guest asked
not to be recorded in, is recorded by nobody, whatever anyone's rule or switch says. It also gives the rule of people
who haven't chosen one, and can stop people choosing a wider rule than that.

Everything here is pure: the scheduler reads the engine, calls `plan`, and arms or disarms each row.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from dialo_intel.engine_client import parse_time

RULES = {
    "all": "All my meetings that have a Teams, Meet or Zoom link",
    "external": "Only meetings with people from outside the company",
    "manual": "Only the meetings I switch on",
}
DEFAULT_RULE = "all"
OCCURRENCE_WINDOW = timedelta(minutes=5)       # copies of one invite start at the same time
COVER_WINDOW = timedelta(minutes=60)           # a notetaker still in the room covers the sitting that's starting
FINISHED_WINDOW = timedelta(minutes=20)        # a notetaker that has left covers only its own sitting
EARLIEST = datetime.min.replace(tzinfo=timezone.utc)
TRUSTED_PLANS = ("calendar_managed", "calendar_sources", "sources")
LIVE_STATUSES = ("requested", "joining", "awaiting_admission", "active", "needs_help", "needs_human_help", "stopping")
PUBLIC_MAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "msn.com", "yahoo.com", "ymail.com",
    "icloud.com", "me.com", "mac.com", "aol.com", "proton.me", "protonmail.com", "gmx.com", "zoho.com", "mail.com",
    "yandex.com", "rediffmail.com",
})
RULE_WIDTH = {"manual": 0, "external": 1, "all": 2}     # how many meetings each rule records, narrowest first
POLICY_PREFIX = "Excluded by company policy"
OBJECTED = "A guest asked not to be recorded"
PRIVATE_MARKS = frozenset({"private", "confidential"})   # the invite's CLASS (or sensitivity) when it is private
CLASS_FIELDS = ("class", "classification", "sensitivity", "privacy")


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
    managed: bool = True          # the engine made it from the person's calendar (not planned by hand)
    title: str | None = None
    private: bool = False         # the invite is marked private (its CLASS), when the calendar says so


@dataclass(frozen=True)
class Notetaker:
    """A notetaker that is in a meeting now, or was in it and left (so another one shouldn't go)."""
    user_id: int
    platform: str
    native_id: str
    at: datetime | None
    attendees: tuple[str, ...]
    live: bool


@dataclass(frozen=True)
class Decision:
    row_id: int
    user_id: int
    record: bool                  # arm this row's notetaker
    reason: str
    recorder_id: int | None       # whose notetaker covers the meeting (None: nobody's)
    group: int = 0                # rows with the same group are copies of one meeting


def _data(row: dict) -> dict:
    data = row.get("data")
    return data if isinstance(data, dict) else {}


def _guests(data: dict) -> tuple[str, ...]:
    raw = data.get("attendees")
    people = raw if isinstance(raw, list) else []
    emails = (str(a.get("email") or "").strip().lower() for a in people
              if isinstance(a, dict) and str(a.get("partstat") or "").lower() != "declined")
    return tuple(e for e in emails if "@" in e)


def _link(row: dict) -> tuple[str, str]:
    platform = str(row.get("platform") or "").lower()
    native = str(row.get("native_meeting_id") or "")
    return (platform, native) if platform not in ("", "unknown") and native else ("", "")


def marked_private(data: dict) -> bool:
    """The calendar marks the invite private (CLASS:PRIVATE or CONFIDENTIAL, or a sensitivity of the same)."""
    return any(str(data.get(name) or "").strip().lower() in PRIVATE_MARKS for name in CLASS_FIELDS)


def planned_from_row(row: dict, user_id: int) -> Planned:
    data = _data(row)
    platform, native = _link(row)
    return Planned(row_id=int(row["id"]), user_id=user_id, platform=platform, native_id=native,
                   at=parse_time(data.get("scheduled_at") or row.get("start_time")), attendees=_guests(data),
                   armed=data.get("auto_join") is not False, pinned=bool(data.get("auto_join_user_set")),
                   managed=any(bool(data.get(k)) for k in TRUSTED_PLANS), title=data.get("title") or None,
                   private=marked_private(data))


def got_in(row: dict) -> bool:
    """The notetaker was admitted to the meeting: it is active now, or its history has an "active" step.
    (The engine's meeting list leaves the history out: read the meeting itself to know.)"""
    if str(row.get("status") or "").lower() == "active":
        return True
    steps = _data(row).get("status_transition")
    return isinstance(steps, list) and any(isinstance(s, dict) and str(s.get("to") or "").lower() == "active"
                                           for s in steps)


def notetaker_from_row(row: dict, user_id: int) -> Notetaker | None:
    """The row's notetaker, when it is in the meeting or was in it and left; None when it never got in."""
    status = str(row.get("status") or "").lower()
    live = status in LIVE_STATUSES
    if not (live or status == "completed") or not got_in(row):
        return None
    data = _data(row)
    platform, native = _link(row)
    if not native:
        return None
    return Notetaker(user_id=user_id, platform=platform, native_id=native,
                     at=parse_time(row.get("start_time")) or parse_time(data.get("scheduled_at")),
                     attendees=_guests(data), live=live)


def company_domains(configured, emails) -> frozenset[str]:
    """The company's email domains: the configured ones plus active accounts' (never public mail providers)."""
    found = {d.strip().lower() for d in configured if d and d.strip()}
    found |= {e.rsplit("@", 1)[1].strip().lower() for e in emails if e and "@" in e}
    return frozenset(found - PUBLIC_MAIL_DOMAINS)


def _inside(email: str, domains: frozenset[str]) -> bool:
    domain = email.rsplit("@", 1)[-1]
    return any(domain == d or domain.endswith("." + d) for d in domains)


def is_external(attendees, domains: frozenset[str]) -> bool | None:
    """True when someone from outside the company is invited; None when the invite lists nobody."""
    guests = [a for a in attendees if "@" in a]
    if not guests:
        return None
    return any(not _inside(g, domains) for g in guests)


def trusts(item: Planned, owner_email: str) -> bool:
    """Can this person vouch for a colleague's notetaker? Only if the colleague is on their own invite."""
    return bool(owner_email) and owner_email.lower() in item.attendees


def same_occurrence(stored_at, at: datetime | None) -> bool:
    """A switch or decision saved for `stored_at` belongs to the occurrence starting at `at`."""
    when = stored_at if isinstance(stored_at, datetime) else parse_time(stored_at)
    return when is not None and at is not None and abs(when - at) <= OCCURRENCE_WINDOW


def switch_for(switches: dict, item: Planned) -> bool | None:
    """The person's switch for this occurrence. A recurring row moves to the next occurrence, so a
    switch set for another start time doesn't apply."""
    found = switches.get((item.row_id, item.user_id))
    if found is None:
        return None
    record, at = found
    return bool(record) if same_occurrence(at, item.at) else None


def mentions(title: str, keyword: str) -> bool:
    """The title has the keyword as a word of its own ("HR" in "HR 1:1", not in "Three"), plural or not."""
    word = (keyword or "").strip().lower()
    pattern = rf"(?<![0-9a-z]){re.escape(word)}(?:s|es)?(?![0-9a-z])"
    return bool(word) and re.search(pattern, (title or "").lower()) is not None


@dataclass(frozen=True)
class Policy:
    """The company's recording policy, as an admin set it. The default keeps the rules as people chose them."""
    default_rule: str = DEFAULT_RULE           # the rule of people who haven't chosen one
    allow_wider: bool = True                   # people may choose a rule that records more than the default
    domains: frozenset[str] = frozenset()      # never record a meeting with an invitee at these domains
    emails: frozenset[str] = frozenset()       # ... or with these people invited
    keywords: tuple[str, ...] = ()             # ... or with one of these words in the title
    skip_private: bool = False                 # ... or an invite the calendar marks private

    @property
    def excludes_anything(self) -> bool:
        return bool(self.domains or self.emails or self.keywords or self.skip_private)

    def allows(self, rule: str) -> bool:
        """Whether a person may choose this rule."""
        return rule in RULES and (self.allow_wider or RULE_WIDTH[rule] <= RULE_WIDTH[self.default_rule])

    def rule_for(self, chosen: str | None) -> str:
        """The rule that applies to someone who chose `chosen` (None: they haven't chosen)."""
        rule = chosen if chosen in RULES else self.default_rule
        return rule if self.allows(rule) else self.default_rule

    def exclusion(self, item: Planned) -> tuple[str, str] | None:
        """(kind, why) when the policy excludes this meeting: kind names the list, for the audit log."""
        if self.skip_private and item.private:
            return "private invite", "the invite is marked private"
        if any(guest in self.emails for guest in item.attendees):
            return "do-not-record address", "someone on the do-not-record list is invited"
        domain = next((d for d in sorted(self.domains) if any(_inside(g, frozenset({d})) for g in item.attendees)), None)
        if domain:
            return "domain", f"someone from {domain} is invited"
        word = next((k for k in self.keywords if mentions(item.title or "", k)), None)
        return ("title keyword", f'the title mentions "{word}"') if word else None

    def excludes(self, item: Planned) -> str | None:
        """Why the policy excludes this meeting, in the words the calendar shows; None when it doesn't."""
        found = self.exclusion(item)
        return f"{POLICY_PREFIX}: {found[1]}" if found else None


def wants(rule: str, switch: bool | None, item: Planned, domains: frozenset[str], policy: Policy | None = None,
          objected: bool = False) -> tuple[bool, str]:
    """Whether this person wants a notetaker in this meeting, and why, in their words. A guest's objection and
    the company policy come before the person's own switch and rule."""
    if not item.native_id:
        return False, "No Teams, Google Meet or Zoom link in the invite"
    if objected:
        return False, OBJECTED
    excluded = policy.excludes(item) if policy is not None else None
    if excluded:
        return False, excluded
    if switch is not None:
        return switch, "You switched it on" if switch else "You switched it off"
    if not item.managed:
        return True, "You planned this notetaker yourself"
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
    """Group everyone's rows into meetings: the same link starting within a few minutes of the group's
    first row. A person is never twice in one meeting, so windows can't chain."""
    groups: list[list[Planned]] = []
    for item in sorted(items, key=lambda i: (i.platform, i.native_id, i.at is None, i.at or EARLIEST, i.user_id, i.row_id)):
        home = None
        if item.native_id and item.at is not None:
            home = next((g for g in groups if (g[0].platform, g[0].native_id) == (item.platform, item.native_id)
                         and g[0].at is not None and abs(item.at - g[0].at) < OCCURRENCE_WINDOW
                         and all(other.user_id != item.user_id for other in g)), None)
        if home is None:
            groups.append([item])
        else:
            home.append(item)
    return groups


def _cover(item: Planned, notetakers: list[Notetaker], emails: dict, now: datetime) -> Notetaker | None:
    for n in notetakers:
        if (n.platform, n.native_id) != (item.platform, item.native_id) or item.at is None:
            continue
        near = abs((n.at or now) - item.at) <= (COVER_WINDOW if n.live else FINISHED_WINDOW)
        if near and (n.user_id == item.user_id or trusts(item, emails.get(n.user_id, ""))):
            return n
    return None


def _chosen(group: list[Planned], wanting: list[Planned], previous: dict, unknown: frozenset[int]):
    """(row, user) of the notetaker that records: the previous choice while they still want it (or
    can't be read just now), else the earliest account. The row is None for an unreadable person."""
    by_user = {i.user_id: i for i in wanting}
    for item in group:
        earlier = previous.get(item.row_id)
        if earlier in by_user:
            return by_user[earlier], earlier
        if earlier is not None and earlier in unknown:
            return None, earlier
    first = min(wanting, key=lambda i: (i.user_id, i.row_id), default=None)
    return first, (first.user_id if first else None)


def _decide(item: Planned, wish: tuple[bool, str], cover, chosen, emails: dict, names: dict) -> Decision:
    record, reason = wish
    row, user = chosen
    if cover is not None:
        mine = cover.user_id == item.user_id
        who = "Your notetaker" if mine else f"{names.get(cover.user_id, 'A colleague')}'s notetaker"
        where = ("is already in this meeting" if cover.live else "was in this meeting") if mine else (
            "is in this meeting" if cover.live else "was in this meeting")
        return Decision(item.row_id, item.user_id, False, f"{who} {where}", cover.user_id)
    if row is not None and row.row_id == item.row_id:
        return Decision(item.row_id, item.user_id, True, reason, item.user_id)
    vouched = user is not None and trusts(item, emails.get(user, ""))
    if not vouched:
        return Decision(item.row_id, item.user_id, record, reason, item.user_id if record else None)
    who = names.get(user, "A colleague")
    if record:
        return Decision(item.row_id, item.user_id, False,
                        f"{who}'s notetaker records it (one notetaker per meeting); you get the recording too", user)
    return Decision(item.row_id, item.user_id, False,
                    f"{reason}. {who}'s notetaker records it, and you get the recording too", user)


def _objected(item: Planned, objections: frozenset) -> bool:
    """A guest objected to this occurrence: `objections` holds (row id, start time) pairs."""
    return any(row_id == item.row_id and same_occurrence(at, item.at) for row_id, at in objections)


def _wishes(group: list[Planned], rules: dict, switches: dict, domains: frozenset[str], policy: Policy,
            objections: frozenset) -> dict[int, tuple[bool, str]]:
    """Each row's wish. An objection or a policy exclusion on any copy of the invite holds for the whole meeting."""
    objected = any(_objected(i, objections) for i in group)
    excluded = next((why for why in (policy.excludes(i) for i in group) if why), None)
    wishes = {}
    for i in group:
        wish = wants(policy.rule_for(rules.get(i.user_id)), switch_for(switches, i), i, domains, policy, objected)
        wishes[i.row_id] = (False, excluded) if wish[0] and excluded else wish
    return wishes


def plan(items: list[Planned], *, rules: dict[int, str], switches: dict, domains: frozenset[str],
         notetakers: list[Notetaker], previous: dict[int, int], unknown_users: frozenset[int],
         emails: dict[int, str], names: dict[int, str], now: datetime, policy: Policy | None = None,
         objections: frozenset = frozenset()) -> list[Decision]:
    """One decision per row. Rows that vouch for each other share one armed notetaker."""
    decisions: list[Decision] = []
    policy = policy or Policy()
    for index, group in enumerate(occurrences(items)):
        wishes = _wishes(group, rules, switches, domains, policy, objections)
        covers = {i.row_id: _cover(i, notetakers, emails, now) for i in group}
        wanting = [i for i in group if wishes[i.row_id][0] and covers[i.row_id] is None]
        chosen = _chosen(group, wanting, previous, unknown_users)
        decisions += [replace(_decide(i, wishes[i.row_id], covers[i.row_id], chosen, emails, names), group=index)
                      for i in group]
    return decisions
