"""The agenda from the calendar invite: what the organiser wrote, without the join boilerplate, as a short list."""
import time
from datetime import datetime, timedelta, timezone

from dialo_intel.agenda import (agenda_key, description_of, host_outside, invite_agenda, parse_agenda,
                                scheduled_end, teams_tenant)

TEAMS_BODY = (
    "Hi all, looking forward to it.\\n\\nAgenda:\\n1. Introductions\\n2. Pilot results from Northwind\\, week 3"
    "\\n3. Pricing and next steps\\n\\n"
    "________________________________________________________________________________\\n"
    "Microsoft Teams Need help?<https://aka.ms/JoinTeamsMeeting?omkt=en-US>\\n"
    "Join the meeting now<https://teams.microsoft.com/l/meetup-join/19%3ameeting_abc%40thread.v2/0>\\n"
    "Meeting ID: 123 456 789 012\\nPasscode: Xy7pQ2\\n"
    "________________________________\\nDial in by phone\\n+1 555-0100\\,\\,123456789# United States\\n"
    "Find a local number<https://dialin.teams.microsoft.com/abc>\\nPhone conference ID: 123 456 789#\\n"
    "For organizers: Meeting options<https://teams.microsoft.com/meetingOptions/> | Reset dial-in PIN\\n"
    "________________________________________________________________________________")
GOOGLE_BODY = (
    "Quarterly review with Globex.\n\n- Usage this quarter\n- Renewal terms\n* Open support tickets\n\n"
    "-::~:~::~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~::~:~::-\n"
    "Join with Google Meet: https://meet.google.com/abc-defg-hij\n"
    "Or dial: (US) +1 555-0101 PIN: 123456789#\n"
    "More phone numbers: https://tel.meet/abc-defg-hij?pin=123\n"
    "- Learn more about Meet at: https://support.google.com/a/users/answer/9282720\n"
    "Please do not edit this section.\n"
    "-::~:~::~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~:~::~:~::-")
ZOOM_BODY = (
    "Topics: security questionnaire; data residency; rollout plan\n\n"
    "Ada Lovelace is inviting you to a scheduled Zoom meeting.\n\nJoin Zoom Meeting\n"
    "https://us02web.zoom.us/j/123456789?pwd=abc\n\nMeeting ID: 123 456 789\nPasscode: 424242\n\n---\n\n"
    "One tap mobile\n+16465550102,,123456789#,,,,*424242# US (New York)\n\n---\n\nDial by your location\n"
    "• +1 646 555 0102 US (New York)\n• +1 669 555 0103 US (San Jose)\n\n"
    "Find your local number: https://us02web.zoom.us/u/abc")


def row_with(description=None, **data):
    event = {"component": {"name": "VEVENT", "properties": {
        "DTSTART": [{"value": "20261209T140000Z"}], "DTEND": [{"value": "20261209T143000Z"}],
        **({"DESCRIPTION": [{"value": description}]} if description is not None else {})}}}
    return {"id": 9, "platform": "teams", "status": "active",
            "data": {"scheduled_at": "2026-12-09T14:00:00+00:00",
                     "calendar_sources": [{"id": "cal-1", "name": "Work", "event": event}], **data}}


def test_teams_invite_numbered_agenda_without_the_join_block():
    items = parse_agenda(description_of(row_with(TEAMS_BODY)))
    assert items == ("Introductions", "Pilot results from Northwind, week 3", "Pricing and next steps")


def test_google_invite_bullets_and_never_the_meet_boilerplate():
    assert parse_agenda(GOOGLE_BODY) == ("Usage this quarter", "Renewal terms", "Open support tickets")


def test_zoom_invite_topics_line_and_never_its_dial_in_numbers():
    assert parse_agenda(ZOOM_BODY) == ("security questionnaire", "data residency", "rollout plan")


def test_a_horizontal_rule_of_the_organisers_own_never_hides_the_agenda():
    assert parse_agenda("Notes for Thursday\n---\n1. Intro\n2. Demo\n===\nThanks") == ("Intro", "Demo")


def test_dial_in_bullets_outside_a_join_block_are_never_items():
    assert parse_agenda("- Demo\n• +1 646 555 0102 US (New York)\n- Pricing") == ("Demo", "Pricing")


def test_prose_without_a_list_is_not_an_agenda():
    assert parse_agenda("Let's catch up about the pilot. Bring the numbers if you have them.") == ()
    assert parse_agenda("") == () and parse_agenda(None) == ()


def test_an_agenda_heading_takes_the_plain_lines_under_it_and_stops_at_a_blank_line():
    text = "Agenda\nWelcome\nDemo of the reporting module\n\nThanks, Ada"
    assert parse_agenda(text) == ("Welcome", "Demo of the reporting module")


def test_items_are_capped_trimmed_and_unique():
    text = "\n".join(f"- Item {n % 15}" for n in range(30)) + "\n- " + "x" * 300
    items = parse_agenda(text)
    assert len(items) == 12 and len(set(items)) == 12 and all(len(i) <= 120 for i in items)


def test_a_bullet_followed_by_a_long_run_of_spaces_parses_in_well_under_a_second():
    started = time.perf_counter()
    for bullet in ("•", "–", "a)", "o"):
        for space in (" ", "\xa0"):
            assert parse_agenda(bullet + space * 200_000) == ()
    assert time.perf_counter() - started < 0.5


def test_only_the_first_20000_characters_of_an_invite_are_read():
    text = "- Demo\n" + "x" * 20_000 + "\n- Pricing"
    assert parse_agenda(text) == ("Demo",)
    assert invite_agenda(row_with(text)) == ("Demo",)


def test_a_long_list_stops_at_its_twelfth_item_in_well_under_a_second():
    text = "".join(f"- {n:x}\n" for n in range(4096))
    started = time.perf_counter()
    items = parse_agenda(text)
    assert time.perf_counter() - started < 0.1
    assert items == tuple("0123456789ab")


def test_a_plain_description_field_and_the_series_master_are_read_too():
    assert description_of({"data": {"description": "Agenda:\n- One\n- Two"}}) == "Agenda:\n- One\n- Two"
    master = {"data": {"calendar_sources": [{"id": "c", "event": {
        "component": {"properties": {}}, "series_master": {"properties": {"DESCRIPTION": [{"value": "- Weekly sync"}]}}}}]}}
    assert parse_agenda(description_of(master)) == ("Weekly sync",)
    assert description_of({"data": {"calendar_sources": [{"id": "c", "name": "Work"}]}}) == ""
    assert description_of({}) == "" and description_of({"data": "junk"}) == ""


def test_invite_agenda_is_empty_when_the_engine_leaves_the_event_out():
    # the engine's API strips the raw invite from calendar sources: no agenda, and nothing breaks
    assert invite_agenda({"data": {"calendar_sources": [{"id": "c", "auto_join": True}]}}) == ()
    assert invite_agenda(row_with(TEAMS_BODY))[0] == "Introductions"


def test_the_scheduled_end_comes_from_the_invite_length():
    start = datetime(2026, 12, 9, 14, 0, tzinfo=timezone.utc)
    assert scheduled_end(row_with("x")) == start + timedelta(minutes=30)
    tz_event = row_with("x")
    tz_event["data"]["calendar_sources"][0]["event"]["component"]["properties"].update(
        DTSTART=[{"value": "20261209T090000", "parameters": {"TZID": "Eastern Standard Time"}}],
        DTEND=[{"value": "20261209T100000", "parameters": {"TZID": "Eastern Standard Time"}}])
    assert scheduled_end(tz_event) == start + timedelta(hours=1)          # same zone: the length is enough
    by_duration = row_with("x")
    props = by_duration["data"]["calendar_sources"][0]["event"]["component"]["properties"]
    props.pop("DTEND")
    props["DURATION"] = [{"value": "PT1H15M"}]
    assert scheduled_end(by_duration) == start + timedelta(hours=1, minutes=15)
    assert scheduled_end({"data": {"scheduled_at": "2026-12-09T14:00:00Z", "scheduled_end": "2026-12-09T14:45:00Z"}}) \
        == start + timedelta(minutes=45)
    assert scheduled_end({"data": {"scheduled_at": "2026-12-09T14:00:00Z"}}) is None


def test_agenda_keys_are_stable_and_ignore_case_and_spacing():
    assert agenda_key("Pricing and  next steps") == agenda_key("pricing and next steps")
    assert agenda_key("Pricing") != agenda_key("Demo") and len(agenda_key("Demo")) == 10


TID = "%7b%22Tid%22%3a%2211111111-2222-3333-4444-555555555555%22%2c%22Oid%22%3a%22x%22%7d"


def test_who_hosts_a_teams_meeting():
    url = f"https://teams.microsoft.com/l/meetup-join/19%3ameeting_abc%40thread.v2/0?context={TID}"
    assert teams_tenant(url) == "11111111-2222-3333-4444-555555555555"
    assert teams_tenant("https://teams.microsoft.com/meet/123?p=abc") == ""
    own = frozenset({"atlas.test"})
    organised = {"data": {"organizer": {"email": "kim@globex.test"}}}
    assert host_outside(organised, own) is True
    assert host_outside({"data": {"organizer_email": "ana@atlas.test"}}, own) is False
    in_event = row_with("x")
    in_event["data"]["calendar_sources"][0]["event"]["component"]["properties"]["ORGANIZER"] = [
        {"value": "mailto:ana@atlas.test"}]
    assert host_outside(in_event, own) is False
    linked = {"constructed_meeting_url": url, "data": {}}
    assert host_outside(linked, own, own_tenant="11111111-2222-3333-4444-555555555555") is False
    assert host_outside(linked, own, own_tenant="99999999-2222-3333-4444-555555555555") is True
    assert host_outside({"data": {}}, own) is None                         # nobody can tell
