"""Untitled meetings get a short AI title at analysis time; a title a person set is never replaced; and where
there is neither, a meeting is "Untitled meeting · <platform> · <date>", never the engine's id."""
import sqlite3
from datetime import datetime, timezone

import pytest

from dialo_intel import meeting_view as view
from dialo_intel import prompts
from dialo_intel.analyze import analysis_schema, analyze_meeting
from dialo_intel.models import Analysis, Line, MeetingRef, StoredAnalysis
from dialo_intel.store import Store
from tests.fakes import ORIGIN, ROW, World
from tests.test_analyze import SAMPLE, FakeLlm

ADMIN = "admin@example.test"
WHEN = datetime(2026, 12, 7, 10, 25, tzinfo=timezone.utc)
LINES = [Line(speaker="Sam", text="Our CAQH backlog hurts", start_ms=0)]


def stored(title=None, ai_title="", meeting_id=6, native_id="2908751753843158", platform="teams"):
    ref = MeetingRef(platform=platform, native_id=native_id, title=title, meeting_id=meeting_id,
                     owner_id=1, started_at=WHEN)
    return StoredAnalysis(meeting=ref, transcript_source="whisper", analyzed_at=WHEN, model="fake",
                          analysis=Analysis.model_validate({**SAMPLE, "ai_title": ai_title}))


# ---- the model's title is cleaned ---------------------------------------------------------------
@pytest.mark.parametrize("raw, clean", [
    ("  Acme   CAQH\nbacklog call  ", "Acme CAQH backlog call"),
    ('"Pricing review with Globex."', "Pricing review with Globex"),
    ("Title: Internal notetaker test", "Internal notetaker test"),
    ("one two three four five six seven eight nine ten eleven twelve",
     "one two three four five six seven eight nine ten"),
    (None, ""), (42, "42"), ("   ", ""),
])
def test_the_ai_title_is_cleaned(raw, clean):
    assert Analysis.model_validate({**SAMPLE, "ai_title": raw}).ai_title == clean


def test_older_analyses_without_a_title_still_load():
    assert Analysis.model_validate(SAMPLE).ai_title == ""


def test_the_title_is_long_enough_never_to_swamp_a_row():
    assert len(Analysis.model_validate({**SAMPLE, "ai_title": "x" * 500}).ai_title) <= 80


# ---- analysis time ----------------------------------------------------------------------------
def test_the_model_is_asked_for_a_title_and_it_is_kept():
    assert "ai_title" in analysis_schema()["required"]
    llm = FakeLlm({**SAMPLE, "ai_title": "Acme CAQH backlog discovery"})
    result = analyze_meeting(MeetingRef(platform="teams", native_id="123"), LINES, "whisper", llm)
    assert result.analysis.ai_title == "Acme CAQH backlog discovery"
    assert "ai_title" in llm.calls[0]["prompt"]


def test_the_title_rules_keep_it_short_plain_and_about_the_transcript():
    rules = prompts.TITLE_GUIDE
    assert "8 words" in rules and "transcript" in rules and "plain" in rules
    assert "private" in rules and "never" in rules.lower()


def test_a_title_the_person_set_is_never_replaced_by_analysis():
    llm = FakeLlm({**SAMPLE, "ai_title": "Something the model made up"})
    result = analyze_meeting(MeetingRef(platform="teams", native_id="1", title="Acme renewal"), LINES, "whisper", llm)
    assert result.meeting.title == "Acme renewal"
    assert view.stored_title(result) == "Acme renewal"


# ---- what a meeting is called -------------------------------------------------------------------
def test_a_real_title_wins_then_the_ai_title_then_the_untitled_label():
    assert view.display_title("Acme renewal", "teams", WHEN, "AI title") == "Acme renewal"
    assert view.display_title(None, "teams", WHEN, "AI title") == "AI title"
    assert view.display_title("   ", "teams", WHEN, " AI title ") == "AI title"
    assert view.display_title(None, "google_meet", WHEN, "") == "Untitled meeting · Google Meet · 07 Dec"
    assert view.display_title(None, "", None) == "Untitled meeting"


def test_a_stored_meeting_is_titled_without_showing_the_engine_id():
    assert view.stored_title(stored(title="Acme renewal", ai_title="AI")) == "Acme renewal"
    assert view.stored_title(stored(ai_title="Acme CAQH backlog call")) == "Acme CAQH backlog call"
    plain = view.stored_title(stored())
    assert plain == "Untitled meeting · Teams · 07 Dec" and "2908751753843158" not in plain


def test_a_row_is_titled_from_the_stored_titles_by_meeting_id():
    row = {**ROW, "id": 6, "data": {}}
    assert view.row_title(row, {"6": "Acme CAQH backlog call"}) == "Acme CAQH backlog call"
    assert view.row_title(row, {}) == "Untitled meeting · Teams · 07 Dec"
    named = {**ROW, "data": {"title": "Acme renewal"}}
    assert view.row_title(named, {"6": "Acme CAQH backlog call"}) == "Acme renewal"


# ---- the store -----------------------------------------------------------------------------------
def test_the_title_is_stored_beside_the_analysis_and_read_back_by_key(tmp_path):
    store = Store(tmp_path / "d.db")
    store.save(stored(ai_title="Acme CAQH backlog call", meeting_id=6))
    store.save(stored(meeting_id=7))
    assert store.ai_titles([6, 7, 99]) == {"6": "Acme CAQH backlog call"}
    assert store.ai_titles([]) == {}
    assert store.get(6).analysis.ai_title == "Acme CAQH backlog call"
    store.forget_meeting(6)
    assert store.ai_titles([6]) == {}


def test_a_database_made_before_titles_is_migrated_in_place(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript("CREATE TABLE analyses (meeting_key TEXT PRIMARY KEY, analyzed_at TEXT NOT NULL, "
                      "payload TEXT NOT NULL, owner_id INTEGER);")
    old_stored = stored(meeting_id=5)
    old.execute("INSERT INTO analyses VALUES ('5', ?, ?, 1)", (WHEN.isoformat(), old_stored.model_dump_json()))
    old.commit()
    old.close()
    store = Store(path)                               # opens and adds the nullable column
    assert store.get(5) is not None and store.ai_titles([5]) == {}
    store.save(stored(ai_title="Pricing call", meeting_id=5))
    assert store.ai_titles([5]) == {"5": "Pricing call"}
    Store(path)                                       # a second open leaves it as it is


# ---- where it shows --------------------------------------------------------------------------------
@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.service.llm = FakeLlm({**SAMPLE, "ai_title": "Acme CAQH backlog discovery"})
    return w


def analysed_untitled(world):
    world.service.analyze(world.operator_engine, 6)
    return world.service.store.get(6)


def test_an_untitled_meeting_is_named_by_its_analysis_everywhere_it_is_listed(world):
    admin = world.client(ADMIN)
    world.service.store.save(stored(ai_title="Acme CAQH backlog discovery", meeting_id=6))
    for path in ("/analytics/meetings?days=3650", "/emails"):
        page = admin.get(path).text
        assert "Acme CAQH backlog discovery" in page, path
        assert "2908751753843158" not in page and "Teams meeting 2908" not in page, path
    assert "Untitled meeting" not in admin.get("/emails").text


def test_without_an_ai_title_the_list_says_untitled_not_the_engine_id(world):
    admin = world.client(ADMIN)
    world.service.store.save(stored(meeting_id=6, native_id="2908"))
    page = admin.get("/analytics/meetings?days=3650").text
    assert "Untitled meeting · Teams · 07 Dec" in page and "Teams meeting 2908" not in page


def test_the_meetings_list_and_palette_use_the_ai_title(world):
    from dialo_intel.web_palette import palette_router
    from dialo_intel.web_meetings import MeetingAccess
    world.use_router(palette_router(world.service, world.accounts, world.settings, None,
                                    MeetingAccess(world.service, world.accounts)))
    admin = world.client(ADMIN)
    world.service.store.save(stored(ai_title="Acme CAQH backlog discovery", meeting_id=6))
    meetings = admin.get("/palette/items").json()["meetings"]
    assert meetings[0]["title"] == "Acme CAQH backlog discovery"
    assert "Acme CAQH backlog discovery" in admin.get("/").text


def test_a_name_a_person_gives_the_meeting_is_what_shows(world):
    admin = world.client(ADMIN)
    world.service.store.save(stored(ai_title="Acme CAQH backlog discovery", meeting_id=6))
    admin.post("/meetings/6/rename", data={"title": "Acme renewal"}, headers=ORIGIN)
    page = admin.get("/").text
    assert "Acme renewal" in page and "Acme CAQH backlog discovery" not in page
