"""The recording planner over everyone's engine accounts: it arms exactly one notetaker per meeting."""
from datetime import datetime, timedelta, timezone

import pytest

from dialo_intel.plan_store import PlanStore
from dialo_intel.scheduler import RecordingPlanner
from tests.fakes import World

NOW = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
ASHA, BEN = "asha@atlas.test", "ben@atlas.test"


def planned(row_id, account, *, at=NOW + timedelta(hours=2), native="111", guests=("sam@acme.test",), **data):
    return {"id": row_id, "user_id": account, "platform": "teams", "native_meeting_id": native, "status": "scheduled",
            "start_time": None, "end_time": None,
            "data": {"scheduled_at": at.isoformat(), "attendees": [{"email": g} for g in guests],
                     "calendar_managed": True, **data}}


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, rows=[])
    w.sign_in(ASHA)
    w.sign_in(BEN)
    return w


@pytest.fixture
def planner(world, tmp_path):
    return RecordingPlanner(world.accounts, PlanStore(tmp_path / "plans.db"), world.settings, clock=lambda: NOW)


def armed(engine):
    return {r["id"]: (r["data"].get("auto_join", True), r["data"].get("auto_join_user_set", False))
            for r in engine.rows}


def test_two_colleagues_in_one_meeting_get_one_notetaker(world, planner):
    asha, ben = world.engine_of(ASHA), world.engine_of(BEN)
    asha.rows, ben.rows = [planned(10, asha.account)], [planned(20, ben.account)]
    run = planner.run_once()
    assert armed(asha) == {10: (True, True)} and armed(ben) == {20: (False, True)}
    assert (run.armed, run.disarmed, run.failed) == (1, 1, 0)
    plans = planner.plans.plans_for([10, 20])
    assert plans[20]["recorder_id"] == world.accounts.users.by_email(ASHA).id and "asha" in plans[20]["reason"].lower()


def test_a_second_pass_changes_nothing(world, planner):
    asha = world.engine_of(ASHA)
    asha.rows = [planned(10, asha.account)]
    planner.run_once()
    calls = list(asha.arming)
    assert planner.run_once().armed == 0 and asha.arming == calls


def test_the_first_pass_takes_over_from_the_engines_own_auto_join(world, planner):
    asha, ben = world.engine_of(ASHA), world.engine_of(BEN)
    asha.calendar_config = {**asha.calendar_config, "ics_url_set": True, "auto_join": True}
    ben.calendar_config = {**ben.calendar_config, "ics_url_set": True, "auto_join": False}
    planner.run_once()
    rules = planner.plans
    assert rules.rule(world.accounts.users.by_email(ASHA).id) == "all"
    assert rules.rule(world.accounts.users.by_email(BEN).id) == "manual"
    assert asha.calendar_config["auto_join"] is False            # Dialo arms each meeting itself now
    assert {"ics_url": None, "auto_join": False, "bot_name": None} in asha.calendar_calls


def test_one_unreachable_account_doesnt_stop_the_others(world, planner):
    asha, ben = world.engine_of(ASHA), world.engine_of(BEN)
    asha.down = True
    ben.rows = [planned(20, ben.account)]
    run = planner.run_once()
    assert run.failed == 1 and armed(ben) == {20: (True, True)}


def test_no_calendar_notetaker_joins_a_meeting_a_colleague_already_has_a_notetaker_in(world, planner):
    asha, ben = world.engine_of(ASHA), world.engine_of(BEN)
    soon = NOW + timedelta(minutes=1)
    asha.rows = [dict(planned(10, asha.account, at=soon), status="active")]
    ben.rows = [planned(20, ben.account, at=soon)]
    planner.run_once()
    assert armed(ben) == {20: (False, True)} and "already in" in planner.plans.plans_for([20])[20]["reason"]


def test_switches_and_rules_are_kept_per_person(world, planner):
    asha_id = world.accounts.users.by_email(ASHA).id
    asha = world.engine_of(ASHA)
    asha.rows = [planned(10, asha.account), planned(11, asha.account, native="222", guests=("a@atlas.test",))]
    planner.plans.set_rule(asha_id, "external")
    planner.plans.set_switch(asha_id, 10, False)
    planner.run_once()
    assert armed(asha) == {10: (False, True), 11: (False, True)}
    planner.plans.set_switch(asha_id, 10, None)                  # back to the rule
    planner.run_once()
    assert armed(asha)[10] == (True, True)


def test_past_meetings_are_left_alone(world, planner):
    asha = world.engine_of(ASHA)
    asha.rows = [planned(10, asha.account, at=NOW - timedelta(hours=3))]
    planner.run_once()
    assert asha.arming == []


def test_turned_off_people_are_not_planned(world, planner):
    admin = world.accounts.users.by_email(ASHA)
    ben = world.accounts.users.by_email(BEN)
    world.accounts.set_active(admin, ben.id, False)
    engine = world.engines[ben.engine_user_id]
    engine.rows = [planned(20, engine.account)]
    planner.run_once()
    assert engine.arming == []
