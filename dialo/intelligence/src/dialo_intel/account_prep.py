"""The prep brief: what to know before an upcoming meeting, from the customer's history with us. Pure."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime

from dialo_intel.accounts_view import (MEDDICC, Account, Letter, MeetingFact, Point, action_key, domain_of,
                                       find_account, outside_domains)
from dialo_intel.accounts_view import guests as invitees
from dialo_intel.ask import MAX_MEETINGS, SYSTEM, Answer, MeetingMap, _report, _stdin, answer_schema, verified
from dialo_intel.engine_client import parse_time
from dialo_intel.llm import JsonModel
from dialo_intel.models import ActionItem

@dataclass(frozen=True)
class Guest:
    email: str
    name: str
    role: str
    last_met: datetime | None


@dataclass(frozen=True)
class Prep:
    title: str
    when: datetime | None
    guests: tuple[Guest, ...]
    account: Account | None
    gaps: tuple[Letter, ...]
    agenda: tuple[str, ...]
    internal: bool = False
    risks: tuple[Point, ...] = field(default_factory=tuple)
    action_items: tuple[tuple[MeetingFact, ActionItem], ...] = field(default_factory=tuple)

    @property
    def first_meeting(self) -> bool:
        return self.account is None

    @property
    def last_summary(self) -> str:
        return self.account.latest.stored.analysis.summary if self.account else ""



# ---- the prep brief ---------------------------------------------------------------------------------
def _agenda(account: Account | None, gaps: tuple[Letter, ...], risks: tuple[Point, ...]) -> tuple[str, ...]:
    if account is None:
        return ("Introductions, and what they want from today",
                "Their current process and where it hurts",
                "Who decides, how, and by when",
                "Agree next steps and dates")
    steps = [f"Recap the last meeting: {account.latest.stored.analysis.summary.split('. ')[0].rstrip('.')}"]
    tasks = [item.task for _m, item in account.action_items][:3]
    if tasks:
        steps.append("Check progress on: " + "; ".join(tasks))
    if gaps:
        steps.append("Fill the MEDDICC gaps: " + ", ".join(g.label for g in gaps))
    if risks:
        steps.append("Address: " + "; ".join(r.label for r in risks[:2]))
    steps.append("Agree next steps and dates")
    return tuple(steps)


def prep_brief(row: dict, accounts: list[Account], own: frozenset[str]) -> Prep:
    """What to know before an upcoming meeting, from the customer's history with us."""
    data = row.get("data") or {}
    title = data.get("title") or row.get("title") or "Upcoming meeting"
    when = parse_time(data.get("scheduled_at") or row.get("start_time"))
    domains = outside_domains(row, own)
    if not domains:
        return Prep(title=title, when=when, guests=(), account=None, gaps=(), agenda=(), internal=True)
    known = [a for a in (find_account(accounts, d) for d in domains) if a is not None]
    account = max(known, key=lambda a: a.last_met) if known else None
    people = {p.email: p for a in known for p in a.stakeholders}
    guests = tuple(Guest(email, str(g.get("name") or (people[email].name if email in people else "")),
                         people[email].role if email in people else "",
                         people[email].last_met if email in people else None)
                   for g in invitees(row) for email in [str(g["email"]).strip().lower()]
                   if domain_of(email) in domains)
    gaps = tuple(l for l in account.letters if not l.known) if account else tuple(
        Letter(key, letter, label, "", None, "", None, question) for key, letter, label, question in MEDDICC)
    risks = account.risks if account else ()
    return Prep(title=title, when=when, guests=guests, account=account, gaps=gaps,
                agenda=_agenda(account, gaps, risks), risks=risks,
                action_items=account.action_items if account else ())


# ---- Brief me: the same brief, written by Claude for the account page ------------------------------------
BRIEF_QUESTION = "Brief me before my next call with this account."
BRIEF_PROMPT = (
    "Answer the QUESTION at the top of standard input with a one-screen pre-call brief, using only the MEETING "
    "REPORTS and ACCOUNT FACTS below it. Write exactly five short sections, each a '### ' heading followed by at most "
    "four '- ' lines: Who we've met, What they need, Risks, Last commitments, Questions for the next call. Base the "
    "questions on the unanswered MEDDICC letters and the open risks. If the material doesn't cover a section, write one "
    "line saying so. In 'where', give the meeting number like 'meeting 3'.")


@dataclass(frozen=True)
class PrepLink:
    """The prep brief the app already has for a customer call that is coming up."""
    row_id: int
    title: str
    when: datetime | None


def next_prep(items: list[dict], domain: str, own: frozenset[str]) -> PrepLink | None:
    """The soonest upcoming meeting (`web_calendar.upcoming` items, soonest first) with this company on the invite."""
    for item in items:
        row = item["row"]
        if row.get("id") is not None and domain in outside_domains(row, own):
            data = row.get("data") or {}
            return PrepLink(int(row["id"]), str(data.get("title") or row.get("title") or "Upcoming meeting"), item.get("at"))
    return None


def _facts(account: Account, done: frozenset[str]) -> dict:
    """What the meeting reports don't say: who was on the invites (names, never addresses), what is still owed,
    and which MEDDICC letters nobody has answered."""
    open_items = [{"task": i.task, "owner": i.owner, "due": i.due} for m, i in account.action_items
                  if action_key(m, i) not in done]
    return {"company": account.name,
            "people": [{"name": p.name, "role": p.role or None, "meetings": p.meetings,
                        "last_met": p.last_met.date().isoformat() if p.last_met else None} for p in account.stakeholders],
            "open_risks": [{"risk": r.label, "quote": r.quote} for r in account.risks],
            "open_commitments": open_items,
            "unanswered_meddicc": [{"letter": l.label, "ask": l.question} for l in account.letters if not l.known]}


def brief_account(llm: JsonModel, account: Account, done: frozenset[str] = frozenset()) -> tuple[Answer, dict[str, int]]:
    """A pre-call brief from this account's newest meeting reports, by the same route and with the same safeguards as
    account Ask: the material on stdin as data, quotes kept only when they are word for word in it. Returns the
    answer and meeting number -> meeting id for the links."""
    chosen = account.meetings[:MAX_MEETINGS]
    reports = []
    for number, meeting in enumerate(chosen, start=1):
        report = _report(number, meeting.stored)
        report["action_items"] = [f"{i.task} ({i.owner})" for i in meeting.stored.analysis.action_items
                                  if action_key(meeting, i) not in done]
        reports.append(report)
    material = json.dumps({"reports": reports, "account_facts": _facts(account, done)}, ensure_ascii=False)
    raw = llm.complete_json(system=SYSTEM, prompt=BRIEF_PROMPT, schema=answer_schema(),
                            stdin_text=_stdin(BRIEF_QUESTION, "MEETING REPORTS AND ACCOUNT FACTS", material))
    numbers = MeetingMap.for_reports([m.stored for m in chosen])
    return numbers.resolve(verified(Answer.model_validate(raw), material)), numbers.links()
