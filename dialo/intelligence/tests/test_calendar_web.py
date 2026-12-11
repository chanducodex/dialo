from datetime import datetime, timedelta, timezone
from html import unescape

import pytest

from dialo_intel.web_calendar import clean_ics_url, upcoming
from tests.fakes import ORIGIN, ROW, World

ADMIN = "admin@example.test"
OUTLOOK = "https://outlook.office365.com/owa/calendar/abc@atlas.test/f00d/calendar.ics"


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


@pytest.mark.parametrize("url", [OUTLOOK, "https://outlook.live.com/owa/calendar/x/y/calendar.ics",
                                 "https://calendar.google.com/calendar/ical/x/private-y/basic.ics"])
def test_calendar_links_from_outlook_and_google_are_accepted(url):
    assert clean_ics_url(f"  {url} ") == url


def test_webcal_links_become_https():
    assert clean_ics_url("webcal://outlook.office365.com/a.ics") == "https://outlook.office365.com/a.ics"


@pytest.mark.parametrize("url", ["", "http://outlook.office365.com/a.ics", "https://evil.example/a.ics",
                                 "https://me@outlook.office365.com/a.ics", "https://outlook.office365.com:444/a.ics",
                                 "https://outlook.office365.com/a b.ics", "https://outlook.office365.com\\@evil/a",
                                 "https://outlook.office365.com/" + "a" * 2000])
def test_other_links_are_refused(url):
    assert clean_ics_url(url) is None


def test_upcoming_lists_calendar_meetings_soonest_first():
    later = dict(ROW, id=2, status="scheduled", data={"scheduled_at": "2026-12-09T10:00:00Z", "title": "Renewal"})
    sooner = dict(ROW, id=3, status="scheduled", data={"scheduled_at": "2026-12-08T09:00:00Z", "auto_join": False})
    undated = dict(ROW, id=4, status="idle", start_time=None, data={})
    items = upcoming([ROW, later, undated, sooner])
    assert [i["row"]["id"] for i in items] == [3, 2, 4]
    assert items[0]["auto_join"] is False and items[1]["ref"].title == "Renewal"


def test_connecting_a_calendar_joins_as_dialo_and_reads_it_at_once(world):
    browser = world.client(ADMIN)
    assert "Connect your Outlook calendar" in browser.get("/calendar").text
    done = browser.post("/calendar/connect", data={"ics_url": OUTLOOK, "rule": "external"}, headers=ORIGIN)
    assert "Calendar connected" in done.text and "Your calendars" in done.text
    cal = world.operator_engine.calendars()[0]
    # Dialo arms each meeting itself, so the engine's own auto-join stays off
    assert (cal["name"], cal["auto_join"], cal["bot_name"]) == ("Calendar", False, "Dialo Notetaker")
    assert world.operator_engine.synced == [cal["id"]]
    assert world.planner.plans.rule(world.accounts.users.by_email(ADMIN).id) == "external"
    assert OUTLOOK not in done.text                     # the secret link is never shown back


def test_a_bad_or_refused_link_is_explained_without_echoing_it(world):
    browser = world.client(ADMIN)
    bad = browser.post("/calendar/connect", data={"ics_url": "https://evil.example/c.ics"}, headers=ORIGIN)
    # no link reached the engine (signing in only set the notetaker's name)
    assert "ICS link" in bad.text and [c for c in world.operator_engine.calendar_calls if c["ics_url"] is not None] == []
    refused = browser.post("/calendar/connect", data={"ics_url": "https://outlook.office365.com/broken.ics"},
                           headers=ORIGIN)
    assert "couldn't use that calendar link" in unescape(refused.text) and "broken.ics" not in refused.text


def test_the_first_read_failing_is_reported(world):
    world.operator_engine.sync_result = {"last_sync": None, "last_error": "feed returned 404"}
    browser = world.client(ADMIN)
    page = browser.post("/calendar/connect", data={"ics_url": OUTLOOK}, headers=ORIGIN)
    assert "first read of the calendar failed" in page.text and "feed returned 404" in page.text
    synced = browser.post("/calendar/sync", headers=ORIGIN, follow_redirects=False)
    assert "could+not+be+read" in synced.headers["location"] and "404" not in synced.headers["location"]


TOMORROW = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0)


def planned(row_id=7, at=TOMORROW, title="Acme renewal", **data):
    return dict(ROW, id=row_id, status="scheduled", start_time=None, end_time=None,
                data={"scheduled_at": at.isoformat(), "title": title, "calendar_managed": True,
                      "attendees": [{"email": "sam@acme.test"}], **data})


def test_the_calendar_page_lists_meetings_with_what_dialo_decided(world):
    engine = world.operator_engine
    engine.calendar_config = {"ics_url_set": True, "ics_url_masked": "outlook.office365.com/…f00d",
                              "auto_join": True, "bot_name": "Vexa"}
    engine.rows = [ROW, planned()]
    browser = world.client(ADMIN)
    assert "Checking" in browser.get("/calendar").text              # not planned yet
    world.planner.run_once()
    page = unescape(browser.get("/calendar").text)
    assert "Acme renewal" in page and "Dialo Notetaker joins" in page and "Your rule: all your meetings" in page
    assert engine.calendar_config["bot_name"] == "Dialo Notetaker"
    assert engine.calendar_config["auto_join"] is False                # the planner took over from the engine
    home = unescape(browser.get("/").text)
    assert "Coming up" in home and "Acme renewal" in home and "Don't record" in home


def admin_id(world):
    return world.accounts.users.by_email(ADMIN).id


def test_the_recording_rule_is_saved_and_applied_on_the_next_pass(world):
    browser = world.client(ADMIN)
    engine = world.operator_engine
    engine.calendar_config = {**engine.calendar_config, "ics_url_set": True, "auto_join": True}
    engine.rows = [planned()]
    saved = browser.post("/calendar/rule", data={"rule": "manual"}, headers=ORIGIN)
    assert "Saved" in saved.text and world.planner.plans.rule(admin_id(world)) == "manual"
    assert engine.calendar_config["auto_join"] is False and engine.arming == []     # nothing runs inside the request
    world.planner.run_once()
    assert (7, False) in engine.arming
    assert "Pick which meetings" in browser.post("/calendar/rule", data={"rule": "sometimes"}, headers=ORIGIN).text


def test_one_meeting_can_be_switched_on_off_and_back_to_the_rule(world):
    browser = world.client(ADMIN)
    engine = world.operator_engine
    engine.rows = [ROW, planned()]
    off = browser.post("/calendar/meetings/7/record", data={"choice": "off", "back": "/"}, headers=ORIGIN,
                       follow_redirects=False)
    assert off.headers["location"].startswith("/?") and "Acme" not in off.headers["location"]
    assert world.planner.plans.switches() == {(7, admin_id(world)): (False, TOMORROW.isoformat())}
    world.planner.run_once()
    assert engine.arming[-1] == (7, False)
    browser.post("/calendar/meetings/7/record", data={"choice": "auto"}, headers=ORIGIN)
    world.planner.run_once()
    assert world.planner.plans.switches() == {} and engine.arming[-1] == (7, True)


@pytest.mark.parametrize("row_id, choice, words", [(99, "on", "isn't in your calendar"),
                                                    (6, "on", "already started or ended"),
                                                    (7, "maybe", "Choose record")])
def test_switching_is_refused_for_other_or_finished_meetings(world, row_id, choice, words):
    world.operator_engine.rows = [ROW, planned()]
    page = world.client(ADMIN).post(f"/calendar/meetings/{row_id}/record", data={"choice": choice, "back": "//evil"},
                                    headers=ORIGIN)
    assert words in unescape(page.text) and world.planner.plans.switches() == {}


def test_a_colleagues_meeting_shared_with_you_cant_be_switched(world):
    world.operator_engine.rows = [planned(), dict(planned(8), user_id=2)]       # visible to you, but theirs
    page = world.client(ADMIN).post("/calendar/meetings/8/record", data={"choice": "off"}, headers=ORIGIN)
    assert "isn't in your calendar" in unescape(page.text) and world.planner.plans.switches() == {}


def test_a_meeting_without_a_start_time_says_so_and_cant_be_switched(world):
    undated = dict(planned(9), status="idle", data={"title": "Someday", "calendar_managed": True})
    world.operator_engine.rows = [undated]
    world.operator_engine.calendar_config = {**world.operator_engine.calendar_config, "ics_url_set": True}
    browser = world.client(ADMIN)
    refused = browser.post("/calendar/meetings/9/record", data={"choice": "on"}, headers=ORIGIN)
    assert "no start time" in unescape(refused.text)


def test_replacing_the_calendar_link_keeps_the_rule(world):
    browser = world.client(ADMIN)
    browser.post("/calendar/connect", data={"ics_url": OUTLOOK}, headers=ORIGIN)
    assert world.planner.plans.rule(admin_id(world)) == "all"                    # first time: the default
    browser.post("/calendar/rule", data={"rule": "manual"}, headers=ORIGIN)
    browser.post("/calendar/connect", data={"ics_url": OUTLOOK}, headers=ORIGIN)  # the form hides the rule now
    assert world.planner.plans.rule(admin_id(world)) == "manual"


def test_with_the_planner_off_the_engine_decides(tmp_path):
    from tests.fakes import World

    world = World(tmp_path, plan_recordings=False)
    browser = world.client(ADMIN)
    engine = world.operator_engine
    browser.post("/calendar/connect", data={"ics_url": OUTLOOK, "rule": "all"}, headers=ORIGIN)
    assert engine.calendars()[0]["auto_join"] is True
    browser.post("/calendar/rule", data={"rule": "manual"}, headers=ORIGIN)
    assert engine.calendar_config["auto_join"] is False
    engine.rows = [planned()]
    browser.post("/calendar/meetings/7/record", data={"choice": "on"}, headers=ORIGIN)
    assert engine.arming == [(7, True)] and world.planner.run_once().armed == 0
    assert "planner is off" in unescape(browser.get("/calendar").text)


def test_sync_and_disconnect(world):
    browser = world.client(ADMIN)
    engine = world.operator_engine
    browser.post("/calendar/connect", data={"ics_url": OUTLOOK}, headers=ORIGIN)
    assert "checked just now" in browser.post("/calendar/sync", headers=ORIGIN).text
    cal = engine.calendars()[0]["id"]
    done = browser.post(f"/calendar/{cal}/disconnect", data={"confirm": "yes"}, headers=ORIGIN)
    assert "disconnected" in done.text and engine.calendars() == []


def test_a_switch_from_home_goes_back_home(world):
    world.operator_engine.rows = [planned()]
    done = world.client(ADMIN).post("/calendar/meetings/7/record", data={"choice": "off", "back": "/home"},
                                    headers=ORIGIN, follow_redirects=False)
    assert done.headers["location"].startswith("/home?")
