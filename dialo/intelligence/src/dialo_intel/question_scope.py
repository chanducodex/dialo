"""What a question to Dialo AI names besides its words: a period ("last week", "in June") and accounts ("Acme").

`key_terms` gives the words worth searching for; `period_in` the days the question is about, as whole days in the
person's own time zone; `named_domains` the customer accounts it names, from the accounts the person can see. Each
of these only ever narrows: a question that names nothing is about every meeting the person may see.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable

MAX_TERMS = 12
MIN_ACCOUNT_NAME = 3
WORD = re.compile(r"[^\W_]+", re.UNICODE)
DOMAIN = re.compile(r"\b[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+\b")
MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
          "november", "december")
UNITS = {"day": 1, "days": 1, "week": 7, "weeks": 7, "month": 30, "months": 30}
PERIOD_WORDS = frozenset({"today", "yesterday", "this", "last", "past", "previous", "since", "during", "week", "weeks",
                          "month", "months", "quarter", "year", "days", "day", *MONTHS})
COMMON = frozenset("""
a about above after again against all also am an and any anyone anything are as ask asked at be been before being
between both but by can could did do does doing done down during each either else ever every few for from further get
gets got had has have having he her here hers him his how i if in into is it its itself just let lets like ll me
mention mentioned mentions more most my no nor not now of off on once one only or other our out over own please re
said say says see show should so some still such tell than that the their theirs them then there these they thing
things this those through to too under until up us very was we were what when where which while who whom whose why
will with within would you your yours s t d m ve n
""".split())
NUMBER = re.compile(r"\d+")


@dataclass(frozen=True)
class Period:
    start: datetime               # inclusive, UTC
    end: datetime                 # exclusive, UTC
    label: str                    # the words the question used: "last week"

    def holds(self, when: datetime | None) -> bool:
        return when is not None and self.start <= when.astimezone(timezone.utc) < self.end


def key_terms(question: str, limit: int = MAX_TERMS) -> tuple[str, ...]:
    """The question's searchable words, lower case and in order, without common words, the words of a period and
    numbers on their own."""
    found: list[str] = []
    for word in WORD.findall((question or "").lower()):
        if word in COMMON or word in PERIOD_WORDS or NUMBER.fullmatch(word) or len(word) < 2 or word in found:
            continue
        found.append(word)
    return tuple(found[:limit])


# ---- periods ---------------------------------------------------------------------------------------------------
def _day(now: datetime, days_back: int = 0) -> datetime:
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return start - timedelta(days=days_back)


def _month_start(year: int, month: int, tz) -> datetime:
    year, month = year + (month - 1) // 12, (month - 1) % 12 + 1
    return datetime(year, month, 1, tzinfo=tz)


def _utc(start: datetime, end: datetime, label: str) -> Period:
    return Period(start.astimezone(timezone.utc), end.astimezone(timezone.utc), label)


def _named_day(text: str, now: datetime) -> Period | None:
    today = _day(now)
    if re.search(r"\btoday\b", text):
        return _utc(today, today + timedelta(days=1), "today")
    if re.search(r"\byesterday\b", text):
        return _utc(today - timedelta(days=1), today, "yesterday")
    return None


def _this_or_last(text: str, now: datetime) -> Period | None:
    match = re.search(r"\b(this|last|previous|past) (week|month|quarter|year)\b", text)
    if not match:
        return None
    back, unit = int(match.group(1) != "this"), match.group(2)
    tz = now.tzinfo
    if unit == "week":
        start = _day(now, now.weekday()) - timedelta(weeks=back)
        return _utc(start, start + timedelta(weeks=1), match.group(0))
    size = {"month": 1, "quarter": 3, "year": 12}[unit]
    first = (now.month - 1) // size * size + 1 if unit != "year" else 1
    start = _month_start(now.year, first - back * size, tz)
    return _utc(start, _month_start(start.year, start.month + size, tz), match.group(0))


def _last_n(text: str, now: datetime) -> Period | None:
    match = re.search(r"\b(?:last|past|previous) (\d{1,3}) (days?|weeks?|months?)\b", text)
    if not match:
        return None
    days = int(match.group(1)) * UNITS[match.group(2)]
    today = _day(now)
    return _utc(today - timedelta(days=days - 1), today + timedelta(days=1), match.group(0))


def _since_date(text: str, now: datetime) -> Period | None:
    match = re.search(r"\b(since|from|on) (\d{4})-(\d{2})-(\d{2})\b", text)
    if not match:
        return None
    try:
        day = datetime(int(match.group(2)), int(match.group(3)), int(match.group(4)), tzinfo=now.tzinfo)
    except ValueError:
        return None
    end = day + timedelta(days=1) if match.group(1) == "on" else _day(now) + timedelta(days=1)
    return _utc(day, end, match.group(0))


def _month(text: str, now: datetime) -> Period | None:
    """'in June', 'during March', 'since May', 'June 2026'. A month name needs one of those around it ('may' is
    usually a verb), and a month still to come this year means last year's."""
    names = "|".join(MONTHS)
    match = (re.search(rf"\b(in|during|since) ({names})(?: (\d{{4}}))?\b", text)
             or re.search(rf"\b()({names}) (\d{{4}})\b", text))
    if not match:
        return None
    month = MONTHS.index(match.group(2)) + 1
    year = int(match.group(3)) if match.group(3) else now.year - (month > now.month)
    start = _month_start(year, month, now.tzinfo)
    since = match.group(1) == "since"
    end = _day(now) + timedelta(days=1) if since else _month_start(year, month + 1, now.tzinfo)
    named = f"{match.group(2).title()} {year}"                         # "June 2026", whatever the question wrote
    return _utc(start, end, f"since {named}" if since else named)


def period_in(question: str, now: datetime) -> Period | None:
    """The days the question is about, or None. `now` is in the person's own zone, so 'today' is their today."""
    text = " ".join((question or "").lower().split())
    for rule in (_named_day, _last_n, _this_or_last, _since_date, _month):
        found = rule(text, now)
        if found is not None:
            return found
    return None


# ---- accounts --------------------------------------------------------------------------------------------------
def _name_words(domain: str) -> tuple[str, ...]:
    """'initech-health.example.test' -> ('initech', 'health'): the words of the account's name."""
    return tuple(WORD.findall(domain.split(".")[0].lower()))


def named_domains(question: str, known: Iterable[str]) -> tuple[str, ...]:
    """The known accounts (customer email domains) the question names: the domain itself, or the account's name
    as whole words ('Acme' for acme.example.test, 'Initech Health' for initech-health.example.test). An account
    whose name is a question word or a period word is named only by its domain."""
    text = (question or "").lower()
    words = " ".join(WORD.findall(text))
    written = set(DOMAIN.findall(text))
    found: list[str] = []
    for domain in dict.fromkeys(d.lower() for d in known if d):
        name = " ".join(_name_words(domain))
        plain = name in COMMON or name in PERIOD_WORDS          # 'today.example.test' isn't named by "today"
        if domain in written or (len(name) >= MIN_ACCOUNT_NAME and not plain
                                 and re.search(rf"\b{re.escape(name)}\b", words)):
            found.append(domain)
    return tuple(found)
