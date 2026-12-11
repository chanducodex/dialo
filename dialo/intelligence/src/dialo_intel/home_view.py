"""Home ("your day"): the greeting, today's calls, what needs attention, and the week so far.

Pure functions over the person's planned meetings and the meeting reports they may see.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo

from dialo_intel.accounts_view import MeetingFact, action_key, is_known
from dialo_intel.engine_client import meeting_ref, platform_name
from dialo_intel.models import ActionItem, StoredAnalysis

ATTENTION_DAYS = 21
WEEK = timedelta(days=7)
LOW_SCORE = 50


@dataclass(frozen=True)
class Attention:
    stored: StoredAnalysis
    reason: str
    weight: int                  # higher needs attention sooner


@dataclass(frozen=True)
class Week:
    meetings: int
    average_score: int | None
    positive_share: int | None   # % of meetings with positive sentiment
    open_actions: int


def greeting(local_now: datetime) -> str:
    hour = local_now.hour
    if 5 <= hour < 12:
        return "Good morning"
    if 12 <= hour < 17:
        return "Good afternoon"
    return "Good evening" if 17 <= hour < 22 else "Hello"


def gmt_label(local_now: datetime) -> str:
    """'GMT+8', 'GMT+5:30', 'GMT' from the local UTC offset."""
    offset = local_now.utcoffset()
    minutes = int(offset.total_seconds() // 60) if offset is not None else 0
    if minutes == 0:
        return "GMT"
    sign, minutes = ("+" if minutes > 0 else "-"), abs(minutes)
    return f"GMT{sign}{minutes // 60}" + (f":{minutes % 60:02d}" if minutes % 60 else "")


def first_name(display_name: str) -> str:
    """'jane.doe' or 'Jane Doe' -> 'Jane'."""
    word = re.split(r"[\s._-]+", (display_name or "").strip())[0] if display_name else ""
    return word[:1].upper() + word[1:] if word else "there"


def _when(stored: StoredAnalysis) -> datetime:
    return stored.meeting.started_at or stored.analyzed_at


def recent_reports(analyses: list[StoredAnalysis], now: datetime, days: int) -> list[StoredAnalysis]:
    since = now - timedelta(days=days)
    return [s for s in analyses if _when(s) >= since]


def attention(analyses: list[StoredAnalysis], now: datetime, limit: int = 5) -> list[Attention]:
    """Recent meetings that need a follow-up: negative sentiment, a low lead score, or open risks."""
    found = []
    for stored in recent_reports(analyses, now, ATTENTION_DAYS):
        a = stored.analysis
        if a.meeting_type == "internal":
            continue
        reasons, weight = [], 0
        if a.sentiment.overall == "negative":
            reasons, weight = [*reasons, "negative sentiment"], weight + 3
        if a.lead_score.score < LOW_SCORE:
            reasons, weight = [*reasons, f"lead score {a.lead_score.score}"], weight + 2
        if a.risk_flags:
            reasons, weight = [*reasons, a.risk_flags[0].flag], weight + len(a.risk_flags)
        if reasons:
            found.append(Attention(stored, "; ".join(reasons), weight))
    return sorted(found, key=lambda f: (-f.weight, -_when(f.stored).timestamp()))[:limit]


def week(analyses: list[StoredAnalysis], now: datetime) -> Week:
    recent = recent_reports(analyses, now, WEEK.days)
    if not recent:
        return Week(0, None, None, 0)
    scores = [s.analysis.lead_score.score for s in recent]
    positive = sum(1 for s in recent if s.analysis.sentiment.overall == "positive")
    return Week(meetings=len(recent), average_score=round(sum(scores) / len(scores)),
                positive_share=round(positive * 100 / len(recent)),
                open_actions=sum(len(s.analysis.action_items) for s in recent))


def latest(analyses: list[StoredAnalysis], limit: int = 5) -> list[StoredAnalysis]:
    return sorted(analyses, key=lambda s: _when(s).timestamp(), reverse=True)[:limit]


def split_today(items: list[dict], local_now: datetime) -> tuple[list[dict], list[dict]]:
    """Upcoming calendar meetings: (today's, the next few after today)."""
    today = [i for i in items if i["at"] is not None and i["at"].astimezone(local_now.tzinfo).date() == local_now.date()]
    later = [i for i in items if i not in today and i["at"] is not None][:3]
    return today, later


# ---- is the notetaker really watching the calendar? -------------------------------------------------------
@dataclass(frozen=True)
class CalendarStatus:
    tone: str                    # "ok" (green) or "warn" (amber)
    text: str
    href: str = ""
    link_text: str = ""


def calendar_status(connected: bool, auto_join: bool, can_connect: bool, bot_name: str) -> CalendarStatus | None:
    """Green only while a calendar is connected AND the notetaker joins its meetings by itself. None for people
    who have no calendar of their own to connect, so Home says nothing about one."""
    if not can_connect:
        return None
    if not connected:
        return CalendarStatus("warn", "Not watching your calendar", "/calendar", "Connect it")
    if not auto_join:
        return CalendarStatus("warn", f"{bot_name} joins only the meetings you switch on", "/calendar", "Change the rule")
    return CalendarStatus("ok", f"{bot_name} is watching your calendar")


# ---- due dates said in a call -----------------------------------------------------------------------------
WEEKDAYS = {"monday": 0, "mon": 0, "tuesday": 1, "tue": 1, "tues": 1, "wednesday": 2, "wed": 2, "thursday": 3,
            "thu": 3, "thur": 3, "thurs": 3, "friday": 4, "fri": 4, "saturday": 5, "sat": 5, "sunday": 6, "sun": 6}
MONTHS = {name: number for number, names in enumerate((
    ("january", "jan"), ("february", "feb"), ("march", "mar"), ("april", "apr"), ("may",), ("june", "jun"),
    ("july", "jul"), ("august", "aug"), ("september", "sep", "sept"), ("october", "oct"), ("november", "nov"),
    ("december", "dec")), start=1) for name in names}
_MONTH = "|".join(sorted(MONTHS, key=len, reverse=True))
_WEEKDAY = "|".join(sorted(WEEKDAYS, key=len, reverse=True))
ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
MONTH_DAY = re.compile(rf"\b({_MONTH})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\b")
DAY_MONTH = re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?({_MONTH})\b")
SAME_DAY = re.compile(r"\b(today|tonight|asap|immediately|eod|end of (?:the )?day|within the hour|"
                      r"this (?:morning|afternoon|evening)|in (?:an|\d+) hours?)\b")
IN_DAYS = re.compile(r"\bin (\d{1,3}) (day|week)s?\b")
WEEKDAY = re.compile(rf"\b({_WEEKDAY})\b")
END_OF_WEEK = re.compile(r"\b(end of (?:the |this )?week|eow)\b")


def _day(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def parse_due(said: str, base: date) -> date | None:
    """The date a due phrase means when it was said on `base` ('Friday', 'tomorrow', 'Dec 15', 'in 2 weeks').
    None when it names no date ('Q2', 'when budget is approved', 'not stated')."""
    text = " ".join((said or "").lower().split())
    if not text:
        return None
    if found := ISO.search(text):
        return _day(*(int(g) for g in found.groups()))
    named, day_month = MONTH_DAY.search(text), DAY_MONTH.search(text)
    if named or day_month:
        month, number = ((MONTHS[named.group(1)], int(named.group(2))) if named
                         else (MONTHS[day_month.group(2)], int(day_month.group(1))))
        due = _day(base.year, month, number)
        if due is not None and due < base - timedelta(days=183):
            due = _day(base.year + 1, month, number)
        return due
    if SAME_DAY.search(text):
        return base
    if "tomorrow" in text:
        return base + timedelta(days=1)
    if found := IN_DAYS.search(text):
        return base + timedelta(days=int(found.group(1)) * (7 if found.group(2) == "week" else 1))
    if found := WEEKDAY.search(text):
        ahead = (WEEKDAYS[found.group(1)] - base.weekday()) % 7 or 7
        return base + timedelta(days=ahead + (7 if re.search(r"\bnext\b", text) else 0))
    if END_OF_WEEK.search(text):
        return base + timedelta(days=(4 - base.weekday()) % 7)
    if "next week" in text:
        return base + timedelta(days=7)
    return None


# ---- my open promises -------------------------------------------------------------------------------------
PROMISE_DAYS = 30                # a promise from a call older than this drops off Home (ticked-off ones go at once)
SELLER_WORDS = ("atlas",)
SELLER_LABELS = frozenset({"atlas", "atlas systems", "atlas team", "we", "us", "me", "i", "our team", "team", "rep"})


@dataclass(frozen=True)
class Promise:
    stored: StoredAnalysis
    item: ActionItem
    due: date | None
    overdue: bool
    label: str                   # "Overdue by 4 days", "Due today", "Due Tue 15 Dec", "No date"
    state: str                   # overdue | soon | later | none
    key: str = ""                # its action key, for the tick box (accounts_view.action_key)

    @property
    def meeting_id(self) -> int | None:
        return self.stored.meeting.meeting_id

    @property
    def title(self) -> str:
        return self.stored.meeting.title or "Meeting"


def is_mine(owner: str, display_name: str) -> bool:
    """An action item's owner is this person: a generic seller label ('Atlas', 'we') or their own name. A customer
    ('Sam (Acme Health)'), a colleague ('Ben Kumar (Atlas)') or nobody isn't."""
    text = (owner or "").strip().lower()
    inner = " ".join(re.findall(r"\(([^)]*)\)", text))
    bare = re.sub(r"\([^)]*\)", "", text).strip(" -,:;")
    if not bare or (inner and not any(word in inner for word in SELLER_WORDS)):
        return False
    if bare in SELLER_LABELS:
        return True
    first = (display_name or "").strip().lower()
    first = re.split(r"[\s._-]+", first)[0] if first else ""
    return bool(first) and first in re.findall(r"[a-z']+", bare)


def _due_label(due: date | None, said: str, today: date) -> tuple[str, str]:
    if due is None:
        return ("No date" if not is_known(said) else f"Due {said.strip()}"), "none"
    gap = (due - today).days
    if gap < 0:
        return f"Overdue by {-gap} day{'' if gap == -1 else 's'}", "overdue"
    if gap == 0:
        return "Due today", "soon"
    if gap == 1:
        return "Due tomorrow", "soon"
    return f"Due {due:%a} {due.day} {due:%b}", "later"


def promises(analyses: list[StoredAnalysis], owner_id: int | None, display_name: str, today: date, limit: int = 5,
             tz: tzinfo | None = None, done: frozenset[str] = frozenset()) -> list[Promise]:
    """This person's own open follow-up items from their own recent meetings: overdue first (the most overdue
    first), then by due date, then the ones with no date (newest meeting first). `done` holds the action keys
    people ticked off (FollowUpStore.done_keys), which are no longer open."""
    found, seen = [], set()
    for stored in sorted(analyses, key=lambda s: _when(s), reverse=True):
        said_on = _when(stored).astimezone(tz).date() if tz else _when(stored).date()
        if stored.meeting.owner_id != owner_id or (today - said_on).days > PROMISE_DAYS:
            continue
        for item in stored.analysis.action_items:
            task, key = " ".join(item.task.lower().split()), action_key(MeetingFact(stored=stored, row=None), item)
            if not task or task in seen or key in done or not is_mine(item.owner, display_name):
                continue
            seen.add(task)
            due = parse_due(item.due, said_on)
            label, state = _due_label(due, item.due, today)
            found.append(Promise(stored, item, due, state == "overdue", label, state, key))
    rank = {"overdue": 0, "soon": 1, "later": 1, "none": 2}
    found.sort(key=lambda p: (rank[p.state], p.due or date.max, -_when(p.stored).timestamp()))
    return found[:limit]


# ---- next best actions ------------------------------------------------------------------------------------
FOLLOW_UP_DAYS = 4               # a customer call this recent should have its follow-up sent
QUIET_DAYS = 14                  # no meeting this long with an account that has a deal
FORGOTTEN_DAYS = 120             # ...but a deal this old is not a nudge any more
STUCK_DAYS = 3
MAX_ACTIONS, PER_KIND = 4, 2


@dataclass(frozen=True)
class Action:
    kind: str                    # overdue | follow-up | quiet | failed | analysing | no-recording
    label: str
    text: str
    detail: str
    href: str
    meeting_id: int | None = None    # a follow-up's meeting, for its Dismiss button


@dataclass(frozen=True)
class Stuck:
    meeting_id: int
    title: str
    state: str                   # analysing | failed | no-recording


def _ago(when: datetime, now: datetime) -> str:
    days = (now - when).days
    return "today" if days < 1 else ("yesterday" if days == 1 else f"{days} days ago")


def overdue_actions(found: list[Promise]) -> list[Action]:
    late = [p for p in found if p.overdue]
    if not late:
        return []
    first, more = late[0], len(late) - 1
    detail = f"{first.label} · {first.title}" + (f" · {more} more overdue" if more else "")
    return [Action("overdue", "Overdue", first.item.task, detail, f"/meetings/{first.meeting_id}")]


def follow_up_actions(analyses: list[StoredAnalysis], sent_ids, now: datetime) -> list[Action]:
    """Customer calls from the last few days whose follow-up the rep hasn't marked as sent or dismissed (`sent_ids`,
    FollowUpStore.settled_follow_ups): the draft is ready to review and send from their own mail app."""
    recent = [s for s in recent_reports(analyses, now, FOLLOW_UP_DAYS)
              if s.analysis.meeting_type != "internal" and s.meeting.meeting_id is not None
              and s.meeting.meeting_id not in sent_ids and s.analysis.follow_up_email.body.strip()]
    recent.sort(key=lambda s: _when(s), reverse=True)
    return [Action("follow-up", "Follow-up", f"Review the follow-up for {s.meeting.title or 'a customer call'}",
                   f"{_ago(_when(s), now)} · not marked as sent", f"/emails/customer/{s.meeting.meeting_id}",
                   s.meeting.meeting_id)
            for s in recent]


def quiet_account_actions(accounts, now: datetime, skip=frozenset()) -> list[Action]:
    """Accounts with a deal and no meeting for a couple of weeks (and none booked: `skip` holds their domains)."""
    quiet = [(a, (now - a.last_met).days) for a in accounts if a.deal_ids and a.domain not in skip]
    quiet = [(a, days) for a, days in quiet if QUIET_DAYS <= days <= FORGOTTEN_DAYS]
    return [Action("quiet", "Gone quiet", f"No meeting with {a.name} lately",
                   f"{days} days since you last met · there is a deal", f"/accounts/{a.domain}")
            for a, days in sorted(quiet, key=lambda pair: pair[1])]


def stuck_meetings(rows: list[dict], analysed, busy, failures, now: datetime) -> list[Stuck]:
    """Meetings with no notes yet: being analysed, an analysis that failed, or a recording that never came through."""
    found = []
    for row in rows:
        ref = meeting_ref(row)
        if ref.meeting_id is None or ref.meeting_id in analysed:
            continue
        title = ref.title or f"{platform_name(ref.platform) or 'Meeting'} meeting"
        happened = ref.ended_at or ref.started_at
        if ref.meeting_id in busy:
            state = "analysing"
        elif ref.meeting_id in failures:
            state = "failed"
        elif (row.get("status") or "").lower() == "failed" and happened is not None \
                and now - happened <= timedelta(days=STUCK_DAYS):
            state = "no-recording"
        else:
            continue
        found.append(Stuck(int(ref.meeting_id), title, state))
    return found


def stuck_actions(stuck: list[Stuck]) -> list[Action]:
    out = [Action("failed", "Analysis failed", f"{s.title}: the notes couldn't be written", "Open it to try again",
                  f"/meetings/{s.meeting_id}") for s in stuck if s.state == "failed"]
    out += [Action("analysing", "Analysing", f"{s.title} is being written up", "The notes appear on the meeting soon",
                   f"/meetings/{s.meeting_id}") for s in stuck if s.state == "analysing"]
    lost = [s for s in stuck if s.state == "no-recording"]
    if lost:
        text = (f"{lost[0].title} has no recording" if len(lost) == 1
                else f"{len(lost)} recordings didn't come through")
        out.append(Action("no-recording", "Not recorded", text, "The notetaker couldn't record it",
                          f"/meetings/{lost[0].meeting_id}"))
    return out


def next_actions(overdue: list[Action], follow_ups: list[Action], quiet: list[Action], stuck: list[Action],
                 limit: int = MAX_ACTIONS) -> list[Action]:
    """Up to `limit` actions, most pressing kind first and at most two of a kind, unless there is room left over."""
    groups = [overdue, follow_ups, quiet, stuck]
    first = [a for group in groups for a in group[:PER_KIND]]
    rest = [a for group in groups for a in group[PER_KIND:]]
    return (first + rest)[:limit]
