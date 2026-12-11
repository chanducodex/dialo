"""Which notetaker joins which meeting: everyone's rules, per-meeting switches, and one notetaker per meeting
when the people in it can vouch for each other."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from dialo_intel.recording_plan import (OBJECTED, POLICY_PREFIX, Notetaker, Planned, Policy, company_domains,
                                        is_external, notetaker_from_row, occurrences, plan, planned_from_row,
                                        switch_for, trusts, wants)

NOW = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
AT = NOW + timedelta(hours=2)
ATLAS = frozenset({"atlas.test"})
NAMES = {1: "Asha", 2: "Ben", 3: "Chen", 9: "Mallory"}
EMAILS = {1: "asha@atlas.test", 2: "ben@atlas.test", 3: "chen@atlas.test", 9: "mallory@atlas.test"}
TEAM = ("sam@acme.test", "asha@atlas.test", "ben@atlas.test", "chen@atlas.test")


def item(row_id, user_id, *, native="111", at=AT, guests=TEAM, armed=False, pinned=False, managed=True):
    return Planned(row_id=row_id, user_id=user_id, platform="teams" if native else "", native_id=native,
                   at=at, attendees=tuple(guests), armed=armed, pinned=pinned, managed=managed, title="Renewal")


def bot(user_id, *, at=AT - timedelta(minutes=2), live=True, guests=TEAM, native="111"):
    return Notetaker(user_id=user_id, platform="teams", native_id=native, at=at, attendees=tuple(guests), live=live)


def decide(items, rules=None, switches=None, notetakers=(), previous=None, unknown=frozenset()):
    found = plan(items, rules=rules or {}, switches=switches or {}, domains=ATLAS, notetakers=list(notetakers),
                 previous=previous or {}, unknown_users=unknown, emails=EMAILS, names=NAMES, now=NOW)
    return {d.row_id: d for d in found}


# ---- reading engine rows ------------------------------------------------------------------------------
def test_planned_rows_keep_link_time_attendees_arming_and_whether_the_calendar_made_them():
    row = {"id": 9, "platform": "teams", "native_meeting_id": "555", "status": "scheduled",
           "data": {"scheduled_at": "2026-12-08T11:00:00Z", "auto_join": False, "auto_join_user_set": True,
                    "calendar_managed": True, "title": "Renewal",
                    "attendees": [{"email": "Sam@Acme.test"}, {"email": "no@acme.test", "partstat": "declined"},
                                  "junk"]}}
    got = planned_from_row(row, user_id=4)
    assert (got.row_id, got.user_id, got.platform, got.native_id, got.at) == (9, 4, "teams", "555", AT)
    assert got.attendees == ("sam@acme.test",) and got.armed is False and got.pinned is True
    assert got.managed is True and got.title == "Renewal"
    by_hand = planned_from_row({"id": 1, "platform": "unknown", "native_meeting_id": None, "data": {}}, 4)
    assert by_hand.armed is True and by_hand.native_id == "" and by_hand.at is None and by_hand.managed is False


def test_malformed_rows_dont_break_reading():
    got = planned_from_row({"id": 3, "platform": "teams", "native_meeting_id": "1", "data": "oops"}, 4)
    assert got.attendees == () and got.at is None


IN = [{"to": "awaiting_admission"}, {"to": "active"}]


@pytest.mark.parametrize("row, live", [
    ({"status": "active"}, True),
    ({"status": "stopping", "data": {"status_transition": IN}}, True),
    ({"status": "completed", "data": {"completion_reason": "evicted", "status_transition": IN}}, False),
    ({"status": "completed", "data": {"completion_reason": "stopped", "status_transition": IN}}, False),
])
def test_bots_that_are_or_were_in_the_meeting_cover_it(row, live):
    full = {"id": 5, "platform": "teams", "native_meeting_id": "111", "start_time": "2026-12-08T10:58:00",
            "data": {}, **row}
    found = notetaker_from_row({**full, "data": {**full["data"], "attendees": [{"email": "sam@acme.test"}]}}, 2)
    assert found.user_id == 2 and found.live is live and found.attendees == ("sam@acme.test",)


@pytest.mark.parametrize("row", [
    {"status": "failed", "data": {"status_transition": IN}},
    {"status": "awaiting_admission"},                                          # still in the lobby
    {"status": "completed", "data": {"completion_reason": "stopped",
                                     "status_transition": [{"to": "awaiting_admission"}]}},   # stopped in the lobby
    {"status": "completed", "data": {"completion_reason": "evicted"}},          # no sign it ever got in
    {"status": "scheduled"},
])
def test_bots_that_never_got_in_dont_cover_it(row):
    full = {"id": 5, "platform": "teams", "native_meeting_id": "111", "start_time": "2026-12-08T10:58:00",
            "data": {}, **row}
    assert notetaker_from_row(full, 2) is None


# ---- building blocks -------------------------------------------------------------------------------
def test_company_domains_skip_public_mail_providers():
    assert company_domains(("atlas.test",), ["a@Atlas.test", "b@atlassystems.test", "me@gmail.com", "broken"]) == {
        "atlas.test", "atlassystems.test"}


@pytest.mark.parametrize("guests, expected", [
    (("a@atlas.test", "b@atlas.test"), False),
    (("a@atlas.test", "sam@acme.test"), True),
    (("a@sub.atlas.test",), False),
    ((), None),
])
def test_a_meeting_is_external_when_someone_outside_the_company_is_invited(guests, expected):
    assert is_external(guests, ATLAS) is expected


def test_trust_needs_the_recorder_on_your_own_invite():
    mine = item(1, 2, guests=("sam@acme.test", "asha@atlas.test"))
    assert trusts(mine, "asha@atlas.test")
    assert not trusts(mine, "mallory@atlas.test")
    assert not trusts(item(1, 2, guests=("sam@acme.test",)), "mallory@atlas.test")   # a copied guest list isn't proof
    assert not trusts(mine, "")


# ---- one person's wish -------------------------------------------------------------------------------
@pytest.mark.parametrize("rule, switch, guests, expected, words", [
    ("all", None, ("a@atlas.test",), True, "all your meetings"),
    ("external", None, ("sam@acme.test",), True, "outside the company"),
    ("external", None, ("a@atlas.test",), False, "internal"),
    ("external", None, (), False, "can't see who's invited"),
    ("manual", None, ("sam@acme.test",), False, "switch on"),
    ("manual", True, ("sam@acme.test",), True, "You switched it on"),
    ("all", False, ("sam@acme.test",), False, "You switched it off"),
])
def test_rules_and_switches_decide_what_one_person_wants(rule, switch, guests, expected, words):
    record, reason = wants(rule, switch, item(1, 1, guests=guests), ATLAS)
    assert record is expected and words in reason


def test_a_meeting_without_a_link_is_never_wanted():
    record, reason = wants("all", True, item(1, 1, native=""), ATLAS)
    assert record is False and "link" in reason


def test_a_notetaker_planned_outside_dialo_counts_as_switched_on():
    record, reason = wants("manual", None, item(1, 1, managed=False), ATLAS)
    assert record is True and "yourself" in reason


def test_a_switch_belongs_to_one_occurrence_only():
    switches = {(7, 1): (False, AT.isoformat())}
    assert switch_for(switches, item(7, 1)) is False
    assert switch_for(switches, item(7, 1, at=AT + timedelta(days=7))) is None     # next week's standup
    assert switch_for(switches, item(7, 2)) is None                                # someone else's row


# ---- grouping ------------------------------------------------------------------------------------------
def test_copies_of_one_meeting_start_together_but_back_to_back_meetings_on_one_link_dont_merge():
    groups = occurrences([item(1, 1), item(2, 2, at=AT + timedelta(minutes=2)), item(3, 3, at=AT + timedelta(minutes=30)),
                          item(4, 1, native="222")])
    assert sorted(sorted(i.row_id for i in g) for g in groups) == [[1, 2], [3], [4]]


def test_windows_dont_chain_and_one_person_is_never_twice_in_one_meeting():
    groups = occurrences([item(1, 1), item(2, 2, at=AT + timedelta(minutes=4)), item(3, 3, at=AT + timedelta(minutes=8)),
                          item(4, 1, at=AT + timedelta(minutes=1))])
    assert sorted(sorted(i.row_id for i in g) for g in groups) == [[1, 2], [3], [4]]


def test_rows_without_a_link_stay_on_their_own():
    assert len(occurrences([item(1, 1, native=""), item(2, 2, native="")])) == 2


# ---- choosing one notetaker ----------------------------------------------------------------------------
def test_only_one_notetaker_joins_when_colleagues_on_one_invite_want_the_meeting():
    found = decide([item(10, 2), item(11, 1), item(12, 3)])
    assert [d.row_id for d in found.values() if d.record] == [11]
    assert all(d.recorder_id == 1 for d in found.values())
    assert "Asha" in found[10].reason and "one notetaker" in found[10].reason
    assert len({d.group for d in found.values()}) == 1


def test_a_colleague_who_isnt_on_your_invite_cant_take_your_recording():
    victim = item(20, 2, guests=("sam@acme.test", "ben@atlas.test"))
    fake = item(90, 9, guests=("mallory@atlas.test",))             # same link and time, in someone else's calendar
    found = decide([victim, fake])
    assert found[20].record and found[20].recorder_id == 2         # two bots rather than a lost recording


def test_an_untrusted_sticky_recorder_doesnt_disarm_you():
    victim = item(20, 2, guests=("sam@acme.test", "ben@atlas.test"))
    found = decide([victim, item(90, 9, guests=("mallory@atlas.test",))], previous={20: 9, 90: 9})
    assert found[20].record


def test_the_chosen_notetaker_stays_chosen():
    found = decide([item(10, 2), item(11, 1)], previous={10: 2, 11: 2})
    assert found[10].record and not found[11].record


def test_if_the_chosen_person_drops_out_someone_else_takes_over():
    switches = {(10, 2): (False, AT.isoformat())}
    found = decide([item(10, 2), item(11, 1)], switches=switches, previous={10: 2, 11: 2})
    assert found[11].record and not found[10].record and "switched it off" in found[10].reason


def test_while_a_trusted_chosen_persons_calendar_cant_be_read_nobody_else_is_sent():
    found = decide([item(11, 1)], previous={11: 2}, unknown=frozenset({2}))
    assert not found[11].record and found[11].recorder_id == 2


def test_an_unreadable_recorder_you_cant_vouch_for_doesnt_hold_your_meeting():
    found = decide([item(11, 1, guests=("sam@acme.test",))], previous={11: 9}, unknown=frozenset({9}))
    assert found[11].record


def test_nobody_records_when_nobody_wants_it():
    internal = ("asha@atlas.test", "ben@atlas.test")
    found = decide([item(10, 1, guests=internal), item(11, 2, guests=internal)], rules={1: "external", 2: "external"})
    assert not any(d.record for d in found.values()) and all(d.recorder_id is None for d in found.values())
    assert "internal" in found[10].reason


def test_people_who_dont_want_it_are_told_a_colleague_records_it():
    found = decide([item(10, 1), item(11, 2)], rules={2: "manual"})
    assert found[10].record and not found[11].record and "Asha" in found[11].reason
    assert found[11].recorder_id == 1


# ---- notetakers already in (or just out of) the meeting -------------------------------------------------
def test_a_trusted_colleagues_notetaker_in_the_meeting_covers_it_and_says_whose():
    found = decide([item(20, 2, at=NOW + timedelta(minutes=1))], notetakers=[bot(1, at=NOW)])
    assert not found[20].record and found[20].recorder_id == 1 and "Asha" in found[20].reason


def test_your_own_notetaker_in_the_meeting_covers_it():
    found = decide([item(20, 2, at=NOW + timedelta(minutes=1))], notetakers=[bot(2, at=NOW)])
    assert not found[20].record and "Your notetaker" in found[20].reason


def test_a_bot_from_someone_not_on_your_invite_doesnt_cover_your_meeting():
    victim = item(20, 2, at=NOW + timedelta(minutes=1), guests=("sam@acme.test", "ben@atlas.test"))
    found = decide([victim], notetakers=[bot(9, at=NOW, guests=("mallory@atlas.test",))])
    assert found[20].record


def test_a_recorder_that_was_sent_away_isnt_replaced_by_a_colleagues_bot():
    found = decide([item(20, 2, at=NOW + timedelta(minutes=1))], notetakers=[bot(1, at=NOW - timedelta(minutes=1), live=False)])
    assert not found[20].record and "was in" in found[20].reason


def test_a_finished_notetaker_covers_only_its_own_sitting():
    earlier_call = bot(1, at=AT - timedelta(minutes=30), live=False)            # a 10:30 call on the same room link
    assert decide([item(20, 2)], notetakers=[earlier_call])[20].record


def test_a_live_notetaker_still_in_the_room_covers_the_next_sitting():
    assert not decide([item(20, 2)], notetakers=[bot(1, at=AT - timedelta(minutes=40))])[20].record


def test_a_notetaker_in_todays_meeting_doesnt_cover_next_weeks():
    found = decide([item(10, 2, at=NOW + timedelta(days=7))], notetakers=[bot(1, at=NOW)])
    assert found[10].record


# ---- the company's recording policy -----------------------------------------------------------------------
def titled(row_id, user_id, title, **kwargs):
    return replace(item(row_id, user_id, **kwargs), title=title)


def with_policy(items, policy, rules=None, switches=None, objections=frozenset()):
    found = plan(items, rules=rules or {}, switches=switches or {}, domains=ATLAS, notetakers=[], previous={},
                 unknown_users=frozenset(), emails=EMAILS, names=NAMES, now=NOW, policy=policy, objections=objections)
    return {d.row_id: d for d in found}


@pytest.mark.parametrize("policy, meeting, why", [
    (Policy(keywords=("HR", "1:1")), titled(10, 1, "HR 1:1 with Ben"), '"HR"'),
    (Policy(keywords=("interview",)), titled(10, 1, "Interviews: backend role"), '"interview"'),
    (Policy(keywords=("legal",)), titled(10, 1, "Privileged: LEGAL review"), '"legal"'),
    (Policy(domains=frozenset({"lawfirm.test"})), item(10, 1, guests=TEAM + ("kim@lawfirm.test",)), "lawfirm.test"),
    (Policy(domains=frozenset({"lawfirm.test"})), item(10, 1, guests=TEAM + ("kim@eu.lawfirm.test",)), "lawfirm.test"),
    (Policy(emails=frozenset({"sam@acme.test"})), item(10, 1), "do-not-record list"),
    (Policy(skip_private=True), replace(item(10, 1), private=True), "marked private"),
])
def test_a_meeting_the_policy_excludes_is_never_recorded_and_says_why(policy, meeting, why):
    wish = wants("all", True, meeting, ATLAS, policy)                 # even when the person switched it on
    assert wish[0] is False and wish[1].startswith(POLICY_PREFIX) and why in wish[1]
    decision = with_policy([meeting], policy)[10]
    assert not decision.record and why in decision.reason and decision.recorder_id is None


@pytest.mark.parametrize("policy, meeting", [
    (Policy(keywords=("HR",)), titled(10, 1, "Three-year renewal")),            # a word inside another isn't one
    (Policy(domains=frozenset({"lawfirm.test"})), item(10, 1, guests=TEAM + ("kim@notlawfirm.test",))),
    (Policy(skip_private=False), replace(item(10, 1), private=True)),
    (Policy(), titled(10, 1, "HR 1:1")),
])
def test_meetings_the_policy_doesnt_name_follow_the_rules(policy, meeting):
    assert with_policy([meeting], policy)[10].record


def test_one_excluded_copy_of_an_invite_excludes_the_whole_meeting():
    """Gong, Clari and Momentum skip a meeting when any excluded participant is invited: one colleague's copy is
    enough, so nobody else's notetaker joins instead."""
    policy = Policy(domains=frozenset({"lawfirm.test"}))
    found = with_policy([item(10, 1), item(11, 2, guests=TEAM + ("kim@lawfirm.test",))], policy)
    assert not found[10].record and not found[11].record
    assert all("lawfirm.test" in d.reason for d in found.values())


def test_the_company_default_rule_applies_to_people_who_havent_chosen():
    internal = item(10, 1, guests=("asha@atlas.test", "ben@atlas.test"))
    assert with_policy([internal], Policy(default_rule="all"))[10].record
    assert not with_policy([internal], Policy(default_rule="external"))[10].record
    assert with_policy([internal], Policy(default_rule="external"), rules={1: "all"})[10].record


def test_the_rule_ceiling_stops_people_choosing_a_wider_rule():
    internal = item(10, 1, guests=("asha@atlas.test", "ben@atlas.test"))
    capped = Policy(default_rule="external", allow_wider=False)
    assert capped.rule_for("all") == "external" and capped.rule_for("manual") == "manual"
    assert capped.rule_for(None) == "external" and capped.allows("manual") and not capped.allows("all")
    found = with_policy([internal], capped, rules={1: "all"})[10]
    assert not found.record and "outside guests" in found.reason
    assert Policy(default_rule="external").rule_for("all") == "all"


def test_a_guests_objection_stops_every_copy_of_that_occurrence_only():
    found = with_policy([item(10, 1), item(11, 2)], Policy(), objections=frozenset({(10, AT.isoformat())}))
    assert not found[10].record and not found[11].record and found[11].reason == OBJECTED
    next_week = with_policy([item(10, 1, at=AT + timedelta(days=7))], Policy(),
                            objections=frozenset({(10, AT.isoformat())}))
    assert next_week[10].record


def test_invites_marked_private_are_read_from_the_calendar_class():
    row = {"id": 9, "platform": "teams", "native_meeting_id": "555", "status": "scheduled",
           "data": {"scheduled_at": "2026-12-08T11:00:00Z", "class": "PRIVATE"}}
    assert planned_from_row(row, 4).private is True
    assert planned_from_row({**row, "data": {"sensitivity": "confidential"}}, 4).private is True
    assert planned_from_row({**row, "data": {"class": "PUBLIC"}}, 4).private is False
