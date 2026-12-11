"""Deal-risk warnings: a fixed set of rules read from one account's meeting history.

Each rule names its severity (how much it threatens the deal) and, apart from that, its confidence (how sure the
reading is: a date is certain, a name matched on an invite less so), and turns what is unknown into one question
for the next call. A warning points at the meeting that shows it (the evidence), and its key is the account, the
rule and that meeting: the same history always gives the same keys, so a warning is notified once.

Only active deals warn: an account not met for ACTIVE_DAYS is cold, not at risk. Gaps that are normal after one
conversation (one person met, no pricing yet, no economic buyer yet) wait for a second visit. Pure: no I/O.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

from dialo_intel.accounts_view import Account, MeetingFact, is_known, visits

SEVERITIES = ("high", "medium", "low")
QUIET_DAYS = 14                  # default: no meeting for this long is a warning
QUIET_RANGE = (3, 60)            # what an admin may choose
ACTIVE_DAYS = 60                 # an account not met for longer is cold: no warnings at all
SENTIMENT_FALL = 15              # a fall of this many points in the overall sentiment score
SECOND_VISIT = 2                 # gaps that are normal after a first call wait for a second one
PRICE_WORDS = re.compile(r"\b(pric(e|es|ed|ing)|costs?|budget\w*|quot(e|es|ed|ation)|proposals?|discounts?|"
                         r"licen[cs](e|es|ing)|fees?|subscriptions?|commercials?)\b", re.I)


@dataclass(frozen=True)
class Rule:
    code: str
    label: str
    severity: str
    confidence: str
    question: str                # one question for the next call


RULES = {rule.code: rule for rule in (
    Rule("quiet", "No recent activity", "high", "high",
         "What has changed on your side since we last spoke, and is this still a priority this quarter?"),
    Rule("sentiment_drop", "Sentiment dropping", "high", "medium",
         "What concerns have come up since our last call, and what would address them?"),
    Rule("no_next_step", "No next step agreed", "medium", "high",
         "What is the next step, and can we put a date on it now?"),
    Rule("competitor", "Competitor appeared", "medium", "high",
         "How do the other options compare in your view, and what would make you choose one?"),
    Rule("no_economic_buyer", "Economic buyer never present", "medium", "medium",
         "Who signs off the budget for this, and could they join our next call?"),
    Rule("single_threaded", "Single-threaded", "medium", "medium",
         "Who else will be part of this decision, and could they join the next call?"),
    Rule("no_pricing", "Pricing not discussed", "low", "medium",
         "Shall we walk through pricing so you can plan the budget?"),
)}


@dataclass(frozen=True)
class DealWarning:
    code: str
    label: str
    severity: str
    confidence: str
    detail: str                  # what shows it, in plain words
    question: str
    domain: str
    account_name: str
    meeting_id: int | None       # the evidence meeting
    meeting_title: str
    owner_id: int | None         # the engine account that recorded the evidence meeting

    @property
    def key(self) -> str:
        return f"{self.domain}:{self.code}:{self.meeting_id if self.meeting_id is not None else '-'}"

    @property
    def high(self) -> bool:
        return self.severity == "high"


def _warning(account: Account, code: str, detail: str, evidence: MeetingFact, question: str = "") -> DealWarning:
    rule = RULES[code]
    return DealWarning(code, rule.label, rule.severity, rule.confidence, detail, question or rule.question,
                       account.domain, account.name, evidence.meeting_id, evidence.title,
                       evidence.stored.meeting.owner_id)


# ---- the rules: each returns a warning or None --------------------------------------------------------------------
def _quiet(account: Account, now: datetime, quiet_days: int) -> DealWarning | None:
    days = (now - account.last_met).days
    if days < quiet_days:
        return None
    return _warning(account, "quiet", f"No meeting with {account.name} in {days} days.", account.latest)


def _no_next_step(account: Account) -> DealWarning | None:
    steps = [s for s in account.latest.stored.analysis.next_steps if is_known(s)]
    if steps:
        return None
    return _warning(account, "no_next_step", "The last meeting ended without an agreed next step.", account.latest)


def _single_threaded(account: Account, seen: int) -> DealWarning | None:
    if seen < SECOND_VISIT or len(account.stakeholders) != 1:
        return None
    only = account.stakeholders[0].name
    return _warning(account, "single_threaded", f"Only {only} from {account.name} has been in the meetings.",
                    account.latest)


def _no_economic_buyer(account: Account, seen: int) -> DealWarning | None:
    if seen < SECOND_VISIT or any(p.role == "Economic buyer" for p in account.stakeholders):
        return None
    named = next((l.text for l in account.letters if l.key == "economic_buyer" and l.known), "")
    detail = (f"The economic buyer ({named}) hasn't been in a meeting yet." if named
              else "No economic buyer has been identified yet.")
    return _warning(account, "no_economic_buyer", detail, account.latest)


def _talked_about_price(meeting: MeetingFact) -> bool:
    a = meeting.stored.analysis
    texts = [a.summary, a.decision_process_summary, *a.key_points, *a.decisions, *a.next_steps,
             *a.product_discussion, *a.customer_reactions, *(s.signal for s in a.buying_signals),
             *(r.flag for r in a.risk_flags), *(q.question for q in a.questions_asked), *(i.task for i in a.action_items)]
    return is_known(a.bant.budget) or any(PRICE_WORDS.search(t or "") for t in texts)


def _no_pricing(account: Account, seen: int) -> DealWarning | None:
    if seen < SECOND_VISIT or any(_talked_about_price(m) for m in account.meetings):
        return None
    return _warning(account, "no_pricing", f"Pricing hasn't come up in {seen} conversations.", account.latest)


def _names(meeting: MeetingFact) -> dict[str, str]:
    return {c.name.strip().lower(): c.name.strip() for c in meeting.stored.analysis.competitors if c.name.strip()}


def _competitor(account: Account) -> DealWarning | None:
    latest, earlier = account.latest, account.meetings[1:]
    before = {name for m in earlier for name in _names(m)}
    new = [shown for name, shown in _names(latest).items() if name not in before]
    if not new:
        return None
    named = ", ".join(new)
    return _warning(account, "competitor", f"{named} came up for the first time in {latest.title}.", latest,
                    f"How does {named} compare in your view, and what would make you choose them?")


def _sentiment_drop(account: Account) -> DealWarning | None:
    moods = account.prospect.by_meeting
    if (len(moods) > 1 and moods[-1].meeting_id == account.latest.meeting_id
            and moods[-1].score < moods[-2].score and moods[-1].label != moods[-2].label):
        detail = f"The customer sounded {moods[-2].label} before and {moods[-1].label} in the last meeting."
        return _warning(account, "sentiment_drop", detail, account.latest)
    if len(account.trend) > 1 and account.trend[-1].sentiment <= account.trend[-2].sentiment - SENTIMENT_FALL:
        before, after = account.trend[-2].sentiment, account.trend[-1].sentiment
        return _warning(account, "sentiment_drop", f"Sentiment fell from {before} to {after} in the last meeting.",
                        account.latest)
    return None


def account_warnings(account: Account, now: datetime, quiet_days: int = QUIET_DAYS) -> tuple[DealWarning, ...]:
    """The warnings this account shows at `now`, high severity first (then in rule order)."""
    if (now - account.last_met).days >= ACTIVE_DAYS:
        return ()
    seen = len(visits(account.meetings))
    found = (_quiet(account, now, quiet_days), _sentiment_drop(account), _no_next_step(account),
             _competitor(account), _no_economic_buyer(account, seen), _single_threaded(account, seen),
             _no_pricing(account, seen))
    order = list(RULES)
    return tuple(sorted((w for w in found if w is not None),
                        key=lambda w: (SEVERITIES.index(w.severity), order.index(w.code))))


def clean_quiet_days(value) -> int | None:
    """An admin's 'days without a meeting' choice, or None when it isn't a whole number in range."""
    text = str(value if value is not None else "").strip()
    if not (text.isascii() and text.isdigit()):
        return None
    days = int(text)
    return days if QUIET_RANGE[0] <= days <= QUIET_RANGE[1] else None
