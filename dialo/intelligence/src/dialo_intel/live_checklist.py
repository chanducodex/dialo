"""Live notes' "Still to cover": the MEDDICC topics the account's earlier meetings left unanswered, as a checklist.

A topic ticks itself when the live notes' latest pass shows it was discussed, and a person may tick or hide one
by hand (kept for this meeting only, see `LiveNotesStore.marks`). Pure: the web layer passes the prep brief
(`account_prep.prep_brief`), the covered topics and the person's marks.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from dialo_intel.account_prep import Prep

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
