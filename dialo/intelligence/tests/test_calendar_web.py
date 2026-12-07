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
    done = browser.post("/calendar/connect", data={"ics_url": OUTLOOK, "auto_join": "on"}, headers=ORIGIN)
    assert "Calendar connected" in done.text and "Connected" in done.text
    call = world.operator_engine.calendar_calls[0]
    assert call == {"ics_url": OUTLOOK, "auto_join": True, "bot_name": "Dialo Notetaker"}
    assert OUTLOOK not in done.text                     # the secret link is never shown back


def test_a_bad_or_refused_link_is_explained_without_echoing_it(world):
    browser = world.client(ADMIN)
    bad = browser.post("/calendar/connect", data={"ics_url": "https://evil.example/c.ics"}, headers=ORIGIN)
    assert "ICS link" in bad.text and world.operator_engine.calendar_calls == []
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


def test_the_calendar_page_lists_meetings_and_fixes_the_notetaker_name(world):
    engine = world.operator_engine
    engine.calendar_config = {"ics_url_set": True, "ics_url_masked": "outlook.office365.com/…f00d",
                              "auto_join": True, "bot_name": "Vexa"}
    engine.rows = [ROW, dict(ROW, id=7, status="scheduled",
                             data={"scheduled_at": "2026-12-09T10:00:00Z", "title": "Acme renewal"})]
    browser = world.client(ADMIN)
    page = browser.get("/calendar").text
    assert "Acme renewal" in page and "Joins" in page
    assert engine.calendar_config["bot_name"] == "Dialo Notetaker"
    assert "1</strong> upcoming meeting from your calendar" in browser.get("/").text


def test_auto_join_sync_and_disconnect(world):
    browser = world.client(ADMIN)
    engine = world.operator_engine
    assert "Auto-join is off" in browser.post("/calendar/auto-join", data={}, headers=ORIGIN).text
    assert engine.calendar_config["auto_join"] is False
    assert "checked just now" in browser.post("/calendar/sync", headers=ORIGIN).text
    assert "disconnected" in browser.post("/calendar/disconnect", headers=ORIGIN).text
    assert engine.calendar_calls[-1]["ics_url"] == ""
