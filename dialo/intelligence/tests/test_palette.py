"""The ⌘K command palette: its markup on every app page, and the meetings and accounts it searches."""
from datetime import datetime, timedelta, timezone

import pytest

from dialo_intel import web_palette
from dialo_intel.web_meetings import MeetingAccess
from dialo_intel.web_palette import MAX_MEETINGS, palette_router
from tests.fakes import ROW, World

ADMIN, SAM = "admin@example.test", "sam@example.test"


def meeting(row_id, days_ago, title=None, status="completed", **extra):
    start = (datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc) - timedelta(days=days_ago)).isoformat()
    data = {"title": title} if title else {}
    return dict(ROW, id=row_id, status=status, start_time=start, end_time=start, data=data, **extra)


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, rows=[meeting(6, 3, "Acme <b>renewal</b>"), meeting(7, 1, "Globex pricing"),
                              meeting(8, -1, "Planned call", status="scheduled")])
    w.use_router(palette_router(w.service, w.accounts, w.settings, None, MeetingAccess(w.service, w.accounts)))
    return w


def test_the_palette_lists_my_recent_meetings_newest_first(world):
    items = world.client(ADMIN).get("/palette/items")
    assert items.status_code == 200 and items.headers["cache-control"] == "no-store"
    meetings = items.json()["meetings"]
    assert [m["id"] for m in meetings] == [7, 6]                      # planned meetings aren't recordings yet
    assert meetings[1]["title"] == "Acme <b>renewal</b>"              # raw text: the page sets it with textContent
    assert set(meetings[0]) == {"id", "title", "when", "platform"} and meetings[0]["platform"] == "teams"
    assert items.json()["accounts"] == []                             # no meeting reports yet


def test_the_list_is_capped(world):
    world.operator_engine.rows = [meeting(100 + i, i, f"Call {i}") for i in range(MAX_MEETINGS + 5)]
    assert len(world.client(ADMIN).get("/palette/items").json()["meetings"]) == MAX_MEETINGS


def test_people_only_see_meetings_they_may_read(world):
    world.client(ADMIN)
    sam = world.client(SAM)
    assert sam.get("/palette/items").json()["meetings"] == []


def test_signed_out_browsers_get_no_items(world):
    assert world.client().get("/palette/items", follow_redirects=False).status_code == 303


def test_an_engine_outage_still_answers(world):
    world.operator_engine.down = True
    assert world.client(ADMIN).get("/palette/items").json() == {"meetings": [], "accounts": []}


# ---- the markup every app page carries ----------------------------------------------------------------
def test_every_app_page_has_the_palette_and_its_script(world):
    page = world.client(ADMIN).get("/home").text
    assert '<dialog id="palette"' in page and 'role="combobox"' in page and 'role="listbox"' in page
    assert "data-palette-open" in page and '<dialog id="shortcuts"' in page
    assert '/static/palette.js' in page and '/static/palette.css' in page
    assert "<script>" not in page                                      # no inline scripts (CSP script-src 'self')


def test_the_sign_in_page_has_no_palette(world):
    page = world.client().get("/login").text
    assert '<dialog id="palette"' not in page and "data-palette-open" not in page


def test_chat_has_the_dictation_button(world):
    page = world.client(ADMIN).get("/chat").text
    assert "data-dictate" in page and "/static/dictate.js" in page


def report(meeting_id, owner, title):
    from dialo_intel.models import Analysis, MeetingRef, StoredAnalysis
    from tests.test_analyze import SAMPLE
    when = datetime(2026, 12, 6, 9, 0, tzinfo=timezone.utc)
    return StoredAnalysis(meeting=MeetingRef(platform="zoom", native_id=str(meeting_id), meeting_id=meeting_id,
                                             owner_id=owner, title=title, started_at=when),
                          transcript_source="whisper", analysis=Analysis.model_validate(SAMPLE), analyzed_at=when)


def test_managers_also_find_the_teams_analysed_meetings(world):
    world.service.store.save(report(90, 99, "Colleague call with Initech"))
    admin = [m["title"] for m in world.client(ADMIN).get("/palette/items").json()["meetings"]]
    assert "Colleague call with Initech" in admin
    world.client(SAM)
    assert world.client(SAM).get("/palette/items").json()["meetings"] == []      # members: only what they may read


def test_one_open_reads_the_meeting_reports_once_and_builds_accounts_from_them(world, monkeypatch):
    world.service.store.save(report(90, 99, "Colleague call with Initech"))
    world.service.store.remember_meetings([{"id": 90, "user_id": 99, "platform": "zoom", "native_meeting_id": "90",
                                            "data": {"attendees": [{"email": "kim@initech.test"}]}}])
    calls = []
    real = web_palette.visible_analyses
    monkeypatch.setattr(web_palette, "visible_analyses", lambda *args: calls.append(args) or real(*args))
    items = world.client(ADMIN).get("/palette/items").json()
    assert len(calls) == 1
    assert items["accounts"] == [{"domain": "initech.test", "name": "Initech"}]
