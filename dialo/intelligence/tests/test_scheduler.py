"""The recording planner over everyone's engine accounts: it arms one notetaker per meeting, safely."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from dialo_intel.engine_client import EngineClient, EngineError
from dialo_intel.plan_store import PlanStore
from dialo_intel.scheduler import RecordingPlanner
from tests.fakes import LEGACY_CALENDAR, World

NOW = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
AT = NOW + timedelta(hours=2)
ASHA, BEN, CHEN = "asha@atlas.test", "ben@atlas.test", "chen@atlas.test"
TEAM = ("sam@acme.test", ASHA, BEN, CHEN)
ADMITTED = [{"to": "awaiting_admission"}, {"to": "active"}]


def planned(row_id, account, *, at=AT, native="111", guests=TEAM, **data):
    return {"id": row_id, "user_id": account, "platform": "teams", "native_meeting_id": native, "status": "scheduled",
            "start_time": None, "end_time": None,
            "data": {"scheduled_at": at.isoformat(), "attendees": [{"email": g} for g in guests],
                     "calendar_managed": True, "title": "Renewal", **data}}


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, rows=[])
    w.sign_in(ASHA)
    admin = w.accounts.users.by_email(ASHA)
    for email in (BEN, CHEN):                       # added by an admin, so colleagues can vouch for them
        w.accounts.invite(admin, email, "member")
        w.sign_in(email)
    return w


@pytest.fixture
def planner(world, tmp_path):
    return RecordingPlanner(world.accounts, PlanStore(tmp_path / "plans.db"), world.settings, clock=lambda: NOW)


def armed(engine):
    return {r["id"]: ((r.get("data") or {}).get("auto_join", True), (r.get("data") or {}).get("auto_join_user_set", False))
            for r in engine.rows if r.get("status") == "scheduled" and r.get("id") is not None}


def user_id(world, email):
    return world.accounts.users.by_email(email).id


def test_two_colleagues_in_one_meeting_get_one_notetaker(world, planner):
    asha, ben = world.engine_of(ASHA), world.engine_of(BEN)
    asha.rows, ben.rows = [planned(10, asha.account)], [planned(20, ben.account)]
    run = planner.run_once()
    assert armed(asha) == {10: (True, True)} and armed(ben) == {20: (False, True)}
    assert (run.armed, run.disarmed, run.failed, run.held) == (1, 1, 0, 0)
    plans = planner.plans.decisions_for([(10, AT), (20, AT)])
    assert plans[(20, AT.isoformat())]["recorder_id"] == user_id(world, ASHA)
    assert "asha" in plans[(20, AT.isoformat())]["reason"].lower()


def test_a_second_pass_changes_nothing(world, planner):
    asha = world.engine_of(ASHA)
    asha.rows = [planned(10, asha.account)]
    planner.run_once()
    calls = list(asha.arming)
    assert planner.run_once().armed == 0 and asha.arming == calls


def test_a_failed_disarm_holds_only_the_recorder_it_stood_down_for(world, planner):
    asha, ben, chen = world.engine_of(ASHA), world.engine_of(BEN), world.engine_of(CHEN)
    asha.rows = [planned(10, asha.account)]
    ben.rows = [planned(20, ben.account, auto_join=True, auto_join_user_set=True)]
    chen.rows = [planned(30, chen.account, guests=("sam@acme.test", CHEN))]   # Asha isn't on Chen's invite
    ben.arming_fails = {20}
    run = planner.run_once()
    assert armed(ben)[20][0] is True and armed(asha)[10][0] is False and run.held == 1
    assert armed(chen)[30] == (True, True)                    # Chen kept his own notetaker: never held


def test_a_row_that_isnt_armed_needs_no_disarming(world, planner):
    asha, ben = world.engine_of(ASHA), world.engine_of(BEN)
    asha.rows = [planned(10, asha.account)]
    ben.rows = [planned(20, ben.account, auto_join=False)]
    planner.run_once()
    assert (20, False) not in ben.arming and armed(asha)[10] == (True, True)


def test_a_failed_disarm_never_leaves_two_notetakers_armed(world, planner):
    asha, ben = world.engine_of(ASHA), world.engine_of(BEN)
    asha.rows = [planned(10, asha.account, auto_join=True, auto_join_user_set=True)]
    ben.rows = [planned(20, ben.account)]
    planner.plans.set_rule(user_id(world, ASHA), "manual")          # Asha steps back: Ben should take over
    asha.arming_fails = {10}
    run = planner.run_once()
    assert armed(asha)[10][0] is True and armed(ben)[20][0] is False and run.held == 1
    saved = planner.plans.decisions_for([(10, AT), (20, AT)])
    assert saved[(10, AT.isoformat())]["record"] is True and "tries again" in saved[(10, AT.isoformat())]["reason"]
    assert saved[(20, AT.isoformat())]["record"] is False and "Waiting" in saved[(20, AT.isoformat())]["reason"]
    asha.arming_fails = set()
    planner.run_once()
    assert armed(asha)[10][0] is False and armed(ben)[20][0] is True


def test_no_colleague_is_sent_after_the_recorders_notetaker_was_sent_away(world, planner):
    asha, ben = world.engine_of(ASHA), world.engine_of(BEN)
    soon = NOW + timedelta(minutes=1)
    asha.rows = [dict(planned(10, asha.account, at=soon, completion_reason="evicted", status_transition=ADMITTED),
                      status="completed", start_time=(NOW - timedelta(minutes=1)).isoformat())]
    ben.rows = [planned(20, ben.account, at=soon)]
    planner.run_once()
    assert armed(ben) == {20: (False, True)}
    reason = planner.plans.decisions_for([(20, soon)])[(20, soon.isoformat())]["reason"]
    assert "was in" in reason


def test_a_notetaker_stopped_in_the_lobby_covers_nothing(world, planner):
    asha, ben = world.engine_of(ASHA), world.engine_of(BEN)
    soon = NOW + timedelta(minutes=1)
    lobby = [{"to": "awaiting_admission"}]
    asha.rows = [dict(planned(10, asha.account, at=soon, completion_reason="stopped", status_transition=lobby),
                      status="completed", start_time=(NOW - timedelta(minutes=1)).isoformat())]
    ben.rows = [planned(20, ben.account, at=soon)]
    planner.run_once()
    assert armed(ben)[20][0] is True


def test_finished_notetakers_are_read_in_full_to_see_if_they_got_in(world, planner):
    asha, ben = world.engine_of(ASHA), world.engine_of(BEN)
    soon = NOW + timedelta(minutes=1)
    finished = dict(planned(10, asha.account, at=soon, completion_reason="evicted", status_transition=ADMITTED),
                    status="completed", start_time=(NOW - timedelta(minutes=1)).isoformat())
    listed = {**finished, "data": {k: v for k, v in finished["data"].items() if k != "status_transition"}}
    asha.rows = [finished]
    asha.meetings = lambda limit=50: [listed]                   # the list leaves the history out
    ben.rows = [planned(20, ben.account, at=soon)]
    planner.run_once()
    assert armed(ben)[20][0] is False


def test_a_colleagues_live_notetaker_covers_the_meeting(world, planner):
    asha, ben = world.engine_of(ASHA), world.engine_of(BEN)
    soon = NOW + timedelta(minutes=1)
    asha.rows = [dict(planned(10, asha.account, at=soon), status="active", start_time=NOW.isoformat())]
    ben.rows = [planned(20, ben.account, at=soon)]
    planner.run_once()
    assert armed(ben) == {20: (False, True)}


def test_the_first_pass_takes_over_from_the_engines_own_auto_join(world, planner):
    asha, ben = world.engine_of(ASHA), world.engine_of(BEN)
    asha.calendar_config = {**asha.calendar_config, "ics_url_set": True, "auto_join": True}
    ben.calendar_config = {**ben.calendar_config, "ics_url_set": True, "auto_join": False}
    planner.run_once()
    assert planner.plans.rule(user_id(world, ASHA)) == "all"
    assert planner.plans.rule(user_id(world, BEN)) == "manual"
    assert asha.calendar_config["auto_join"] is False             # Dialo arms each meeting itself now
    assert (LEGACY_CALENDAR, {"auto_join": False}) in asha.calendar_updates


def test_a_failed_takeover_is_tried_again(world, planner):
    asha = world.engine_of(ASHA)
    asha.calendar_config = {**asha.calendar_config, "ics_url_set": True, "auto_join": True}
    original = asha.update_calendar

    def refuse(*_args, **_kw):
        raise EngineError("The Dialo meeting engine refused that (503).", 503)

    asha.update_calendar = refuse
    planner.run_once()
    assert planner.plans.rule(user_id(world, ASHA)) is None        # not saved: the takeover runs again
    asha.update_calendar = original
    planner.run_once()
    assert planner.plans.rule(user_id(world, ASHA)) == "all" and asha.calendar_config["auto_join"] is False


def test_a_choice_made_meanwhile_is_never_overwritten_by_the_takeover(world, planner):
    asha = world.engine_of(ASHA)
    asha.calendar_config = {**asha.calendar_config, "ics_url_set": True, "auto_join": True}
    planner.plans.ensure_rule(user_id(world, ASHA), "external")
    planner.run_once()
    assert planner.plans.rule(user_id(world, ASHA)) == "external"


def test_with_planning_switched_off_nothing_is_touched(world, tmp_path):
    asha = world.engine_of(ASHA)
    asha.rows = [planned(10, asha.account)]
    asha.calendar_config = {**asha.calendar_config, "ics_url_set": True, "auto_join": True}
    off = RecordingPlanner(world.accounts, PlanStore(tmp_path / "off.db"), replace(world.settings, plan_recordings=False),
                           clock=lambda: NOW)
    assert off.run_once().armed == 0 and asha.arming == [] and asha.calendar_config["auto_join"] is True


def test_one_unreachable_account_doesnt_stop_the_others(world, planner):
    asha, ben = world.engine_of(ASHA), world.engine_of(BEN)
    asha.down = True
    ben.rows = [planned(20, ben.account)]
    run = planner.run_once()
    assert run.failed == 1 and armed(ben) == {20: (True, True)}


def test_an_unreadable_recorder_is_held_only_for_a_few_passes(world, planner):
    asha, ben = world.engine_of(ASHA), world.engine_of(BEN)
    team = ("sam@acme.test", ASHA, BEN)
    asha.rows, ben.rows = [planned(10, asha.account, guests=team)], [planned(20, ben.account, guests=team)]
    planner.run_once()                                            # Asha records; Ben stands down
    asha.down = True
    for _ in range(3):
        planner.run_once()
        assert armed(ben)[20][0] is False
    planner.run_once()                                            # still unreadable: Ben's notetaker goes
    assert armed(ben)[20][0] is True


def test_a_refused_account_is_treated_as_gone_at_once(world, planner):
    asha, ben = world.engine_of(ASHA), world.engine_of(BEN)
    asha.rows, ben.rows = [planned(10, asha.account)], [planned(20, ben.account)]
    planner.run_once()
    asha.key_works = False                                        # 401: the key no longer works
    planner.run_once()
    assert armed(ben)[20][0] is True


def test_a_malformed_row_is_skipped_without_stopping_anyone(world, planner):
    asha, ben = world.engine_of(ASHA), world.engine_of(BEN)
    asha.rows = [{"id": None, "status": "scheduled"}, {"status": "scheduled", "data": {}},
                 planned(10, asha.account, native="999")]
    ben.rows = [planned(20, ben.account)]
    run = planner.run_once()
    assert run.failed == 0 and armed(ben) == {20: (True, True)} and armed(asha)[10] == (True, True)


def test_meetings_planned_by_hand_stay_switched_on(world, planner):
    asha = world.engine_of(ASHA)
    by_hand = planned(10, asha.account)
    by_hand["data"].pop("calendar_managed")
    asha.rows = [by_hand]
    planner.plans.set_rule(user_id(world, ASHA), "manual")
    planner.run_once()
    assert armed(asha)[10][0] is True


def test_switches_and_rules_are_kept_per_person_and_occurrence(world, planner):
    asha_id = user_id(world, ASHA)
    asha = world.engine_of(ASHA)
    asha.rows = [planned(10, asha.account), planned(11, asha.account, native="222", guests=("a@atlas.test",))]
    planner.plans.set_rule(asha_id, "external")
    planner.plans.set_switch(asha_id, 10, AT, False, now=NOW)
    planner.run_once()
    assert armed(asha) == {10: (False, True), 11: (False, True)}
    asha.rows = [planned(10, asha.account, at=AT + timedelta(days=7))]       # the series moved on a week
    planner.run_once()
    assert armed(asha)[10][0] is True
    planner.plans.set_switch(asha_id, 10, AT + timedelta(days=7), None, now=NOW)
    assert planner.plans.switches() == {}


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


def test_a_request_wakes_the_loop():
    import threading

    planner = RecordingPlanner.__new__(RecordingPlanner)
    planner._wake = threading.Event()
    planner.request()
    done = threading.Event()
    planner.wait_for_work(60, done)                               # returns at once instead of waiting a minute
    assert not planner._wake.is_set()


def test_planned_meetings_are_read_page_by_page():
    pages = {0: [{"id": i} for i in range(100)], 100: [{"id": 100}]}
    seen = []

    def answer(request):
        offset = int(request.url.params["offset"])
        seen.append((request.url.params["status"], offset))
        return httpx.Response(200, json={"meetings": pages.get(offset, [])})

    client = EngineClient("http://engine.test", "key",
                          client=httpx.Client(base_url="http://engine.test", transport=httpx.MockTransport(answer)))
    assert len(client.planned_meetings()) == 101 and seen == [("scheduled", 0), ("scheduled", 100)]


def test_switching_the_planner_off_hands_recording_back_to_the_engine(world, tmp_path):
    store = PlanStore(tmp_path / "handback.db")
    on = RecordingPlanner(world.accounts, store, world.settings, clock=lambda: NOW)
    asha, ben = world.engine_of(ASHA), world.engine_of(BEN)
    for engine in (asha, ben):
        engine.calendar_config = {**engine.calendar_config, "ics_url_set": True, "auto_join": True}
    asha.rows, ben.rows = [planned(10, asha.account)], [planned(20, ben.account)]
    on.run_once()                                                 # Dialo took over: Ben's copy stood down
    store.set_rule(user_id(world, BEN), "manual")
    assert asha.calendar_config["auto_join"] is False and armed(ben)[20][0] is False
    off = RecordingPlanner(world.accounts, store, replace(world.settings, plan_recordings=False), clock=lambda: NOW)
    assert off.hand_back() == 3                                   # Asha, Ben and Chen
    assert asha.calendar_config["auto_join"] is True and armed(asha)[10] == (True, True)
    assert ben.calendar_config["auto_join"] is False and armed(ben)[20][0] is False    # Ben's rule is manual
    assert off.hand_back() == 0                                   # done once
    on.run_once()
    assert store.state("handed_back") == ""                       # planning again: hand back again next time


def test_the_hand_back_is_retried_when_an_engine_is_down(world, tmp_path):
    store = PlanStore(tmp_path / "retry.db")
    store.set_rule(user_id(world, ASHA), "all")
    world.engine_of(ASHA).down = True
    off = RecordingPlanner(world.accounts, store, replace(world.settings, plan_recordings=False), clock=lambda: NOW)
    assert off.hand_back() == 0 and store.state("handed_back") == ""
    world.engine_of(ASHA).down = False
    assert off.hand_back() == 1 and store.state("handed_back") == "done"


def test_the_cli_hands_back_on_request(world, tmp_path, monkeypatch, capsys):
    from dialo_intel import cli

    store = PlanStore(tmp_path / "dialo.db")
    store.set_rule(user_id(world, ASHA), "all")
    store.set_state("handed_back", "done")                        # even after an earlier hand-back
    asha = world.engine_of(ASHA)
    asha.calendar_config = {**asha.calendar_config, "ics_url_set": True, "auto_join": False}
    monkeypatch.setattr(cli, "build_accounts", lambda settings: world.accounts)
    assert cli.main(["--data-dir", str(tmp_path), "planner-handback"]) == 0
    assert asha.calendar_config["auto_join"] is True and "Handed 1" in capsys.readouterr().out
