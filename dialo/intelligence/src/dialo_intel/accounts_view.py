"""Accounts: the customer companies Dialo has met, built from analysed meetings and their invites.

A meeting belongs to a company when someone from that company's email domain was invited (the
company's own domains and public mail domains don't count). An account merges what its meetings
learned: MEDDICC (the latest known answer per letter, with the meeting it came from), the score and
sentiment trend, risks and buying signals with their quotes, the customer's people, and the next
steps. The prep brief is in `account_prep`, people and moods in `account_people`. Pure: no I/O.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from dialo_intel.engine_client import parse_time
from dialo_intel.account_people import (MOOD_SCORE, MeetingMood, ProspectMood, mentions,
                                        prospect_labels, score_of)
from dialo_intel.meeting_extras_view import REPEAT_WINDOW
from dialo_intel.meeting_view import stored_title
from dialo_intel.models import ActionItem, StoredAnalysis

PUBLIC_MAIL = frozenset({"gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "msn.com",
                         "yahoo.com", "icloud.com", "me.com", "aol.com", "proton.me", "protonmail.com"})
UNKNOWN = frozenset({"", "-", "—", "n/a", "na", "none", "unknown", "unclear", "tbd", "not stated", "not mentioned",
                     "not discussed", "not identified", "not known", "not specified"})
MEDDICC = (
    ("metrics", "M", "Metrics", "What would success look like in numbers, for example hours saved or backlog cleared?"),
    ("economic_buyer", "E", "Economic buyer", "Who signs off the budget for this, and can we meet them?"),
    ("decision_criteria", "D", "Decision criteria", "What will you compare the options on when you choose?"),
    ("decision_process", "D", "Decision process", "What are the steps, and who is involved, between now and a signature?"),
    ("identify_pain", "I", "Identified pain", "What happens if this problem isn't solved this quarter?"),
    ("champion", "C", "Champion", "Who on your side wants this most and will push it internally?"),
    ("competition", "C", "Competition", "Who else are you looking at, or would you build this yourselves?"),
)
ROLE_LETTERS = (("economic_buyer", "Economic buyer"), ("champion", "Champion"))
RECENT = 3                       # meetings whose risks and signals still count as open
LIST_CAP = 6
FOLLOW_UP_WAIT_DAYS = 7          # after this long without a second meeting, the account is waiting
SAME_VISIT = timedelta(hours=12) # a meeting sooner than this after a visit began is part of it, not a follow-up


@dataclass(frozen=True)
class MeetingFact:
    """One analysed meeting, with its engine row (for the invite) and the HubSpot deal it was sent to."""
    stored: StoredAnalysis
    row: dict | None
    deal_id: str | None = None

    @property
    def meeting_id(self) -> int | None:
        return self.stored.meeting.meeting_id

    @property
    def when(self) -> datetime:
        data = (self.row or {}).get("data") or {}
        return (self.stored.meeting.started_at or parse_time(data.get("scheduled_at"))
                or self.stored.analyzed_at)

    @property
    def title(self) -> str:
        return stored_title(self.stored)


@dataclass(frozen=True)
class Visit:
    """One conversation with an account: a meeting with its re-runs (a dropped call re-joined, "Send mine anyway")
    and anything else that starts less than 12 hours after it."""
    meetings: tuple[MeetingFact, ...]        # oldest first
    gap: timedelta | None                    # until the next visit (the follow-up); None while there is none

    @property
    def when(self) -> datetime:
        return self.meetings[0].when


@dataclass(frozen=True)
class Letter:
    key: str
    letter: str
    label: str
    text: str                    # "" when no meeting has answered it yet
    meeting_id: int | None
    title: str
    when: datetime | None
    question: str                # what to ask next when it's a gap

    @property
    def known(self) -> bool:
        return bool(self.text)


@dataclass(frozen=True)
class Point:
    """A risk or buying signal, with the words that show it."""
    label: str
    quote: str
    meeting_id: int | None
    title: str


@dataclass(frozen=True)
class Stakeholder:
    email: str
    name: str
    role: str
    sentiment: str
    meetings: int
    last_met: datetime | None


@dataclass(frozen=True)
class TrendPoint:
    when: datetime
    lead: int
    sentiment: int


@dataclass(frozen=True)
class Health:
    label: str                   # On track / Needs attention / At risk
    tone: str                    # good / warn / bad
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class Account:
    domain: str
    name: str
    meetings: tuple[MeetingFact, ...]        # newest first
    owners: tuple[str, ...]
    deal_ids: tuple[str, ...]
    letters: tuple[Letter, ...]
    trend: tuple[TrendPoint, ...]            # oldest first
    health: Health
    risks: tuple[Point, ...]
    signals: tuple[Point, ...]
    stakeholders: tuple[Stakeholder, ...]
    prospect: ProspectMood
    awaiting_follow_up: int | None = None    # days since the only meeting, once it's over a week

    @property
    def follow_ups(self) -> int:
        return len(visits(self.meetings)) - 1

    @property
    def days_to_follow_up(self) -> int | None:
        gap = visits(self.meetings)[0].gap
        return gap.days if gap is not None else None

    @property
    def latest(self) -> MeetingFact:
        return self.meetings[0]

    @property
    def last_met(self) -> datetime:
        return self.latest.when

    @property
    def coverage(self) -> int:
        return sum(1 for letter in self.letters if letter.known)

    @property
    def lead_change(self) -> int | None:
        return self.trend[-1].lead - self.trend[-2].lead if len(self.trend) > 1 else None

    @property
    def top_risk(self) -> str:
        return self.risks[0].label if self.risks else ""

    @property
    def next_steps(self) -> tuple[str, ...]:
        return tuple(self.latest.stored.analysis.next_steps)

    @property
    def action_items(self) -> tuple[tuple[MeetingFact, ActionItem], ...]:
        return tuple((m, item) for m in self.meetings[:2] for item in m.stored.analysis.action_items)


# ---- small helpers ----------------------------------------------------------------------------------
def domain_of(email: str) -> str:
    return email.rsplit("@", 1)[1].strip().lower() if "@" in (email or "") else ""


def own_domains(configured, emails) -> frozenset[str]:
    """The company's own domains: configured ones and every Dialo account's, never public mail."""
    found = {d.strip().lower() for d in configured if d and d.strip()} | {domain_of(e) for e in emails}
    return frozenset(d for d in found if d and d not in PUBLIC_MAIL)


def _inside(domain: str, own: frozenset[str]) -> bool:
    return any(domain == d or domain.endswith("." + d) for d in own)


def guests(row: dict | None) -> list[dict]:
    attendees = ((row or {}).get("data") or {}).get("attendees") or []
    return [a for a in attendees if isinstance(a, dict) and "@" in str(a.get("email") or "")
            and str(a.get("partstat") or "").lower() != "declined"]


def outside_domains(row: dict | None, own: frozenset[str]) -> tuple[str, ...]:
    """The customer companies on a meeting's invite, in invite order."""
    found: list[str] = []
    for guest in guests(row):
        domain = domain_of(str(guest["email"]))
        if domain and domain not in PUBLIC_MAIL and not _inside(domain, own) and domain not in found:
            found.append(domain)
    return tuple(found)


def account_name(domain: str) -> str:
    return domain.split(".")[0].replace("-", " ").replace("_", " ").title()


def is_known(text: str) -> bool:
    cleaned = " ".join((text or "").lower().replace(".", " ").split())
    return not (cleaned in UNKNOWN or cleaned.startswith(("not ", "no ", "none ")))


# ---- building an account ----------------------------------------------------------------------------
def _letters(meetings: tuple[MeetingFact, ...]) -> tuple[Letter, ...]:
    out = []
    for key, letter, label, question in MEDDICC:
        source = next((m for m in meetings if is_known(getattr(m.stored.analysis.meddicc, key))), None)
        text = getattr(source.stored.analysis.meddicc, key).strip() if source else ""
        out.append(Letter(key, letter, label, text, source.meeting_id if source else None,
                          source.title if source else "", source.when if source else None, question))
    return tuple(out)


def _points(meetings: tuple[MeetingFact, ...], attr: str, label_attr: str) -> tuple[Point, ...]:
    seen: set[str] = set()
    out: list[Point] = []
    for m in meetings[:RECENT]:
        for item in getattr(m.stored.analysis, attr):
            label = getattr(item, label_attr).strip()
            if label and label.lower() not in seen:
                seen.add(label.lower())
                out.append(Point(label, item.quote, m.meeting_id, m.title))
    return tuple(out[:LIST_CAP])


def _stakeholders(meetings: tuple[MeetingFact, ...], domain: str, letters: tuple[Letter, ...]) -> tuple[Stakeholder, ...]:
    roles = {key: next(l.text for l in letters if l.key == key) for key, _label in ROLE_LETTERS}
    people: dict[str, Stakeholder] = {}
    for m in reversed(meetings):                     # oldest first, so later meetings update
        heard = {s.speaker: s.label for s in m.stored.analysis.sentiment.per_speaker}
        for guest in guests(m.row):
            email = str(guest["email"]).strip().lower()
            if domain_of(email) != domain:
                continue
            before = people.get(email)
            name = str(guest.get("name") or (before.name if before else "") or email.split("@")[0])
            role = next((label for key, label in ROLE_LETTERS if mentions(roles[key], name)), "")
            mood = next((label for speaker, label in heard.items() if mentions(speaker, name)),
                        before.sentiment if before else "")
            people[email] = Stakeholder(email, name, role, mood, (before.meetings if before else 0) + 1, m.when)
    return tuple(sorted(people.values(), key=lambda p: (p.role == "", p.name.lower())))


def guest_names(row: dict | None, domains) -> tuple[str, ...]:
    """The names and emails of an invite's guests from these companies: whom a speaker's first name may mean."""
    return tuple(text for g in guests(row) if domain_of(str(g["email"])) in domains
                 for text in (str(g.get("name") or ""), str(g["email"])) if text)


def _prospect(meetings: tuple[MeetingFact, ...], colleagues, own: frozenset[str]) -> ProspectMood:
    moods = []
    for m in reversed(meetings):
        labels = prospect_labels(m.stored, colleagues, guest_names(m.row, outside_domains(m.row, own)))
        if labels:
            moods.append(MeetingMood(m.meeting_id, m.title, m.when,
                                     score_of(labels), labels))
    every = [l for m in moods for l in m.labels]
    share = {k: round(100 * every.count(k) / len(every)) if every else 0 for k in MOOD_SCORE}
    return ProspectMood(share["positive"], share["neutral"], share["negative"], len(every), tuple(moods))


def _health(trend: tuple[TrendPoint, ...], latest: MeetingFact, coverage: int, prospect: ProspectMood,
            waiting: int | None) -> Health:
    score = trend[-1].lead
    reasons: list[str] = []
    at_risk = False
    if prospect.dropped:
        reasons.append(f"Prospect sentiment dropped since the last meeting ({prospect.by_meeting[-2].label} "
                       f"to {prospect.latest})")
        at_risk = at_risk or prospect.latest == "negative"
    if waiting is not None:
        reasons.append(f"No follow-up meeting in {waiting} days")
    if score < 40:
        reasons.append(f"Lead score is only {score}")
        at_risk = True
    if len(trend) > 1 and score - trend[-2].lead <= -15:
        reasons.append(f"Lead score fell from {trend[-2].lead} to {score}")
        at_risk = True
    if latest.stored.analysis.sentiment.overall.strip().lower() == "negative":
        reasons.append("The last meeting was negative")
        at_risk = True
    risks = len(latest.stored.analysis.risk_flags)
    if risks >= 3:
        reasons.append(f"{risks} risks raised in the last meeting")
    if coverage <= 2:
        reasons.append(f"Only {coverage} of 7 MEDDICC letters are known")
    if at_risk:
        return Health("At risk", "bad", tuple(reasons))
    if reasons:
        return Health("Needs attention", "warn", tuple(reasons))
    return Health("On track", "good", (f"Lead score {score}", f"{coverage} of 7 MEDDICC letters known"))


def _name_from_titles(domain: str, meetings: tuple[MeetingFact, ...]) -> str:
    """'Northwind Health' for northwindhealth.example when a meeting title spells it out, else from the domain."""
    label = re.sub(r"[^a-z0-9]", "", domain.split(".")[0])
    for m in meetings:
        words = re.findall(r"[A-Za-z0-9&']+", m.title)
        for start in range(len(words)):
            joined = ""
            for end in range(start, len(words)):
                joined += re.sub(r"[^a-z0-9]", "", words[end].lower())
                if joined == label:
                    return " ".join(words[start:end + 1])
                if not label.startswith(joined):
                    break
    return account_name(domain)


def same_run(a: MeetingFact, b: MeetingFact) -> bool:
    """One meeting recorded twice: the same platform and meeting id within REPEAT_WINDOW (the notetaker
    re-joining a dropped call, "Send mine anyway", or a colleague's notetaker in it too)."""
    one, other = a.stored.meeting, b.stored.meeting
    return ((one.platform.lower(), one.native_id) == (other.platform.lower(), other.native_id)
            and abs(a.when - b.when) <= REPEAT_WINDOW)


def _folded(meetings) -> list[tuple[MeetingFact, ...]]:
    """Meetings, oldest first, folded into visits: a re-run of a meeting in the visit, or anything less than
    SAME_VISIT after the visit began, joins it."""
    groups: list[list[MeetingFact]] = []
    for m in sorted(meetings, key=lambda m: m.when):
        if groups and (m.when - groups[-1][0].when < SAME_VISIT or any(same_run(m, seen) for seen in groups[-1])):
            groups[-1].append(m)
        else:
            groups.append([m])
    return [tuple(group) for group in groups]


def visits(meetings) -> tuple[Visit, ...]:
    """An account's meetings as visits, oldest first, each with the time until the next one: a follow-up is the
    next visit, so a re-run or a second call the same day never counts as one. The one place follow-ups are counted."""
    folded = _folded(meetings)
    return tuple(Visit(group, folded[i + 1][0].when - group[0].when if i + 1 < len(folded) else None)
                 for i, group in enumerate(folded))


def _waiting(meetings: tuple[MeetingFact, ...], now: datetime) -> int | None:
    seen = visits(meetings)
    if len(seen) != 1:
        return None
    days = (now - seen[0].when).days
    return days if days > FOLLOW_UP_WAIT_DAYS else None


def _account(domain: str, facts: list[MeetingFact], names: dict[int, str], colleagues, now: datetime,
             own: frozenset[str]) -> Account:
    meetings = tuple(sorted(facts, key=lambda m: m.when, reverse=True))
    letters = _letters(meetings)
    prospect, waiting = _prospect(meetings, colleagues, own), _waiting(meetings, now)
    trend = tuple(TrendPoint(m.when, m.stored.analysis.lead_score.score, m.stored.analysis.sentiment.score)
                  for m in reversed(meetings))
    owners = tuple(dict.fromkeys(names.get(m.stored.meeting.owner_id, "A colleague") for m in meetings))
    deals = tuple(dict.fromkeys(m.deal_id for m in meetings if m.deal_id))
    return Account(domain=domain, name=_name_from_titles(domain, meetings), meetings=meetings, owners=owners,
                   deal_ids=deals,
                   letters=letters, trend=trend,
                   health=_health(trend, meetings[0], sum(1 for l in letters if l.known), prospect, waiting),
                   risks=_points(meetings, "risk_flags", "flag"), signals=_points(meetings, "buying_signals", "signal"),
                   stakeholders=_stakeholders(meetings, domain, letters), prospect=prospect,
                   awaiting_follow_up=waiting)


def build_accounts(facts: list[MeetingFact], own: frozenset[str], names: dict[int, str], colleagues=(),
                   now: datetime | None = None) -> list[Account]:
    """Every customer company in these meetings, most recently met first. `colleagues` are the company's
    people (Dialo users' names): their voices don't count as the prospect's."""
    grouped: dict[str, list[MeetingFact]] = {}
    for fact in facts:
        for domain in outside_domains(fact.row, own):
            grouped.setdefault(domain, []).append(fact)
    at = now or datetime.now(timezone.utc)
    accounts = [_account(domain, group, names, tuple(colleagues), at, own) for domain, group in grouped.items()]
    return sorted(accounts, key=lambda a: a.last_met, reverse=True)


def find_account(accounts: list[Account], domain: str) -> Account | None:
    return next((a for a in accounts if a.domain == (domain or "").lower()), None)


# ---- drawing ----------------------------------------------------------------------------------------
def sparkline(values: list[int], width: int = 240, height: int = 48) -> str:
    """SVG polyline points for 0–100 values across the box."""
    if not values:
        return ""
    if len(values) == 1:
        return f"{width / 2:.1f},{height - values[0] / 100 * height:.1f}"
    step = width / (len(values) - 1)
    return " ".join(f"{i * step:.1f},{height - v / 100 * height:.1f}" for i, v in enumerate(values))


# ---- the trend chart --------------------------------------------------------------------------------
CHART_W, CHART_H = 320, 110
_PLOT = (12, 12, 276, 98)          # left, top, right, bottom of the drawing area; labels sit in the margin to its right
MIN_SPAN = 24                      # the chart never shows less than this many score points, so noise isn't drawn as a swing
LABEL_GAP = 12                     # two value labels at the right edge keep at least this far apart


@dataclass(frozen=True)
class ChartPoint:
    x: float
    y: float
    value: int
    when: datetime


@dataclass(frozen=True)
class ChartSeries:
    key: str                       # lead / mood
    name: str
    points: tuple[ChartPoint, ...]
    words: str                     # "Lead score up 12 since the first call"
    label_y: float                 # where the latest value is written

    @property
    def latest(self) -> int:
        return self.points[-1].value

    @property
    def path(self) -> str:
        return " ".join(f"{p.x:.1f},{p.y:.1f}" for p in self.points)


@dataclass(frozen=True)
class TrendChart:
    width: int
    height: int
    series: tuple[ChartSeries, ...]
    since: datetime
    until: datetime


def trend_words(name: str, values: list[int]) -> str:
    """The change from the first call to the latest, in plain words."""
    change = values[-1] - values[0]
    if change == 0:
        return f"{name} unchanged at {values[-1]} since the first call"
    return f"{name} {'up' if change > 0 else 'down'} {abs(change)} since the first call"


def _axis(values: list[int]) -> tuple[float, float]:
    """The score range the chart shows: the data with a little room, at least MIN_SPAN wide, inside 0 to 100."""
    low, high = min(values), max(values)
    pad = max(5.0, (high - low) * 0.15)
    low, high = low - pad, high + pad
    if high - low < MIN_SPAN:
        middle = (low + high) / 2
        low, high = middle - MIN_SPAN / 2, middle + MIN_SPAN / 2
    if low < 0:
        low, high = 0.0, high - low
    if high > 100:
        low, high = max(0.0, low - (high - 100)), 100.0
    return low, high


def _spread(first: float, second: float) -> tuple[float, float]:
    """Two label heights, pushed apart (the higher one up, the lower one down) when they would touch."""
    gap = LABEL_GAP - abs(first - second)
    if gap <= 0:
        return first, second
    push = gap / 2
    return (first - push, second + push) if first <= second else (first + push, second - push)


def trend_chart(trend: tuple[TrendPoint, ...]) -> TrendChart | None:
    """Lead score and sentiment as points joined by lines, with the latest value labelled; None below two meetings."""
    if len(trend) < 2:
        return None
    left, top, right, bottom = _PLOT
    lead_values, mood_values = [t.lead for t in trend], [t.sentiment for t in trend]
    low, high = _axis(lead_values + mood_values)
    step = (right - left) / (len(trend) - 1)

    def place(values: list[int]) -> tuple[ChartPoint, ...]:
        return tuple(ChartPoint(left + i * step, top + (high - v) / (high - low) * (bottom - top), v, t.when)
                     for i, (v, t) in enumerate(zip(values, trend)))

    lead, mood = place(lead_values), place(mood_values)
    lead_y, mood_y = _spread(lead[-1].y + 4, mood[-1].y + 4)
    return TrendChart(CHART_W, CHART_H, (
        ChartSeries("lead", "Lead score", lead, trend_words("Lead score", lead_values), lead_y),
        ChartSeries("mood", "Sentiment", mood, trend_words("Sentiment", mood_values), mood_y)),
        trend[0].when, trend[-1].when)


# ---- suggested questions ----------------------------------------------------------------------------
@dataclass(frozen=True)
class Suggestion:
    label: str                     # the chip
    question: str                  # what it asks


def _short(text: str, limit: int) -> str:
    text = " ".join((text or "").split()).rstrip(".")
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(",;:- ") + "…"


def suggested_questions(account: Account, count: int = 3) -> tuple[Suggestion, ...]:
    """Questions worth asking about this account, from its open risk, its next step and its competition; when
    the reports hold fewer than `count` of those, general ones about the account fill the row."""
    found: list[Suggestion] = []
    if account.risks:
        risk = _short(account.risks[0].label, 80)
        found.append(Suggestion(f"Risk: {_short(risk, 52)}",
                                f"How serious is the risk “{risk}”, and what should we do about it?"))
    if account.next_steps:
        step = _short(account.next_steps[0], 120)
        found.append(Suggestion(f"Next step: {_short(step, 48)}", f"What still has to happen on this next step: {step}?"))
    rival = next((l.text for l in account.letters if l.key == "competition" and l.known), "")
    if rival:
        rival = _short(rival, 120)
        found.append(Suggestion(f"Competition: {_short(rival, 46)}",
                                f"What have they said about their other options ({rival}), and how do we compare?"))
    for label, question in (("What they need most", f"What does {account.name} need most from us?"),
                            ("What we promised", f"What have we promised {account.name}, and is it done?"),
                            ("Who decides", f"Who decides at {account.name}, and have we met them?")):
        if len(found) < count:
            found.append(Suggestion(label, question))
    return tuple(found[:count])


# ---- action items -----------------------------------------------------------------------------------
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_MONTH = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_DAY = r"(\d{1,2})(?:st|nd|rd|th)?"
_YEAR = r"(?:,?\s+(\d{4}))?"
MONTH_FIRST = re.compile(rf"\b{_MONTH}\s+{_DAY}\b{_YEAR}")
DAY_FIRST = re.compile(rf"\b{_DAY}\s+(?:of\s+)?{_MONTH}{_YEAR}")
ISO_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
SAME_DAY = ("today", "tonight", "within the hour", "end of day", "end of the day", "eod", "this afternoon")


def _calendar_date(text: str, meeting_day: date) -> date | None:
    """A date written out ('2026-12-04', 'Dec 9', '9th of December 2027'); a missing year is the next one that
    isn't long before the meeting."""
    if match := ISO_DATE.search(text):
        return date(int(match[1]), int(match[2]), int(match[3]))
    if match := MONTH_FIRST.search(text):
        month, day, year = match[1], match[2], match[3]
    elif match := DAY_FIRST.search(text):
        day, month, year = match[1], match[2], match[3]
    else:
        return None
    number = MONTHS.index(month) + 1
    if year:
        return date(int(year), number, int(day))
    found = date(meeting_day.year, number, int(day))
    return found if found >= meeting_day - timedelta(days=60) else date(meeting_day.year + 1, number, int(day))


def due_date(said: str, meeting_day: date) -> date | None:
    """The date a due date said in a call means, when it names one: a written date, a weekday (the first one after
    the meeting), 'tomorrow' or 'today'; None for 'soon', 'not stated' and the like."""
    text = " ".join((said or "").lower().split())
    try:
        written = _calendar_date(text, meeting_day)
    except ValueError:
        return None                                          # 'Feb 30'
    if written is not None:
        return written
    if "tomorrow" in text:
        return meeting_day + timedelta(days=1)
    if any(word in text for word in SAME_DAY):
        return meeting_day
    for index, name in enumerate(WEEKDAYS):
        if re.search(rf"\b{name}\b", text):
            return meeting_day + timedelta(days=(index - meeting_day.weekday()) % 7 or 7)
    return None


def action_key(meeting: MeetingFact, item: ActionItem) -> str:
    """A stable name for one action item: the same meeting, owner and task always give the same key."""
    task = " ".join(item.task.lower().split())
    said = f"{meeting.stored.meeting.meeting_id or meeting.title}\x00{item.owner.strip().lower()}\x00{task}"
    return hashlib.sha256(said.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class ActionRow:
    key: str
    meeting: MeetingFact
    item: ActionItem
    due_on: date | None            # the date the due words mean, when they name one
    overdue: bool
    done: bool


def action_rows(account: Account, done: frozenset[str], today: date, zone=None) -> tuple[ActionRow, ...]:
    """The account's action items: open overdue ones first (oldest due first), then open ones by due date, then
    those with no date, and the done ones last. Due words are read against the meeting's day in `zone`, the
    reader's (the server's when None)."""
    rows = []
    for meeting, item in account.action_items:
        key = action_key(meeting, item)
        due_on = due_date(item.due, (meeting.when.astimezone(zone) if zone else meeting.when.astimezone()).date())
        finished = key in done
        rows.append(ActionRow(key, meeting, item, due_on, due_on is not None and due_on < today and not finished,
                              finished))
    place = {id(r): n for n, r in enumerate(rows)}
    return tuple(sorted(rows, key=lambda r: (r.done, not r.overdue, r.due_on is None, r.due_on or date.max,
                                             place[id(r)])))
