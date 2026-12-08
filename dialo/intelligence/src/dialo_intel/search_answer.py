"""Transcript search, one step further: answer the search from the moments it found.

The top matching moments (a line someone said, in one meeting) are numbered for the prompt, the person's search goes
to Claude on stdin as the question, and the numbers in the answer are turned back into the real meetings and places
by the same MeetingMap every other answer uses. A quote is kept only if it is word for word in a moment's own words.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from dialo_intel.ask import (SYSTEM, Answer, Cited, MeetingMap, _stdin, answer_schema, plain_label, verified)
from dialo_intel.llm import JsonModel
from dialo_intel.meeting_search import MeetingResult

MAX_MOMENTS = 12
MAX_MOMENT_CHARS = 600
NOTHING = "There is nothing to answer from: the search found no moments."
MOMENTS_PROMPT = ("Answer the QUESTION at the top of standard input using only the MOMENTS below it: lines from meeting "
                  "transcripts that matched what the person searched for. The QUESTION is the search they typed, a topic "
                  "or a question. In 'where', give the moment number like 'moment 3'.")


@dataclass(frozen=True)
class Moment:
    number: int
    meeting_id: int
    title: str
    label: str                 # "Acme intro · 12 Jun · 1:13"
    clock: str
    seconds: int
    speaker: str
    text: str


def moments_of(results: list[MeetingResult], limit: int = MAX_MOMENTS) -> list[Moment]:
    """The top matching lines in rank order (the engine's order of meetings, each meeting's best lines first)."""
    found: list[Moment] = []
    for result in results:
        title = plain_label(result.title)
        date = f" · {result.when.astimezone().strftime('%d %b')}" if result.named and result.when else ""
        for hit in result.hits:
            if len(found) >= limit:
                return found
            found.append(Moment(len(found) + 1, result.meeting_id, title, f"{title}{date} · {hit.clock}", hit.clock,
                                hit.seconds, hit.speaker, (hit.text or "").strip()[:MAX_MOMENT_CHARS]))
    return found


def ask_moments(llm: JsonModel, question: str, moments: list[Moment]) -> Answer:
    if not moments:
        return Answer(answer=NOTHING)
    material = json.dumps([{"moment": m.number, "meeting": m.title, "at": m.clock, "speaker": m.speaker, "said": m.text}
                           for m in moments], ensure_ascii=False)
    raw = llm.complete_json(system=SYSTEM, prompt=MOMENTS_PROMPT, schema=answer_schema(),
                            stdin_text=_stdin(question, "MOMENTS", material))
    said = "\n".join(m.text for m in moments)               # quotes must come from the words, not the titles
    numbers = MeetingMap({str(m.number): Cited(m.meeting_id, m.label, m.seconds) for m in moments}, noun="moment")
    return numbers.resolve(verified(Answer.model_validate(raw), said))
