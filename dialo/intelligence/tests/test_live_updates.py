"""Live pages update in place: only the parts that change, never a whole-page reload that drops the open tab, the
scroll position, a playing recording or a half-typed note."""
import re

import pytest

from tests.fakes import ROW, World

ADMIN = "admin@example.test"
LIVE_PARTS = {"status", "live-banner", "live-notes", "talk", "count-transcript", "count-chat", "segments", "chat",
              "facts", "people", "timeline"}


def page_of(tmp_path, row=None, busy=False, analysed=False, path="/meetings/6") -> str:
    world = World(tmp_path, rows=[row or ROW])
    client = world.client(ADMIN)
    if analysed:
        world.service.analyze(world.operator_engine, 6)
    if busy:
        world.service._busy.add(6)                    # an analysis is running
    return client.get(path).text


def poll_of(html: str) -> int | None:
    found = re.search(r'data-live-poll="(\d+)"', html)
    return int(found.group(1)) if found else None


def state_of(html: str) -> str | None:
    found = re.search(r'data-live-state="([^"]*)"', html)
    return found.group(1) if found else None


def regions(html: str) -> set[str]:
    return set(re.findall(r'data-live-region="([\w-]+)"', html))


def test_a_live_meeting_updates_its_parts_in_place(tmp_path):
    page = page_of(tmp_path, dict(ROW, status="active", end_time=None))
    assert 'http-equiv="refresh"' not in page
    assert poll_of(page) == 10 and "/static/live.js" in page
    assert LIVE_PARTS <= regions(page)
    # the tabs, the recording and the boxes people type into are never inside a part that gets replaced
    for kept in ('class="tabs"', 'id="player"', 'name="question"', "<textarea"):
        for name in regions(page):
            part = re.search(r'data-live-region="%s"[^>]*>(.*?)<!--/live:%s-->' % (name, name), page, re.S)
            assert part is not None, name
            assert kept not in part.group(1), (name, kept)


def test_an_analysis_in_progress_keeps_checking_until_the_notes_are_in(tmp_path):
    busy = page_of(tmp_path, busy=True)
    assert 'http-equiv="refresh"' not in busy and poll_of(busy) == 10
    assert "refreshes itself" not in busy


def test_a_finished_analysed_meeting_does_not_poll(tmp_path):
    page = page_of(tmp_path, analysed=True)
    assert 'http-equiv="refresh"' not in page and poll_of(page) is None


def test_the_state_changes_when_the_page_needs_a_full_redraw(tmp_path):
    # live -> ended, and not analysed -> analysed: these change the page's layout, so the browser redraws it whole
    # (keeping the open tab); within one state only the parts are swapped
    live = state_of(page_of(tmp_path / "a", dict(ROW, status="active", end_time=None)))
    ended = state_of(page_of(tmp_path / "b"))
    analysed = state_of(page_of(tmp_path / "c", analysed=True))
    assert live and ended and analysed and len({live, ended, analysed}) == 3


def test_live_notetakers_update_in_place(tmp_path):
    page = page_of(tmp_path, path="/admin/live")
    assert 'http-equiv="refresh"' not in page
    assert poll_of(page) == 20 and "bots" in regions(page) and "/static/live.js" in page


def test_the_updater_only_reads_dialo_itself(tmp_path):
    world = World(tmp_path)
    script = world.client(ADMIN).get("/static/live.js").text
    assert 'credentials: "same-origin"' in script and "location.pathname" in script
    assert "eval(" not in script and "new Function" not in script


def test_a_meeting_that_just_ended_keeps_checking_until_its_notes_arrive(tmp_path):
    from datetime import datetime, timedelta, timezone
    ended = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    page = page_of(tmp_path / "a", dict(ROW, status="completed", end_time=ended))
    assert poll_of(page) == 20                                   # notes and recording still on their way
    long_ago = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    assert poll_of(page_of(tmp_path / "b", dict(ROW, status="completed", end_time=long_ago))) is None


def test_the_first_transcript_line_does_not_redraw_the_page(tmp_path):
    # the state names the layout ("audio" or "captions"), not whether a line exists yet
    state = state_of(page_of(tmp_path, dict(ROW, status="active", end_time=None)))
    assert state.endswith("|audio") and "none" not in state and "whisper" not in state


def test_needs_help_is_live_on_the_meeting_page(tmp_path):
    page = page_of(tmp_path, dict(ROW, status="needs_help", end_time=None))
    assert poll_of(page) == 10 and state_of(page).startswith("live|") and "Needs help" in page
