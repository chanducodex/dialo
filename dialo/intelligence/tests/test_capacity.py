"""The notetaker cap (DIALO_MAX_LIVE_NOTETAKERS): past it a manual send is refused and the planner leaves a meeting
that is about to start unarmed, both saying "Dialo is at capacity"; System health shows the live count against the cap."""
import threading
import time
from datetime import datetime, timedelta, timezone
from html import unescape
from urllib.parse import unquote_plus

import pytest

from dialo_intel import capacity
from dialo_intel.plan_store import PlanStore
from dialo_intel.recording_plan import Decision, Planned
from dialo_intel.scheduler import RecordingPlanner
from tests.fakes import ORIGIN, ROW, World

ADMIN, SAM = "admin@example.test", "sam@example.test"
TEAMS = "https://teams.microsoft.com/meet/2908751753843158?p=abc123"
NOW = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)


def live_row(row_id: int, native: str = "555") -> dict:
    return dict(ROW, id=row_id, platform="teams", native_meeting_id=native, status="active", end_time=None)


def error_of(response) -> str:
    assert response.status_code == 303
    return unquote_plus(response.headers["location"])


@pytest.fixture
def world(tmp_path):
    world = World(tmp_path, max_live_notetakers=1)
    world.client(ADMIN)
    return world


def sam_is_recording(world: World) -> None:
    world.client(SAM)
    world.engine_of(SAM).rows = [live_row(41)]


# ---- manual sends ------------------------------------------------------------------------------------------------
def test_the_cap_refuses_a_manual_send_with_a_clear_reason(world):
    sam_is_recording(world)
    sent = world.client(ADMIN).post("/join", data={"meeting_url": TEAMS}, headers=ORIGIN, follow_redirects=False)
    assert "Dialo is at capacity" in error_of(sent) and world.operator_engine.sent == []


def test_under_the_cap_the_send_goes(world):
    sent = world.client(ADMIN).post("/join", data={"meeting_url": TEAMS}, headers=ORIGIN, follow_redirects=False)
    assert "capacity" not in error_of(sent) and len(world.operator_engine.sent) == 1


def test_a_cap_of_zero_means_no_limit(tmp_path):
    world = World(tmp_path, max_live_notetakers=0)
    world.client(ADMIN)
    world.operator_engine.rows = [ROW, live_row(40), live_row(41, "556")]
    sent = world.client(ADMIN).post("/join", data={"meeting_url": TEAMS}, headers=ORIGIN, follow_redirects=False)
    assert "capacity" not in error_of(sent) and len(world.operator_engine.sent) == 1


def test_send_now_is_refused_at_capacity(world):
    sam_is_recording(world)
    soon = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    world.operator_engine.rows = [ROW, {**ROW, "id": 7, "status": "scheduled", "constructed_meeting_url": TEAMS,
                                        "data": {"scheduled_at": soon}}]
    sent = world.client(ADMIN).post("/meetings/7/send-now", data={"anyway": "1"}, headers=ORIGIN,
                                    follow_redirects=False)
    assert "Dialo is at capacity" in error_of(sent) and world.operator_engine.sent == []


def test_send_again_is_refused_at_capacity(world):
    sam_is_recording(world)
    recent = (datetime.now(timezone.utc) - timedelta(minutes=30)).replace(tzinfo=None).isoformat()
    world.operator_engine.rows = [{**ROW, "status": "failed", "start_time": recent, "constructed_meeting_url": TEAMS}]
    sent = world.client(ADMIN).post("/meetings/6/send-again", data={"anyway": "1"}, headers=ORIGIN,
                                    follow_redirects=False)
    assert "Dialo is at capacity" in error_of(sent) and world.operator_engine.sent == []


def test_an_engine_that_hangs_is_not_counted_and_cant_hold_the_send_up(world, monkeypatch):
    world.client(SAM)
    hang = threading.Event()
    world.engine_of(SAM).running_bots = lambda timeout=None: (hang.wait(10), [live_row(41)])[1]
    monkeypatch.setattr(capacity, "COUNT_DEADLINE_S", 0.3)
    try:
        started = time.monotonic()
        count = capacity.live_count(world.accounts, cap=1)
        assert time.monotonic() - started < 1.5
        assert count.live == 0 and count.complete is False and not count.at_capacity
    finally:
        hang.set()


# ---- the planner -------------------------------------------------------------------------------------------------
def planned(row_id: int, account: int, at: datetime, native: str) -> dict:
    return {"id": row_id, "user_id": account, "platform": "teams", "native_meeting_id": native, "status": "scheduled",
            "start_time": None, "end_time": None,
            "data": {"scheduled_at": at.isoformat(), "attendees": [{"email": "guest@customer.test"}],
                     "calendar_managed": True, "title": "Renewal"}}


def auto_join(engine, row_id: int):
    return next((r.get("data") or {}).get("auto_join", True) for r in engine.rows if r["id"] == row_id)


@pytest.fixture
def planner(world, tmp_path):
    return RecordingPlanner(world.accounts, PlanStore(tmp_path / "plans.db"), world.settings, clock=lambda: NOW)


def test_the_planner_leaves_a_meeting_about_to_start_unarmed_at_capacity(world, planner):
    sam_is_recording(world)
    soon, later = NOW + timedelta(minutes=2), NOW + timedelta(hours=3)
    mine = world.engine_of(ADMIN)
    mine.rows =[planned(70, mine.account, soon, "701"), planned(71, mine.account, later, "702")]
    planner.run_once()
    assert auto_join(mine, 70) is False                     # starts within minutes: no room for it
    assert auto_join(mine, 71) is True                      # hours away: decided again when it comes up
    saved = planner.plans.decisions_for([(70, soon)])[(70, soon.isoformat())]
    assert saved["record"] is False and saved["reason"].startswith("Dialo is at capacity")
    world.engine_of(SAM).rows = []                          # Sam's call ended: room again on the next pass
    planner.run_once()
    assert auto_join(mine, 70) is True


def test_a_meeting_left_unarmed_at_capacity_shows_why_under_not_recorded(world):
    sam_is_recording(world)
    start = (datetime.now(timezone.utc) - timedelta(days=1)).replace(second=0, microsecond=0)
    mine = world.engine_of(ADMIN)
    mine.rows = [planned(70, mine.account, start, "701")]
    RecordingPlanner(world.accounts, world.planner.plans, world.settings,
                     clock=lambda: start - timedelta(minutes=2)).run_once()
    mine.rows = []                                          # the engine drops a one-off meeting's row once it's over
    page = unescape(world.client(ADMIN).get("/?status=not_recorded").text)
    assert "Renewal" in page and "Dialo is at capacity" in page


def test_the_earliest_meetings_get_the_free_places():
    items = {i: Planned(i, 1, "teams", str(i), NOW + timedelta(minutes=minutes), (), False, False)
             for i, minutes in ((1, 4), (2, 1), (3, 3))}
    decisions = [Decision(i, 1, True, "Your rule: all your meetings", 1) for i in items]
    kept = capacity.limit_plan(decisions, items, live=1, cap=3, now=NOW)
    assert {d.row_id: d.record for d in kept} == {1: False, 2: True, 3: True}
    assert next(d for d in kept if d.row_id == 1).recorder_id is None


# ---- System health and Connections ----------------------------------------------------------------------------
def test_connections_shows_admins_the_cap(world):
    page = unescape(world.client(ADMIN).get("/connections").text)
    assert "Notetakers at once" in page and "at most 1" in page


def test_health_shows_the_live_count_against_the_cap_and_warns_at_capacity(world):
    sam_is_recording(world)
    page = unescape(world.client(ADMIN).get("/admin/health").text)
    assert "Live notetakers" in page and "1 of 1" in page and "at capacity" in page
    world.engine_of(SAM).rows = []
    calm = unescape(world.client(ADMIN).get("/admin/health").text)
    assert "0 of 1" in calm and "at capacity" not in calm
