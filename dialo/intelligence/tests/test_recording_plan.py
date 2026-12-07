"""Which notetaker joins which meeting: everyone's rules, per-meeting switches, and one notetaker per meeting."""
from datetime import datetime, timedelta, timezone

import pytest

from dialo_intel.recording_plan import (Planned, company_domains, is_external, occurrences, plan, planned_from_row,
                                        wants)

NOW = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
AT = NOW + timedelta(hours=2)
ATLAS = frozenset({"atlas.test"})
NAMES = {1: "Asha", 2: "Ben", 3: "Chen"}


def item(row_id, user_id, *, native="111", at=AT, guests=("sam@acme.test",), armed=False, pinned=False,
         platform="teams"):
    return Planned(row_id=row_id, user_id=user_id, platform=platform if native else "", native_id=native,
                   at=at, attendees=tuple(guests), armed=armed, pinned=pinned)


def decide(items, rules=None, switches=None, live=(), previous=None, unknown=frozenset()):
    found = plan(items, rules=rules or {}, switches=switches or {}, domains=ATLAS, live=set(live),
                 previous=previous or {}, unknown_users=unknown, names=NAMES, now=NOW)
    return {d.row_id: d for d in found}


# ---- building blocks -------------------------------------------------------------------------------
def test_company_domains_come_from_settings_and_from_everyone_signed_up():
    assert company_domains(("atlas.test",), ["a@Atlas.test", "b@atlassystems.test", "broken"]) == {
        "atlas.test", "atlassystems.test"}


@pytest.mark.parametrize("guests, expected", [
    (("a@atlas.test", "b@atlas.test"), False),
    (("a@atlas.test", "sam@acme.test"), True),
    (("a@sub.atlas.test",), False),
    ((), None),
])
def test_a_meeting_is_external_when_someone_outside_the_company_is_invited(guests, expected):
    assert is_external(guests, ATLAS) is expected


def test_planned_rows_keep_link_time_attendees_and_arming():
    row = {"id": 9, "platform": "teams", "native_meeting_id": "555", "status": "scheduled",
           "data": {"scheduled_at": "2026-12-08T11:00:00Z", "auto_join": False, "auto_join_user_set": True,
                    "attendees": [{"email": "Sam@Acme.test"}, {"email": "no@acme.test", "partstat": "declined"},
                                  "junk"]}}
    got = planned_from_row(row, user_id=4)
    assert (got.row_id, got.user_id, got.platform, got.native_id, got.at) == (9, 4, "teams", "555", AT)
    assert got.attendees == ("sam@acme.test",) and got.armed is False and got.pinned is True
    unarmed_default = planned_from_row({"id": 1, "platform": "unknown", "native_meeting_id": None, "data": {}}, 4)
    assert unarmed_default.armed is True and unarmed_default.native_id == "" and unarmed_default.at is None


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


# ---- grouping and choosing one notetaker ---------------------------------------------------------------
def test_the_same_link_at_the_same_time_is_one_meeting_but_other_days_are_not():
    groups = occurrences([item(1, 1), item(2, 2, at=AT + timedelta(minutes=5)), item(3, 3, at=AT + timedelta(days=7)),
                          item(4, 1, native="222")])
    assert sorted(sorted(i.row_id for i in g) for g in groups) == [[1, 2], [3], [4]]


def test_rows_without_a_link_stay_on_their_own():
    groups = occurrences([item(1, 1, native=""), item(2, 2, native="")])
    assert len(groups) == 2


def test_only_one_notetaker_joins_when_several_colleagues_want_the_meeting():
    found = decide([item(10, 2), item(11, 1), item(12, 3)])
    recorders = [d for d in found.values() if d.record]
    assert [d.row_id for d in recorders] == [11]                  # the earliest account records it
    assert all(d.recorder_id == 1 for d in found.values())
    assert "Asha" in found[10].reason and "one notetaker" in found[10].reason


def test_the_chosen_notetaker_stays_chosen():
    found = decide([item(10, 2), item(11, 1)], previous={10: 2, 11: 2})
    assert found[10].record and not found[11].record


def test_if_the_chosen_person_drops_out_someone_else_takes_over():
    found = decide([item(10, 2), item(11, 1)], switches={10: False}, previous={10: 2, 11: 2})
    assert found[11].record and not found[10].record and "switched it off" in found[10].reason


def test_while_the_chosen_persons_calendar_cant_be_read_nobody_else_is_sent():
    found = decide([item(11, 1)], previous={11: 2}, unknown=frozenset({2}))
    assert not found[11].record and found[11].recorder_id == 2


def test_nobody_records_when_nobody_wants_it():
    found = decide([item(10, 1, guests=("a@atlas.test",)), item(11, 2, guests=("a@atlas.test",))],
                   rules={1: "external", 2: "external"})
    assert not any(d.record for d in found.values()) and all(d.recorder_id is None for d in found.values())
    assert "internal" in found[10].reason


def test_people_who_dont_want_it_are_told_a_colleague_records_it():
    found = decide([item(10, 1), item(11, 2)], rules={2: "manual"})
    assert found[10].record and not found[11].record and "Asha" in found[11].reason


def test_no_calendar_notetaker_is_sent_when_one_is_already_in_the_meeting():
    found = decide([item(10, 1, at=NOW + timedelta(minutes=1))], live={("teams", "111")})
    assert not found[10].record and "already in" in found[10].reason


def test_a_live_notetaker_in_todays_meeting_doesnt_block_next_weeks():
    found = decide([item(10, 1, at=NOW + timedelta(days=7))], live={("teams", "111")})
    assert found[10].record
