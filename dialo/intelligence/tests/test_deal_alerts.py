"""Deal-risk warnings: the fixed set of rules, each tried on a synthetic account history."""
from datetime import datetime, timedelta, timezone

import pytest

from dialo_intel.accounts_view import MeetingFact, build_accounts
from dialo_intel.deal_alerts import RULES, SEVERITIES, account_warnings
from dialo_intel.models import Analysis, MeetingRef, StoredAnalysis
from tests.test_analyze import SAMPLE

T0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
OWN = frozenset({"atlas.test"})
NAMES = {1: "Asha"}
DANA = {"email": "dana@acme.test", "name": "Dana Reyes"}
SAM = {"email": "sam@acme.test", "name": "Sam Ortiz"}


def meeting(meeting_id, *, days, guests=(SAM, DANA), next_steps=("Book the demo for 9 Dec",), competitors=(),
            sentiment=60, overall="neutral", economic_buyer="Dana Reyes, CFO", pricing=True, title=None):
    """One analysed meeting with Acme: by default a healthy one (next step, the economic buyer there, pricing
    discussed, no competitor named)."""
    payload = {**SAMPLE, "summary": "Acme wants faster provider credentialing.", "action_items": [],
               "key_points": ["Walked through pricing for 400 seats"] if pricing else ["400 providers"],
               "decisions": [], "next_steps": list(next_steps), "risk_flags": [], "buying_signals": [],
               "bant": {**SAMPLE["bant"], "budget": "not stated"},
               "meddicc": {**SAMPLE["meddicc"], "economic_buyer": economic_buyer},
               "competitors": [{"name": c, "context": "also looking"} for c in competitors],
               "sentiment": {"overall": overall, "score": sentiment, "per_speaker": []}}
    when = T0 + timedelta(days=days)
    stored = StoredAnalysis(
        meeting=MeetingRef(platform="teams", native_id=str(meeting_id), meeting_id=meeting_id, owner_id=1,
                           title=title or f"Acme call {meeting_id}", started_at=when),
        transcript_source="whisper", analysis=Analysis.model_validate(payload), analyzed_at=when)
    row = {"id": meeting_id, "user_id": 1, "platform": "teams", "native_meeting_id": str(meeting_id),
           "data": {"attendees": [*guests, {"email": "asha@atlas.test", "name": "Asha"}]}}
    return MeetingFact(stored=stored, row=row)


def warnings(*facts, days_after=1, **rules):
    """The warnings on the Acme account `days_after` days after its latest meeting."""
    now = max(f.when for f in facts) + timedelta(days=days_after)
    [account] = build_accounts(list(facts), OWN, NAMES, now=now)
    return account_warnings(account, now, **rules)


def codes(*facts, **kwargs):
    return [w.code for w in warnings(*facts, **kwargs)]


def healthy():
    return meeting(6, days=0), meeting(7, days=5)


# ---- a healthy deal ----------------------------------------------------------------------------------
def test_a_healthy_deal_has_no_warnings():
    assert codes(*healthy()) == []


def test_every_rule_has_a_label_a_severity_a_separate_confidence_and_a_question():
    for rule in RULES.values():
        assert rule.label and rule.question.endswith("?")
        assert rule.severity in SEVERITIES and rule.confidence in ("high", "medium", "low")


# ---- no activity in N days ---------------------------------------------------------------------------
def test_no_activity_for_the_set_number_of_days_is_a_high_warning_on_the_last_meeting():
    [quiet] = warnings(*healthy(), days_after=20)
    assert (quiet.code, quiet.severity, quiet.meeting_id) == ("quiet", "high", 7)
    assert "20 days" in quiet.detail and "Acme call 7" in quiet.meeting_title
    assert codes(*healthy(), days_after=13) == []
    assert codes(*healthy(), days_after=8, quiet_days=7) == ["quiet"]


def test_a_cold_account_raises_nothing():
    assert codes(meeting(6, days=0, next_steps=()), days_after=120) == []


# ---- no next step ------------------------------------------------------------------------------------
@pytest.mark.parametrize("steps", [(), ("not stated",), ("None",)])
def test_a_last_meeting_without_a_next_step_is_flagged(steps):
    [flag] = warnings(meeting(6, days=0), meeting(7, days=5, next_steps=steps))
    assert (flag.code, flag.meeting_id, flag.severity, flag.confidence) == ("no_next_step", 7, "medium", "high")


def test_an_earlier_meeting_without_a_next_step_does_not_count():
    assert codes(meeting(6, days=0, next_steps=()), meeting(7, days=5)) == []


# ---- single-threaded ---------------------------------------------------------------------------------
def test_one_customer_person_across_two_conversations_is_single_threaded():
    found = warnings(meeting(6, days=0, guests=(SAM,), economic_buyer="Sam Ortiz"),
                     meeting(7, days=5, guests=(SAM,), economic_buyer="Sam Ortiz"))
    assert [w.code for w in found] == ["single_threaded"] and "Sam Ortiz" in found[0].detail


def test_a_first_meeting_with_one_person_is_too_early_to_call_single_threaded():
    assert codes(meeting(6, days=0, guests=(SAM,), economic_buyer="Sam Ortiz")) == []


# ---- the economic buyer ------------------------------------------------------------------------------
def test_an_economic_buyer_who_never_joined_is_flagged():
    found = warnings(meeting(6, days=0, guests=(SAM, {"email": "lee@acme.test", "name": "Lee Park"})),
                     meeting(7, days=5, guests=(SAM, {"email": "lee@acme.test", "name": "Lee Park"})))
    assert [w.code for w in found] == ["no_economic_buyer"] and "Dana Reyes" in found[0].detail


def test_an_economic_buyer_nobody_named_is_flagged_too():
    found = warnings(meeting(6, days=0, economic_buyer="not stated"), meeting(7, days=5, economic_buyer=""))
    assert [w.code for w in found] == ["no_economic_buyer"] and "identified" in found[0].detail


# ---- pricing -----------------------------------------------------------------------------------------
def test_two_conversations_without_pricing_are_flagged_as_a_low_warning():
    [flag] = warnings(meeting(6, days=0, pricing=False), meeting(7, days=5, pricing=False))
    assert (flag.code, flag.severity) == ("no_pricing", "low")
    assert codes(meeting(6, days=0, pricing=False), meeting(7, days=5, pricing=True)) == []
    assert codes(meeting(6, days=0, pricing=False)) == []          # one call is too early


# ---- a competitor appears ----------------------------------------------------------------------------
def test_a_competitor_first_named_in_the_last_meeting_is_flagged_with_its_name():
    [flag] = warnings(meeting(6, days=0), meeting(7, days=5, competitors=("Globex",)))
    assert (flag.code, flag.meeting_id) == ("competitor", 7)
    assert "Globex" in flag.detail and "Globex" in flag.question


def test_a_competitor_named_before_is_not_new():
    assert codes(meeting(6, days=0, competitors=("Globex",)), meeting(7, days=5, competitors=("globex",))) == []


# ---- sentiment dropping ------------------------------------------------------------------------------
def test_a_sharp_fall_in_sentiment_is_a_high_warning():
    [flag] = warnings(meeting(6, days=0, sentiment=75), meeting(7, days=5, sentiment=45))
    assert (flag.code, flag.severity, flag.meeting_id) == ("sentiment_drop", "high", 7)
    assert "75" in flag.detail and "45" in flag.detail
    assert codes(meeting(6, days=0, sentiment=75), meeting(7, days=5, sentiment=68)) == []


# ---- several at once ---------------------------------------------------------------------------------
def test_warnings_come_high_first_and_name_their_account_and_evidence():
    found = warnings(meeting(6, days=0, sentiment=80), meeting(7, days=5, sentiment=40, next_steps=(),
                                                               competitors=("Globex",)), days_after=16)
    assert [w.severity for w in found] == sorted((w.severity for w in found), key=SEVERITIES.index)
    assert {w.code for w in found} == {"quiet", "sentiment_drop", "no_next_step", "competitor"}
    assert all(w.domain == "acme.test" and w.account_name == "Acme" and w.meeting_id == 7 for w in found)
    assert len({w.key for w in found}) == len(found) and all(w.key.startswith("acme.test:") for w in found)


def test_the_same_history_gives_the_same_keys():
    first = [w.key for w in warnings(meeting(6, days=0), meeting(7, days=5, next_steps=()))]
    again = [w.key for w in warnings(meeting(6, days=0), meeting(7, days=5, next_steps=()), days_after=3)]
    assert first == again
