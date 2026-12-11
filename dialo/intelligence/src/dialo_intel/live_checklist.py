"""Live notes' "Still to cover": the MEDDICC topics the account's earlier meetings left unanswered, as a checklist.

A topic ticks itself when the live notes' latest pass shows it was discussed, and a person may tick or hide one
by hand (kept for this meeting only, see `LiveNotesStore.marks`). Pure: the web layer passes the prep brief
(`account_prep.prep_brief`), the covered topics and the person's marks.

Beside it, the call's agenda works the same way (items tick from the notes' `agenda_covered`, and by hand under
keys `agenda-<agenda_key>`), with timekeeping from the invite's scheduled end (`timekeeping`). Items, like topics,
only move forward: the notes keep what they covered (`live_pass.keep_settled`), and a hand mark always wins.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Mapping

from dialo_intel.account_prep import Prep
from dialo_intel.agenda import agenda_key, invite_agenda, scheduled_end, scheduled_start
from dialo_intel.timekeeping import Timing, timing

NO_HISTORY = "No earlier meetings with this account, so nothing is pre-filled."
ALL_ANSWERED = "Earlier meetings already answered every topic on the list."
MARKS = ("ticked", "hidden")
ACTIONS = {"tick": "ticked", "hide": "hidden", "untick": None, "show": None}      # what each button sets


@dataclass(frozen=True)
class Topic:
    key: str
    letter: str
    label: str
    question: str
    state: str                     # open | auto (the notes cover it) | ticked (by hand) | hidden


@dataclass(frozen=True)
class Checklist:
    kind: str                      # history: built from earlier meetings; none: there are none to build from
    account: str
    topics: tuple[Topic, ...]

    @property
    def shown(self) -> tuple[Topic, ...]:
        return tuple(t for t in self.topics if t.state != "hidden")

    @property
    def hidden(self) -> tuple[Topic, ...]:
        return tuple(t for t in self.topics if t.state == "hidden")

    @property
    def total(self) -> int:
        return len(self.shown)

    @property
    def done(self) -> int:
        return sum(1 for t in self.shown if t.state in ("auto", "ticked"))

    @property
    def message(self) -> str:
        """The calm line shown instead of a list."""
        if self.kind == "none":
            return NO_HISTORY
        return "" if self.topics else ALL_ANSWERED


def _state(key: str, covered: frozenset[str], marks: Mapping[str, str]) -> str:
    mark = marks.get(key)
    if mark in MARKS:
        return mark
    return "auto" if key in covered else "open"


def build_checklist(prep: Prep, covered: frozenset[str], marks: Mapping[str, str]) -> Checklist:
    """The topics still to cover in this meeting. Without an account there is no history, so nothing is filled in
    (an internal meeting, or customers Dialo hasn't met, look the same: a first meeting)."""
    if prep.account is None:
        return Checklist("none", "", ())
    topics = tuple(Topic(g.key, g.letter, g.label, g.question, _state(g.key, covered, marks)) for g in prep.gaps)
    return Checklist("history", prep.account.name, topics)


# ---- the agenda beside it, with timekeeping ---------------------------------------------------------------------
AGENDA_PREFIX = "agenda-"          # an agenda item's checklist key: the prefix and its `agenda.agenda_key`


@dataclass(frozen=True)
class CallPlan:
    """What the call is meant to cover and when it ends: the invite's agenda, else the prep brief's topics."""
    items: tuple[str, ...]
    source: str                    # invite | suggested | "" (nothing to go on)
    start: datetime | None
    end: datetime | None

    @property
    def keys(self) -> frozenset[str]:
        return frozenset(item_key(item) for item in self.items)


@dataclass(frozen=True)
class AgendaList(Checklist):
    timing: Timing | None = None

    @property
    def message(self) -> str:
        return ""


def item_key(item: str) -> str:
    return AGENDA_PREFIX + agenda_key(item)


def call_plan(row: dict, prep: Prep) -> CallPlan:
    """The plan for a call from its invite and this reader's prep brief (the brief's topics only without an agenda)."""
    invited = invite_agenda(row)
    items, source = (invited, "invite") if invited else (tuple(prep.agenda), "suggested" if prep.agenda else "")
    return CallPlan(items, source, scheduled_start(row), scheduled_end(row))


def build_agenda(plan: CallPlan, covered: frozenset[str], marks: Mapping[str, str], now: datetime) -> AgendaList:
    """The agenda as a checklist (`covered`: item keys the live notes covered) with where the call is against time:
    the nudge past halfway lists the items still open, in order."""
    topics = tuple(Topic(item_key(item), str(n), item, "", _state(item_key(item), covered, marks))
                   for n, item in enumerate(plan.items, start=1))
    still_open = tuple(t.label for t in topics if t.state == "open")
    return AgendaList(plan.source, "", topics, timing(plan.start, plan.end, now, still_open))
