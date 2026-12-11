"""Naming speakers: a transcript's speaker label ("Unknown speaker", a phone number) is mapped to a person, by
label only, and the name is used everywhere the transcript is: the page, talk stats, downloads, Dialo AI,
re-analysis and the rep's analytics. Only people who can act on the meeting may change it."""
import re
from datetime import datetime, timedelta, timezone
from html import unescape

import pytest

from dialo_intel.speakers_store import Link, Person, SpeakersStore
from tests.fakes import ORIGIN, ROW, World
from tests.test_analyze import SAMPLE, FakeLlm

ADMIN, SAM, MANAGER = "admin@example.test", "sam@example.test", "boss@example.test"
WORDS_10 = "one two three four five six seven eight nine ten"
GUEST = {"email": "pat.lee@northwindhealth.example", "name": "Pat Lee"}
SEGMENTS = [{"speaker": "Unknown speaker", "text": WORDS_10, "start": 0, "completed": True},
            {"speaker": "Unknown speaker", "text": WORDS_10, "start": 10, "completed": True},
            {"speaker": "Unknown speaker", "text": WORDS_10, "start": 20, "completed": True},
            {"speaker": "Guest 2", "text": WORDS_10, "start": 30, "completed": True},
            {"speaker": "Guest 2", "text": "Can you send the pricing and the contract over today?", "start": 40,
             "completed": True}]                                     # 12 s against 8 s: a 60/40 split


def recent_row(row_id=6, native="2908", days_ago=1, **extra):
    at = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return {**ROW, "id": row_id, "native_meeting_id": native, "start_time": at.strftime("%Y-%m-%dT%H:%M:%S"),
            "end_time": (at + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%S"),
            "data": {"attendees": [GUEST]}, **extra}


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, rows=[recent_row()])
    w.operator_engine.segments = lambda meeting_id: [dict(s) for s in SEGMENTS]
    w.service.store.remember_meetings(w.operator_engine.rows)
    return w


def name(browser, label, person, meeting_id=6, action="save"):
    return browser.post(f"/meetings/{meeting_id}/speakers", data={"label": label, "person": person, "action": action},
                        headers=ORIGIN, follow_redirects=False)


def speakers_on(html: str) -> set[str]:
    return set(re.findall(r'class="seg" data-speaker="([^"]*)"', unescape(html)))


# ---- naming changes what the page shows --------------------------------------------------------------------
def test_a_named_speaker_shows_by_name_in_the_transcript_and_talk_stats(world):
    admin = world.client(ADMIN)
    before = unescape(admin.get("/meetings/6").text)
    assert speakers_on(before) == {"Unknown speaker", "Guest 2"} and "talk share" not in before
    done = name(admin, "Unknown speaker", "admin@example.test")
    assert done.status_code == 303 and done.headers["location"].startswith("/meetings/6")
    after = unescape(admin.get("/meetings/6").text)
    assert speakers_on(after) == {"admin", "Guest 2"}
    assert "talk share 60%" in after                                  # the owner's share, now that Dialo knows them
    assert "was Unknown speaker" in after


def test_the_naming_form_suggests_the_invite_and_dialo_users(world):
    page = unescape(world.client(ADMIN).get("/meetings/6").text)
    options = set(re.findall(r'<option value="([^"]*)">', page.split('id="speaker-people"', 1)[1].split("</datalist>")[0]))
    assert {"Pat Lee <pat.lee@northwindhealth.example>", "admin <admin@example.test>"} <= options


def test_a_typed_name_matching_the_invite_links_that_person(world, tmp_path):
    admin = world.client(ADMIN)
    name(admin, "Guest 2", "Pat Lee")
    name(admin, "Unknown speaker", "Jordan from finance")
    names = SpeakersStore(tmp_path / "dialo.db").names(6)
    assert names["Guest 2"] == Person("Pat Lee", None, "pat.lee@northwindhealth.example")
    assert names["Unknown speaker"] == Person("Jordan from finance")
    assert speakers_on(admin.get("/meetings/6").text) == {"Jordan from finance", "Pat Lee"}


def test_clearing_a_name_goes_back_to_the_label(world):
    admin = world.client(ADMIN)
    name(admin, "Unknown speaker", "Jordan from finance")
    name(admin, "Unknown speaker", "", action="clear")
    assert speakers_on(admin.get("/meetings/6").text) == {"Unknown speaker", "Guest 2"}


def test_only_labels_in_the_transcript_can_be_named(world, tmp_path):
    admin = world.client(ADMIN)
    refused = name(admin, "Somebody else", "Jordan")
    assert refused.status_code == 303 and "error=" in refused.headers["location"]
    assert SpeakersStore(tmp_path / "dialo.db").names(6) == {}
    assert "error=" in name(admin, "Guest 2", "   ").headers["location"]


# ---- the names reach downloads, Dialo AI and re-analysis --------------------------------------------------------
def test_downloads_dialo_ai_and_reanalysis_use_the_names(world):
    admin = world.client(ADMIN)
    name(admin, "Unknown speaker", "admin@example.test")
    text = admin.get("/meetings/6/transcript.txt").text
    assert "admin: one two" in text and "Unknown speaker" not in text
    assert "Unknown speaker" not in admin.get("/meetings/6/transcript.vtt").text
    world.service.ask_llm = FakeLlm({"answer": "They asked for pricing.", "citations": []})
    admin.post("/meetings/6/ask", data={"question": "What did they ask for?"}, headers=ORIGIN)
    material = world.service.ask_llm.calls[0]["stdin_text"]
    assert "admin: one two" in material and "Unknown speaker" not in material
    world.service.llm = FakeLlm(SAMPLE)
    world.service.analyze(world.operator_engine, 6)
    transcript = world.service.llm.calls[0]["stdin_text"]                 # the system prompt names the label itself
    assert "admin: one two" in transcript and "Unknown speaker:" not in transcript


# ---- the rep page matches by Dialo user id -----------------------------------------------------------------------
def test_naming_the_rep_changes_their_talk_share_on_the_rep_page(world):
    admin = world.client(ADMIN)
    world.service.analyze(world.operator_engine, 6)
    user_id = world.accounts.users.by_email(ADMIN).id
    assert "couldn't match" in unescape(admin.get(f"/analytics/rep/{user_id}?days=7").text)
    name(admin, "Unknown speaker", "admin@example.test")
    rep_page = unescape(admin.get(f"/analytics/rep/{user_id}?days=7").text)
    assert "couldn't match" not in rep_page and "60%" in rep_page


# ---- who may change a name --------------------------------------------------------------------------------------
def test_a_colleague_without_access_cannot_change_a_mapping(world, tmp_path):
    world.client(ADMIN)
    sam = world.client(SAM)
    refused = name(sam, "Unknown speaker", "Sam")
    assert refused.status_code == 303 and "error=" in refused.headers["location"]
    assert SpeakersStore(tmp_path / "dialo.db").names(6) == {}


def test_a_manager_who_can_read_the_meeting_still_cannot_rename_its_speakers(world, tmp_path):
    admin_browser = world.client(ADMIN)
    world.client(MANAGER)
    admin = world.accounts.users.by_email(ADMIN)
    world.accounts.set_role(admin, world.accounts.users.by_email(MANAGER).id, "manager")
    manager = world.client(MANAGER)
    assert manager.get("/meetings/6").status_code == 200
    assert "data-speaker-chip" not in manager.get("/meetings/6").text
    assert "error=" in name(manager, "Unknown speaker", "Somebody").headers["location"]
    assert SpeakersStore(tmp_path / "dialo.db").names(6) == {}
    assert admin_browser.get("/meetings/6").status_code == 200


def test_an_admin_cannot_rename_speakers_in_a_colleagues_private_meeting(world, tmp_path):
    from dialo_intel.private_store import PrivateStore
    world.client(ADMIN)
    world.client(SAM)
    sam = world.engine_of(SAM)
    sam.rows = [recent_row(40, native="777", user_id=sam.account, data={})]
    world.service.store.remember_meetings(sam.rows)
    admin = world.client(ADMIN)
    assert name(admin, "Sam", "Jordan from finance", meeting_id=40).headers["location"].count("error=") == 0
    PrivateStore(tmp_path / "dialo.db").set_private(40, private=True, owner_engine_id=sam.account, by_user_id=2)
    refused = name(admin, "Sam", "Somebody else", meeting_id=40)
    assert "error=" in refused.headers["location"]
    assert SpeakersStore(tmp_path / "dialo.db").names(40)["Sam"].name == "Jordan from finance"


def test_a_label_is_named_exactly_as_the_transcript_has_it(world):
    from dialo_intel.models import Line
    world.captions.lines = lambda meeting_id: [Line(speaker="Ana Ruiz ", text=" ".join([WORDS_10] * 10), start_ms=0)]
    admin = world.client(ADMIN)
    done = name(admin, "Ana Ruiz ", "Pat Lee")                           # a caption name with a space at its end
    assert "error=" not in done.headers["location"]
    assert speakers_on(admin.get("/meetings/6").text) == {"Pat Lee"}


def test_a_speaker_label_that_looks_like_html_is_shown_as_text(world):
    world.operator_engine.segments = lambda meeting_id: [
        {"speaker": '<img src=x onerror="alert(1)">', "text": WORDS_10, "start": 0, "completed": True}]
    page = world.client(ADMIN).get("/meetings/6").text
    assert "<img src=x" not in page and "&lt;img src=x" in page


# ---- later runs of the same meeting link ------------------------------------------------------------------------
def test_a_confirmed_name_is_reused_for_later_runs_of_the_same_link(world):
    later, other = recent_row(7, days_ago=0.5), recent_row(8, native="5551", days_ago=0.5)
    world.operator_engine.rows = [later, other, *world.operator_engine.rows]
    world.service.store.remember_meetings([later, other])
    admin = world.client(ADMIN)
    name(admin, "Unknown speaker", "Jordan from finance")
    reused = unescape(admin.get("/meetings/7").text)
    assert "Jordan from finance" in speakers_on(reused) and "named on another run" in reused
    assert "Unknown speaker" in speakers_on(admin.get("/meetings/8").text)    # another link: untouched


def test_names_from_a_private_run_never_reach_the_links_other_runs(world, tmp_path):
    from dialo_intel.private_store import PrivateStore
    later = recent_row(7, days_ago=0.5)
    world.operator_engine.rows = [later, *world.operator_engine.rows]
    world.service.store.remember_meetings([later])
    admin = world.client(ADMIN)
    name(admin, "Unknown speaker", "Jordan from finance")                 # named while run 6 was open to the team
    PrivateStore(tmp_path / "dialo.db").set_private(6, private=True, owner_engine_id=1, by_user_id=1)
    assert "Jordan from finance" in speakers_on(admin.get("/meetings/6").text)     # the private run keeps its own
    assert "Jordan from finance" not in speakers_on(admin.get("/meetings/7").text)
    name(admin, "Guest 2", "Pat Lee")                                     # named while private
    assert "Pat Lee" not in speakers_on(admin.get("/meetings/7").text)


def test_a_live_run_keeps_the_platforms_labels_until_the_call_is_over(world):
    live = {**recent_row(9, days_ago=0), "status": "active", "end_time": None}
    world.operator_engine.rows = [live, *world.operator_engine.rows]
    world.service.store.remember_meetings([live])
    admin = world.client(ADMIN)
    name(admin, "Unknown speaker", "Jordan from finance")              # confirmed on run 6, reused by the link
    page = unescape(admin.get("/meetings/9").text)
    assert speakers_on(page) == {"Unknown speaker", "Guest 2"}            # the live stream matches lines by label
    assert "Names show in the transcript once the call is over." in page


def test_deleting_a_meeting_forgets_its_speaker_names(world, tmp_path):
    admin = world.client(ADMIN)
    name(admin, "Unknown speaker", "Jordan from finance")
    admin.post("/meetings/6/delete", data={"confirm": "delete"}, headers=ORIGIN)
    assert SpeakersStore(tmp_path / "dialo.db").names(6) == {}


def test_deleting_a_meeting_takes_the_names_confirmed_on_it_off_its_links_other_runs(world):
    later = recent_row(7, days_ago=0.5)
    world.operator_engine.rows = [later, *world.operator_engine.rows]
    world.service.store.remember_meetings([later])
    admin = world.client(ADMIN)
    name(admin, "Unknown speaker", "Jordan from finance")
    assert "Jordan from finance" in speakers_on(admin.get("/meetings/7").text)
    admin.post("/meetings/6/delete", data={"confirm": "delete"}, headers=ORIGIN)
    assert speakers_on(admin.get("/meetings/7").text) == {"Unknown speaker", "Guest 2"}


def test_naming_still_answers_when_the_engine_drops_while_saving(world, tmp_path):
    admin = world.client(ADMIN)
    admin.get("/meetings/6")
    reads = []

    def flaky(engine, meeting_id, settled=False):
        reads.append(meeting_id)
        if len(reads) > 1:
            from dialo_intel.engine_client import EngineError
            raise EngineError("Cannot reach the Dialo meeting engine (ConnectError). Is the stack up?")
        return original(engine, meeting_id, settled)

    original, world.service._platform_transcript = world.service._platform_transcript, flaky
    done = name(admin, "Unknown speaker", "Jordan from finance")
    assert done.status_code == 303 and "error=" not in done.headers["location"]
    assert SpeakersStore(tmp_path / "dialo.db").names(6)["Unknown speaker"].name == "Jordan from finance"


# ---- the store ---------------------------------------------------------------------------------------------------
def test_a_runs_own_name_beats_the_links_and_links_belong_to_one_account(tmp_path):
    store = SpeakersStore(tmp_path / "s.db")
    link = Link(1, "teams", "2908")
    store.set_name(6, "Guest", Person("Pat Lee"), by_user_id=1, link=link)
    store.set_name(7, "Guest", Person("Lee Pat"), by_user_id=1, link=None)
    assert store.names(7, link)["Guest"] == Person("Lee Pat")
    assert store.names(9, link)["Guest"] == Person("Pat Lee", reused=True)
    assert store.names(9, Link(2, "teams", "2908")) == {}                   # another account's run of that link
    assert store.names(9) == {}


def test_linked_users_by_meeting(tmp_path):
    from dialo_intel.models import MeetingRef
    store = SpeakersStore(tmp_path / "s.db")
    store.set_name(6, "Unknown speaker", Person("Asha Rao", 3, "asha@example.test"), by_user_id=1,
                   link=Link(1, "teams", "2908"))
    refs = [MeetingRef(platform="teams", native_id="2908", meeting_id=6, owner_id=1),
            MeetingRef(platform="teams", native_id="2908", meeting_id=7, owner_id=1),
            MeetingRef(platform="zoom", native_id="1", meeting_id=8, owner_id=1)]
    assert store.linked_users(refs) == {6: {3: "Asha Rao"}, 7: {3: "Asha Rao"}}


def test_a_private_runs_names_stay_with_that_run(tmp_path):
    from dialo_intel.models import MeetingRef
    store = SpeakersStore(tmp_path / "s.db", private_ids=lambda: frozenset({6}))
    store.set_name(6, "Guest", Person("Asha Rao", 3), by_user_id=1, link=Link(1, "teams", "2908"))
    assert store.names(6, Link(1, "teams", "2908"))["Guest"].name == "Asha Rao"
    assert store.names(7, Link(1, "teams", "2908")) == {}
    refs = [MeetingRef(platform="teams", native_id="2908", meeting_id=m, owner_id=1) for m in (6, 7)]
    assert store.linked_users(refs) == {6: {3: "Asha Rao"}}
