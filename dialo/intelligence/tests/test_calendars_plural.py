"""Several calendars per person: the engine's /user/calendars, the Calendar page, the planner and health."""
import json
from dataclasses import replace
from datetime import datetime, timezone
from html import unescape

import httpx
import pytest

from dialo_intel.engine_client import EngineClient, EngineError
from dialo_intel.plan_store import PlanStore
from dialo_intel.scheduler import RecordingPlanner
from tests.fakes import LEGACY_CALENDAR, ORIGIN, World

ADMIN = "admin@example.test"
WORK = "https://outlook.office365.com/owa/calendar/abc@atlas.test/f00d/calendar.ics"
HOME = "https://calendar.google.com/calendar/ical/x/private-beef/basic.ics"
CAL = "00000000-0000-4000-8000-000000000001"


# ---- the engine client ----------------------------------------------------------------------------
def engine_with(handler) -> EngineClient:
    client = httpx.Client(base_url="http://engine", transport=httpx.MockTransport(handler))
    return EngineClient("http://engine", "key", client=client)


def test_the_client_lists_adds_edits_removes_and_syncs_calendars():
    seen = []

    def handler(request: httpx.Request):
        seen.append((request.method, request.url.raw_path.decode(), json.loads(request.content or b"null")))
        if request.method == "GET" and request.url.path == "/user/calendars":
            return httpx.Response(200, json={"calendars": [{"id": CAL, "name": "Work"}]})
        if request.method == "DELETE":
            return httpx.Response(204)
        if request.url.path.endswith("/sync"):
            return httpx.Response(200, json={"last_sync": "2026-12-08T09:00:00Z", "last_error": None})
        return httpx.Response(200 if request.method == "PATCH" else 201, json={"id": CAL, "name": "Work"})

    engine = engine_with(handler)
    assert engine.calendars() == [{"id": CAL, "name": "Work"}]
    engine.add_calendar("Work", WORK, auto_join=False, bot_name="Dialo Notetaker")
    assert seen[-1] == ("POST", "/user/calendars",
                        {"name": "Work", "ics_url": WORK, "auto_join": False, "bot_name": "Dialo Notetaker"})
    engine.update_calendar(CAL, enabled=False)
    assert seen[-1] == ("PATCH", f"/user/calendars/{CAL}", {"enabled": False})
    engine.remove_calendar(CAL)
    assert seen[-1][:2] == ("DELETE", f"/user/calendars/{CAL}")
    assert engine.calendar_sync_one(CAL)["last_error"] is None and engine.calendar_status_one(CAL)["last_sync"]
    assert [s[:2] for s in seen[-2:]] == [("POST", f"/user/calendars/{CAL}/sync"), ("GET", f"/user/calendars/{CAL}/sync")]


@pytest.mark.parametrize("bad", ["../user", "a/b", "", "x" * 80, "id with space"])
def test_calendar_ids_that_could_walk_the_path_are_refused(bad):
    engine = engine_with(lambda request: httpx.Response(200, json={}))
    with pytest.raises(EngineError):
        engine.update_calendar(bad, enabled=False)


def test_a_refused_calendar_never_echoes_the_feed_link():
    engine = engine_with(lambda request: httpx.Response(409, text="limit for https://secret.example/feed.ics"))
    with pytest.raises(EngineError) as caught:
        engine.add_calendar("Work", "https://secret.example/feed.ics")
    assert caught.value.status == 409 and "secret" not in str(caught.value)


# ---- the Calendar page -------------------------------------------------------------------------------
@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def add(browser, name, url, **extra):
    return browser.post("/calendar/add", data={"name": name, "ics_url": url, **extra}, headers=ORIGIN)


def test_a_feed_connected_the_old_way_shows_as_one_calendar(world):
    engine = world.operator_engine
    engine.calendar_config = {**engine.calendar_config, "ics_url_set": True, "ics_url_masked": "outlook.office365.com/…f00d"}
    page = unescape(world.client(ADMIN).get("/calendar").text)
    assert "Your calendars" in page and ">Calendar<" in page and "outlook.office365.com/…f00d" in page
    assert WORK not in page


def test_adding_calendars_keeps_the_engines_auto_join_off_and_reads_each_one(world):
    browser = world.client(ADMIN)
    engine = world.operator_engine
    first = unescape(add(browser, "Work", WORK, rule="external").text)
    assert "Work calendar connected" not in first and "Calendar connected" in first   # no names in URLs
    assert engine.calendars()[0]["auto_join"] is False and engine.calendars()[0]["bot_name"] == "Dialo Notetaker"
    assert engine.synced == [engine.calendars()[0]["id"]]
    assert world.planner.plans.rule(world.accounts.users.by_email(ADMIN).id) == "external"
    add(browser, "Personal", HOME)
    page = unescape(browser.get("/calendar").text)
    assert "Work" in page and "Personal" in page and WORK not in page and HOME not in page
    assert world.planner.plans.rule(world.accounts.users.by_email(ADMIN).id) == "external"   # the rule stays


def test_adding_is_refused_for_bad_links_the_limit_and_engine_refusals(world):
    browser = world.client(ADMIN)
    engine = world.operator_engine
    assert "ICS link" in unescape(add(browser, "Work", "https://evil.example/c.ics").text)
    assert engine.calendars() == []
    refused = unescape(add(browser, "Work", "https://outlook.office365.com/broken.ics").text)
    assert "couldn't use that calendar link" in refused and "broken.ics" not in refused
    for n in range(10):
        add(browser, f"Cal {n}", WORK)
    assert "up to 10 calendars" in unescape(add(browser, "Eleven", WORK).text) and len(engine.calendars()) == 10


def test_a_calendar_needs_a_short_name(world):
    browser = world.client(ADMIN)
    assert "Give the calendar a name" in unescape(add(browser, "  ", WORK).text)
    assert "Give the calendar a name" in unescape(add(browser, "x" * 101, WORK).text)


def test_rename_replace_pause_resume_and_check_one_calendar(world):
    browser = world.client(ADMIN)
    engine = world.operator_engine
    add(browser, "Work", WORK)
    cal = engine.calendars()[0]["id"]
    assert "renamed" in unescape(browser.post(f"/calendar/{cal}/rename", data={"name": "Sales"}, headers=ORIGIN).text)
    assert engine.calendars()[0]["name"] == "Sales"
    assert "ICS link" in unescape(browser.post(f"/calendar/{cal}/replace", data={"ics_url": "nope"}, headers=ORIGIN).text)
    replaced = unescape(browser.post(f"/calendar/{cal}/replace", data={"ics_url": HOME}, headers=ORIGIN).text)
    assert "link replaced" in replaced and HOME not in replaced and engine.synced[-1] == cal
    assert "paused" in unescape(browser.post(f"/calendar/{cal}/pause", headers=ORIGIN).text)
    assert engine.calendars()[0]["enabled"] is False and engine.synced[-1] == cal      # a pause takes effect on a read
    assert "back on" in unescape(browser.post(f"/calendar/{cal}/resume", headers=ORIGIN).text)
    assert engine.calendars()[0]["enabled"] is True
    engine.calendar_sync_results[cal] = {"last_sync": None, "last_error": f"fetch {HOME}: 404"}
    checked = browser.post(f"/calendar/{cal}/sync", headers=ORIGIN, follow_redirects=False)
    assert "could+not+be+read" in checked.headers["location"] and "google" not in checked.headers["location"]
    page = unescape(browser.get("/calendar").text)
    assert "The last check failed" in page and "[link]" in page and HOME not in page


def test_disconnecting_needs_a_confirmation(world):
    browser = world.client(ADMIN)
    engine = world.operator_engine
    add(browser, "Work", WORK)
    add(browser, "Personal", HOME)
    cal = engine.calendars()[0]["id"]
    assert "Tick the box" in unescape(browser.post(f"/calendar/{cal}/disconnect", headers=ORIGIN).text)
    assert len(engine.calendars()) == 2
    done = unescape(browser.post(f"/calendar/{cal}/disconnect", data={"confirm": "yes"}, headers=ORIGIN).text)
    assert "disconnected" in done and [c["name"] for c in engine.calendars()] == ["Personal"]


@pytest.mark.parametrize("action", ["rename", "replace", "pause", "resume", "sync", "disconnect"])
def test_someone_elses_or_an_unknown_calendar_is_refused(world, action):
    browser = world.client(ADMIN)
    add(browser, "Work", WORK)
    page = browser.post(f"/calendar/00000000-0000-4000-8000-000000000099/{action}",
                        data={"name": "x", "ics_url": WORK, "confirm": "yes"}, headers=ORIGIN)
    assert "isn't one of your calendars" in unescape(page.text)
    assert world.operator_engine.calendar_updates == []


def test_the_page_makes_every_calendar_join_as_dialo(world):
    engine = world.operator_engine
    browser = world.client(ADMIN)
    add(browser, "Work", WORK)
    engine.update_calendar(engine.calendars()[0]["id"], bot_name="Vexa")
    browser.get("/calendar")
    assert engine.calendars()[0]["bot_name"] == "Dialo Notetaker"


def test_saving_the_rule_turns_every_calendars_own_auto_join_off(world):
    browser = world.client(ADMIN)
    engine = world.operator_engine
    add(browser, "Work", WORK)
    add(browser, "Personal", HOME)
    engine.update_calendar(engine.calendars()[1]["id"], auto_join=True)        # set elsewhere
    browser.post("/calendar/rule", data={"rule": "external"}, headers=ORIGIN)
    assert [c["auto_join"] for c in engine.calendars()] == [False, False]


def test_with_the_planner_off_every_calendar_follows_the_rule(tmp_path):
    world = World(tmp_path, plan_recordings=False)
    browser = world.client(ADMIN)
    engine = world.operator_engine
    add(browser, "Work", WORK, rule="all")
    add(browser, "Personal", HOME)
    assert [c["auto_join"] for c in engine.calendars()] == [True, True]
    browser.post("/calendar/rule", data={"rule": "manual"}, headers=ORIGIN)
    assert [c["auto_join"] for c in engine.calendars()] == [False, False]


# ---- the planner: take-over and hand-back cover every calendar --------------------------------------
NOW = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)


def two_calendars(engine, *, work_on, home_on):
    engine.add_calendar("Work", WORK, auto_join=work_on)
    engine.add_calendar("Personal", HOME, auto_join=home_on)


def test_the_first_pass_turns_off_auto_join_on_every_calendar(world, tmp_path):
    world.client(ADMIN)
    engine = world.operator_engine
    two_calendars(engine, work_on=False, home_on=True)
    planner = RecordingPlanner(world.accounts, PlanStore(tmp_path / "p.db"), world.settings, clock=lambda: NOW)
    planner.run_once()
    assert [c["auto_join"] for c in engine.calendars()] == [False, False]
    assert planner.plans.rule(world.accounts.users.by_email(ADMIN).id) == "all"     # one calendar was joining


def test_a_person_whose_calendars_all_had_auto_join_off_keeps_manual(world, tmp_path):
    world.client(ADMIN)
    two_calendars(world.operator_engine, work_on=False, home_on=False)
    planner = RecordingPlanner(world.accounts, PlanStore(tmp_path / "p.db"), world.settings, clock=lambda: NOW)
    planner.run_once()
    assert planner.plans.rule(world.accounts.users.by_email(ADMIN).id) == "manual"


def test_the_hand_back_sets_every_calendar_from_the_rule(world, tmp_path):
    world.client(ADMIN)
    engine = world.operator_engine
    two_calendars(engine, work_on=False, home_on=False)
    store = PlanStore(tmp_path / "h.db")
    store.set_rule(world.accounts.users.by_email(ADMIN).id, "external")
    off = RecordingPlanner(world.accounts, store, replace(world.settings, plan_recordings=False), clock=lambda: NOW)
    assert off.hand_back() == 1
    assert [c["auto_join"] for c in engine.calendars()] == [True, True]


# ---- System health lists every calendar ----------------------------------------------------------------
def test_health_lists_each_calendar_with_its_own_last_read(world):
    admin = world.client(ADMIN)
    engine = world.operator_engine
    two_calendars(engine, work_on=False, home_on=False)
    work, personal = (c["id"] for c in engine.calendars())
    engine.calendar_sync_results[work] = {"last_sync": "2026-12-08T09:00:00+00:00", "last_error": None}
    engine.calendar_sync_results[personal] = {"last_sync": None, "last_error": f"fetch {HOME}: 404"}
    page = unescape(admin.get("/admin/health").text)
    assert "Work" in page and "Personal" in page and "[link]" in page and HOME not in page


def test_a_legacy_feed_still_maps_to_its_engine_id(world):
    engine = world.operator_engine
    engine.calendar_config = {**engine.calendar_config, "ics_url_set": True}
    assert engine.calendars()[0]["id"] == LEGACY_CALENDAR
