"""The live call in the browser: a banner sentence per notetaker state, the transcript tab first while live, the
bell polled for browser alerts, live-call choices on Profile, Home's "Live now", and a light state check."""
import json
import re
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path

import pytest

from dialo_intel import meeting_view, web_live_call
from dialo_intel.live_notes import LiveNotesStore
from dialo_intel.live_prefs import LivePrefs
from dialo_intel.notifications_store import NotificationStore
from tests.fakes import ORIGIN, ROW, World

ADMIN, REP = "admin@example.test", "rita@example.test"
STATIC = Path(meeting_view.__file__).parent / "static"


def live(status="active", **changes):
    return {**ROW, "status": status, "end_time": None, "data": {"title": "Renewal with Globex"}, **changes}


def banner_of(html: str) -> str:
    found = re.search(r'data-live-region="live-banner"[^>]*>(.*?)<!--/live:live-banner-->', html, re.S)
    assert found, "no live banner region"
    return unescape(found.group(1))


# ---- the banner ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("status, sentence, warn", [
    ("requested", "Dialo Notetaker is on its way to the meeting.", False),
    ("joining", "Dialo Notetaker is joining the meeting.", False),
    ("awaiting_admission", "Dialo Notetaker is waiting to be let in. Admit it from the Teams lobby (look under "
                           "Suspected threats); it leaves in 15 minutes.", True),
    ("needs_help", "Dialo Notetaker needs help to get in. Admit it from the Teams lobby (look under Suspected "
                   "threats), or check the meeting's guest settings.", True),
    ("active", "Dialo Notetaker is recording.", False),
    ("stopping", "Dialo Notetaker is leaving the meeting.", False),
])
def test_each_state_has_its_own_banner_sentence(tmp_path, status, sentence, warn):
    world = World(tmp_path, rows=[live(status)])
    banner = banner_of(world.client(ADMIN).get("/meetings/6").text)
    assert sentence in banner and "the notetaker is" not in banner
    assert ("live-banner warn" in banner) is warn and 'style="' not in banner


def test_the_banner_names_the_platforms_own_lobby():
    meet = meeting_view.live_banner("awaiting_admission", "google_meet", "Dialo Notetaker")
    assert "Google Meet waiting list" in meet["text"] and meet["warn"]
    assert "Zoom waiting room" in meeting_view.live_banner("needs_help", "zoom", "Dialo Notetaker")["text"]


# ---- a live call opens on what matters ---------------------------------------------------------------------------
def test_a_live_call_opens_on_the_transcript_and_says_where_live_notes_are(tmp_path):
    world = World(tmp_path, rows=[live()])
    page = unescape(world.client(ADMIN).get("/meetings/6").text)
    assert re.search(r'data-tab="transcript"[^>]*aria-selected="true"[^>]*data-tab-default', page)
    assert re.search(r'data-tab="notes"[^>]*aria-selected="false"', page)
    assert "Notes are written when the call ends; live notes are above." in page
    assert "Not analysed yet" not in page


def test_a_finished_call_still_opens_on_the_notes(tmp_path):
    world = World(tmp_path)
    page = world.client(ADMIN).get("/meetings/6").text
    assert re.search(r'data-tab="notes"[^>]*aria-selected="true"', page) and "data-tab-default" not in page


def test_the_tab_script_honours_the_pages_default_tab():
    script = (STATIC / "dialo.js").read_text(encoding="utf-8")
    assert "data-tab-default" in script


# ---- the bell, polled ------------------------------------------------------------------------------------------
def test_the_unread_count_is_a_small_json_answer_with_the_latest_alert(tmp_path):
    world = World(tmp_path, rows=[ROW])
    browser = world.client(ADMIN)
    me = world.accounts.users.by_email(ADMIN)
    empty = browser.get("/notifications/unread.json").json()
    assert (empty["unread"], empty["latest"]) == (0, None)
    bell = NotificationStore(world.settings.data_dir / "dialo.db")
    bell.add(me.id, "notetaker", "Renewal: admit Dialo Notetaker from the Teams lobby", meeting_id=6, dedupe="x")
    answer = browser.get("/notifications/unread.json").json()
    assert answer["unread"] == 1 and answer["latest"]["kind"] == "notetaker" and answer["latest"]["fresh"] is True
    assert answer["latest"]["link"] == "/meetings/6" and answer["latest"]["text"].startswith("Renewal")
    signed_out = World(tmp_path / "other").client().get("/notifications/unread.json", follow_redirects=False)
    assert signed_out.status_code in (303, 401)


def test_a_newer_notification_of_another_kind_never_hides_a_lobby_alert(tmp_path):
    world = World(tmp_path, rows=[ROW])
    browser = world.client(ADMIN)
    me = world.accounts.users.by_email(ADMIN)
    bell = NotificationStore(world.settings.data_dir / "dialo.db")
    bell.add(me.id, "notetaker", "Renewal: admit Dialo Notetaker from the Teams lobby", meeting_id=6, dedupe="a")
    bell.add(me.id, "analysis", "Notes are ready for Weekly sync", meeting_id=7, dedupe="b")
    answer = browser.get("/notifications/unread.json").json()
    assert answer["unread"] == 2 and answer["latest"]["kind"] == "notetaker"
    bell.mark_all_read(me.id)
    bell.add(me.id, "analysis", "Notes are ready for Pilot review", meeting_id=8, dedupe="c")
    assert browser.get("/notifications/unread.json").json()["latest"] is None      # nothing to alert about


def test_the_bell_stops_being_checked_well_inside_the_session_idle_time(tmp_path):
    default = World(tmp_path / "a", rows=[ROW]).client(ADMIN).get("/notifications/unread.json").json()
    assert default["check_for_s"] == 12 * 3600                                      # 24 h idle: half a day
    short = World(tmp_path / "b", rows=[ROW], session_idle_hours=2).client(ADMIN)
    assert short.get("/notifications/unread.json").json()["check_for_s"] == 3600   # never longer than half of it


def test_the_frame_script_polls_the_bell_and_offers_browser_alerts():
    script = (STATIC / "frame.js").read_text(encoding="utf-8")
    assert "/notifications/unread.json" in script and "30000" in script
    assert "Notification.requestPermission" in script and "data-browser-alerts" in script
    assert "innerHTML" not in script.split("watchBell", 1)[1]               # text only, never markup


# ---- choices on Profile ---------------------------------------------------------------------------------------------
def test_people_choose_live_notes_in_every_call_and_the_lobby_email(tmp_path):
    world = World(tmp_path, rows=[ROW])
    browser = world.client(ADMIN)
    profile = unescape(browser.get("/profile").text)
    assert "Live notes in every call" in profile and "Browser alerts" in profile and "data-browser-alerts" in profile
    done = browser.post("/profile/live-call", data={"live_notes": "on", "lobby_email": "on"}, headers=ORIGIN,
                        follow_redirects=False)
    assert done.status_code == 303 and done.headers["location"].endswith("#live-call")
    prefs, me = LivePrefs(world.settings.data_dir / "dialo.db"), world.accounts.users.by_email(ADMIN)
    assert prefs.live_notes_choice(me.id) is True and prefs.lobby_email(me.id) is True
    browser.post("/profile/live-call", data={"live_notes": "default"}, headers=ORIGIN)
    assert prefs.live_notes_choice(me.id) is None and prefs.lobby_email(me.id) is False


def test_only_admins_set_the_team_default(tmp_path):
    world = World(tmp_path, rows=[ROW])
    admin = world.client(ADMIN)
    world.add_person(REP)
    rep = world.client(REP)
    assert "Team default" in unescape(admin.get("/profile").text)
    assert "Team default" not in unescape(rep.get("/profile").text)
    assert rep.post("/profile/live-call/default", data={"on": "on"}, headers=ORIGIN).status_code == 403
    prefs = LivePrefs(world.settings.data_dir / "dialo.db")
    assert prefs.default_on() is False
    admin.post("/profile/live-call/default", data={"on": "on"}, headers=ORIGIN)
    assert prefs.default_on() is True
    assert world.accounts.users.audit()[0]["action"] == "changed the live notes default"


# ---- Home: live now --------------------------------------------------------------------------------------------------
def test_home_lists_the_persons_live_calls_first(tmp_path):
    rows = [live("awaiting_admission", id=8, native_meeting_id="81"), live("active", id=9, native_meeting_id="91"),
            dict(ROW, id=10)]
    world = World(tmp_path, rows=rows)
    home = unescape(world.client(ADMIN).get("/home").text)
    card = re.search(r'<section class="card live-now".*?</section>', home, re.S)
    assert card and home.index("live-now") < home.index("Ask Dialo anything")
    text = card.group(0)
    assert 'href="/meetings/9#transcript"' in text and 'href="/meetings/8#transcript"' in text
    assert "/meetings/10" not in text and "Suspected threats" in text and "Dialo Notetaker is recording." in text
    assert text.index("/meetings/8#") < text.index("/meetings/9#")             # the one that needs the rep first


def test_home_has_no_live_card_without_live_calls(tmp_path):
    world = World(tmp_path, rows=[ROW])
    assert "live-now" not in world.client(ADMIN).get("/home").text


# ---- the light state check -----------------------------------------------------------------------------------------
class FrozenClock:
    """Stands in for web_live_call's datetime: the state token counts minutes, so a test must not cross one."""
    at = datetime(2026, 12, 9, 14, 0, 5, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        return cls.at


def test_while_streaming_the_page_checks_a_small_state_answer(tmp_path, monkeypatch):
    monkeypatch.setattr(web_live_call, "datetime", FrozenClock)
    world = World(tmp_path, rows=[live()])
    browser = world.client(ADMIN)
    page = browser.get("/meetings/6").text
    sig = re.search(r'data-live-sig="([0-9a-f]+)"', page).group(1)
    assert 'data-live-sig-url="/meetings/6/live/state"' in page
    engine, reads = world.operator_engine, []
    engine.segments = lambda meeting_id: reads.append(meeting_id) or []
    answer = browser.get("/meetings/6/live/state")
    assert answer.status_code == 200 and answer.json() == {"sig": sig} and reads == []   # no transcript read
    LiveNotesStore(world.settings.data_dir / "dialo.db").turn_on(6, 1, 1)
    with_notes = browser.get("/meetings/6/live/state").json()["sig"]
    assert with_notes != sig                                                                # the notes changed
    monkeypatch.setattr(FrozenClock, "at", FrozenClock.at + timedelta(minutes=1))
    a_minute_on = browser.get("/meetings/6/live/state").json()["sig"]
    assert a_minute_on != with_notes                                                        # time left moved on
    world.operator_engine.rows = [dict(ROW)]
    assert browser.get("/meetings/6/live/state").json()["sig"] != a_minute_on              # the call ended
    assert browser.get("/meetings/999/live/state").status_code == 404


def test_the_live_script_uses_the_light_check_only_while_the_stream_runs():
    script = (STATIC / "live.js").read_text(encoding="utf-8")
    assert "data-live-sig-url" in script and "data-live-sig" in script
    assert 'credentials: "same-origin"' in script.split("data-live-sig-url", 1)[1]


def test_a_private_live_meeting_gives_a_teammate_no_state(tmp_path):
    from dialo_intel.private_store import PrivateStore
    world = World(tmp_path, rows=[live()])
    world.client(ADMIN)
    world.service.store.remember_meetings([live()])                             # who recorded it
    world.add_person("mo@example.test", "manager")
    manager = world.client("mo@example.test")
    assert manager.get("/meetings/6/live/state").status_code == 200              # the team's meetings are theirs to read
    admin = world.accounts.users.by_email(ADMIN)
    PrivateStore(world.settings.data_dir / "dialo.db").set_private(6, private=True, owner_engine_id=admin.engine_user_id,
                                                                  by_user_id=admin.id)
    assert manager.get("/meetings/6/live/state").status_code == 404


def test_someone_who_cannot_open_the_meeting_gets_no_state(tmp_path):
    world = World(tmp_path, rows=[live()])
    world.client(ADMIN)
    world.add_person(REP)
    assert world.client(REP).get("/meetings/6/live/state").status_code == 404
