"""Meetings planned by hand, Send now / Send again / Cancel, the in-meeting chat, and repeat runs grouped."""
from datetime import datetime, timedelta, timezone
from html import unescape

import pytest

from dialo_intel import meeting_extras_view as extras
from dialo_intel.web_common import Pages, make_templates
from dialo_intel.web_meeting_extras import meeting_extras_router, parse_local
from dialo_intel.web_meetings import MeetingAccess
from tests.fakes import ORIGIN, ROW, World

ADMIN, SAM = "admin@example.test", "sam@example.test"
NOW = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
LINK = "https://teams.microsoft.com/l/meetup-join/abc"


def iso(moment):
    return moment.isoformat()


# ---- pure helpers ------------------------------------------------------------------------------------
def test_chat_times_are_read_as_milliseconds_seconds_or_offsets():
    row = {**ROW, "start_time": "2026-12-08T09:00:00"}
    lines = extras.chat_lines(row, [{"sender": "Ana", "text": "<b>hi</b>", "timestamp": 1796720460000},   # 09:01 (ms)
                                    {"sender": "Dialo Notetaker", "text": "Recording", "timestamp": 30, "is_from_bot": True},
                                    {"sender": "Ana", "text": "hi again", "timestamp": 1796720520},     # 09:02 (s)
                                    {"sender": "", "text": "", "timestamp": 1}, "junk"])
    assert [l.text for l in lines] == ["Recording", "<b>hi</b>", "hi again"]
    assert lines[0].from_bot and lines[0].when == datetime(2026, 12, 8, 9, 0, 30, tzinfo=timezone.utc)
    assert lines[1].when.tzinfo is not None


def test_chat_messages_from_the_row_and_the_engine_are_merged_once():
    row = {**ROW, "data": {"chat_messages": [{"sender": "Ana", "text": "hi", "timestamp": 10}]}}
    lines = extras.chat_lines(row, [{"sender": "Ana", "text": "hi", "timestamp": 10}])
    assert len(lines) == 1


def test_meeting_links_and_manual_plans():
    planned = {**ROW, "status": "scheduled", "constructed_meeting_url": LINK, "data": {"scheduled_at": iso(NOW)}}
    calendar = {**planned, "data": {"scheduled_at": iso(NOW), "calendar_managed": True}}
    assert extras.meeting_link(planned) == LINK and extras.meeting_link({**ROW, "data": {}}) is None
    assert extras.is_manual_plan(planned) and not extras.is_manual_plan(calendar)
    assert not extras.is_manual_plan(ROW)


@pytest.mark.parametrize("status, reason, hours, expected", [
    ("failed", "", 1, True), ("completed", "awaiting_admission_timeout", 2, True),
    ("completed", "stopped", 1, True), ("completed", "left_alone", 2, True), ("failed", "", 4, False),
    ("active", "", 0, False), ("awaiting_admission", "", 0, False), ("stopping", "", 0, False), ("", "", 0, False),
])
def test_send_again_is_offered_once_the_notetaker_is_out_within_three_hours(status, reason, hours, expected):
    row = {**ROW, "status": status, "constructed_meeting_url": LINK,
           "start_time": (NOW - timedelta(hours=hours)).replace(tzinfo=None).isoformat(),
           "data": {"completion_reason": reason} if reason else {}}
    assert extras.can_send_again(row, NOW) is expected


def test_send_again_counts_three_hours_from_when_the_notetaker_left():
    row = {**ROW, "status": "completed", "constructed_meeting_url": LINK,
           "start_time": (NOW - timedelta(hours=5)).replace(tzinfo=None).isoformat(),
           "end_time": (NOW - timedelta(hours=1)).replace(tzinfo=None).isoformat()}
    assert extras.can_send_again(row, NOW)
    assert not extras.can_send_again({**row, "end_time": (NOW - timedelta(hours=4)).replace(tzinfo=None).isoformat()}, NOW)
    assert not extras.can_send_again({**row, "constructed_meeting_url": None, "data": {}}, NOW)


def test_send_again_says_why():
    assert "didn't record" in extras.send_again_note({**ROW, "status": "failed"})
    assert "has left" in extras.send_again_note({**ROW, "status": "completed", "data": {"completion_reason": "left_alone"}})


def test_repeat_runs_of_one_meeting_show_as_one_row():
    first = {**ROW, "id": 6, "start_time": "2026-12-08T08:00:00"}
    again = {**ROW, "id": 9, "start_time": "2026-12-08T08:20:00"}
    other_day = {**ROW, "id": 4, "start_time": "2026-12-01T08:00:00"}
    colleague = {**ROW, "id": 11, "user_id": 2, "start_time": "2026-12-08T08:05:00"}
    entries = [{"row": r, "link": True} for r in (again, colleague, first, other_day)]
    grouped = extras.group_runs(entries)
    assert [e["row"]["id"] for e in grouped] == [9, 11, 4]
    assert grouped[0]["runs"] == 2 and grouped[0]["other_runs"] == (6,) and grouped[2]["runs"] == 1
    assert [r["id"] for r in extras.other_runs([first, again, other_day, colleague], again)] == [6]


def test_local_times_use_the_browsers_offset_and_fall_back_to_the_servers():
    assert parse_local("2026-12-09T10:30", "-480") == datetime(2026, 12, 9, 2, 30, tzinfo=timezone.utc)
    assert parse_local("2026-12-09T10:30", "").tzinfo is not None
    assert parse_local("not a time", "-480") is None and parse_local("2026-12-09T10:30", "99999") is not None


# ---- the pages ---------------------------------------------------------------------------------------
@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.use_router(meeting_extras_router(w.service, w.accounts, w.settings, Pages(make_templates()),
                                       MeetingAccess(w.service, w.accounts)))
    return w


def future_local(days=1):
    return (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M")


def test_planning_editing_and_cancelling_a_meeting(world):
    admin = world.client(ADMIN)
    assert 'name="meeting_url"' in admin.get("/plan").text
    done = admin.post("/plan", data={"title": "Acme follow-up", "when": future_local(), "tz_offset": "0",
                                     "meeting_url": LINK}, headers=ORIGIN, follow_redirects=False)
    assert done.status_code == 303 and done.headers["location"].startswith("/?")
    plan = world.operator_engine.rows[-1]
    assert plan["data"]["title"] == "Acme follow-up" and plan["data"]["scheduled_at"].endswith("+00:00")
    home = unescape(admin.get("/").text)
    assert "Acme follow-up" in home and f"/meetings/{plan['id']}/plan" in home
    admin.post(f"/meetings/{plan['id']}/plan", data={"title": "Acme renewal", "when": future_local(2), "tz_offset": "0",
                                                       "meeting_url": LINK}, headers=ORIGIN)
    assert world.operator_engine.rows[-1]["data"]["title"] == "Acme renewal"
    admin.post(f"/meetings/{plan['id']}/plan/cancel", headers=ORIGIN)
    assert plan["id"] in world.operator_engine.deleted


@pytest.mark.parametrize("fields, words", [
    ({"title": "", "when": "x", "meeting_url": LINK}, "Give the meeting a title"),
    ({"title": "A", "when": "nonsense", "meeting_url": LINK}, "Pick a date and time"),
    ({"title": "A", "when": "2001-01-01T10:00", "meeting_url": LINK}, "already passed"),
    ({"title": "A", "when": future_local(), "meeting_url": "https://evil.example/x"}, "Teams, Google Meet, Zoom or Jitsi"),
])
def test_bad_plans_are_explained(world, fields, words):
    page = world.client(ADMIN).post("/plan", data={**fields, "tz_offset": "0"}, headers=ORIGIN)
    assert words in unescape(page.text) and len(world.operator_engine.rows) == 1


def test_calendar_meetings_cant_be_edited_by_hand(world):
    world.operator_engine.rows = [ROW, {**ROW, "id": 7, "status": "scheduled", "constructed_meeting_url": LINK,
                                        "data": {"scheduled_at": iso(datetime.now(timezone.utc) + timedelta(days=1)),
                                                 "calendar_managed": True}}]
    page = world.client(ADMIN).post("/meetings/7/plan/cancel", headers=ORIGIN)
    assert "calendar" in unescape(page.text) and world.operator_engine.deleted == []


def test_send_now_sends_the_notetaker_to_a_planned_meeting(world):
    world.operator_engine.rows = [ROW, {**ROW, "id": 7, "status": "scheduled", "constructed_meeting_url": LINK,
                                        "data": {"scheduled_at": iso(datetime.now(timezone.utc) + timedelta(hours=1))}}]
    done = world.client(ADMIN).post("/meetings/7/send-now", headers=ORIGIN, follow_redirects=False)
    assert done.status_code == 303 and world.operator_engine.sent == [(LINK, "Dialo Notetaker")]


def test_send_again_for_a_meeting_the_notetaker_couldnt_record(world):
    recent = (datetime.now(timezone.utc) - timedelta(minutes=30)).replace(tzinfo=None).isoformat()
    world.operator_engine.rows = [{**ROW, "status": "failed", "start_time": recent, "constructed_meeting_url": LINK}]
    admin = world.client(ADMIN)
    assert "Send again" in admin.get("/meetings/6").text
    admin.post("/meetings/6/send-again", headers=ORIGIN)
    assert world.operator_engine.sent == [(LINK, "Dialo Notetaker")]
    world.operator_engine.rows = [{**ROW, "status": "completed", "constructed_meeting_url": LINK}]
    refused = admin.post("/meetings/6/send-again", headers=ORIGIN)
    assert "can't be sent again" in unescape(refused.text) and len(world.operator_engine.sent) == 1


def test_people_without_rights_cant_act_on_someone_elses_meeting(world):
    world.client(ADMIN)
    sam = world.client(SAM)
    for path in ("/meetings/6/send-now", "/meetings/6/send-again", "/meetings/6/plan/cancel"):
        assert "doesn't exist, or it isn't yours" in unescape(sam.post(path, headers=ORIGIN).text), path
    assert world.operator_engine.sent == [] and world.operator_engine.deleted == []


def test_the_meeting_page_has_a_chat_tab_and_lists_other_runs(world):
    world.operator_engine.chat = [{"sender": "Ana", "text": "<i>see deck</i>", "timestamp": 30}]
    world.operator_engine.rows = [ROW, {**ROW, "id": 9, "start_time": "2026-12-07T10:45:00"}]
    page = world.client(ADMIN).get("/meetings/9").text
    assert 'data-tab="chat"' in page and "&lt;i&gt;see deck&lt;/i&gt;" in page and "Ana" in page
    assert "/meetings/6" in page and "Other runs" in page


def test_the_meetings_list_groups_repeat_runs(world):
    world.operator_engine.rows = [ROW, {**ROW, "id": 9, "start_time": "2026-12-07T10:45:00"}]
    page = world.client(ADMIN).get("/").text
    assert "2 runs" in page and 'data-href="/meetings/9"' in page and 'data-href="/meetings/6"' not in page
