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


# ---- a live call reads without hunting: the header, the live bar and the tabs stay in view; the transcript follows ----
LIVE = dict(ROW, status="active", end_time=None)


def test_a_live_call_keeps_its_controls_in_view_and_its_transcript_in_a_following_box(tmp_path):
    page = page_of(tmp_path, LIVE)                                          # the fake has a recording for meeting 6
    assert "data-meeting-head" in page and "data-head-sentinel" in page
    assert re.search(r'class="live-bar-slot" data-live-region="live-banner"', page)
    assert re.search(r'class="split is-live"', page)
    assert re.search(r'class="seg-list follow-box" tabindex="0" aria-label="Transcript" data-live-region="segments"', page)
    assert 'id="transcript-follow"' not in page                           # the box follows the call, not the recording


def test_a_live_call_with_no_recording_yet_still_follows_in_a_box(tmp_path):
    world = World(tmp_path, rows=[LIVE])
    world.operator_engine.recording_for = lambda meeting_id: None
    page = world.client(ADMIN).get("/meetings/6").text
    assert re.search(r'class="seg-list follow-box"', page) and "is-live" in page


def test_a_live_call_read_from_teams_captions_follows_by_the_regular_updates(tmp_path):
    from dialo_intel.models import Line
    world = World(tmp_path, rows=[LIVE])
    world.captions.lines = lambda meeting_id: [Line(speaker="Sam", text="hi there, thanks for joining the call", start_ms=0)]
    page = world.client(ADMIN).get("/meetings/6").text
    assert "data-live-stream=" not in page and poll_of(page) == 10          # no stream: the 10 s updates carry it
    assert re.search(r'class="seg-list follow-box"', page) and "is-live" in page


def test_a_finished_meeting_with_a_recording_still_follows_the_recording(tmp_path):
    page = page_of(tmp_path)
    assert 'id="transcript-follow"' in page and "follow-box" in page and "is-live" not in page
    assert "live-bar-slot" in page and "data-meeting-head" in page


def test_the_sticky_bars_keep_their_room_and_never_widen_the_page():
    from dialo_intel.web_common import HERE
    css = (HERE / "static" / "meeting-page.css").read_text(encoding="utf-8")
    assert re.search(r"\.split \.tabs \{ position:sticky;", css)
    assert re.search(r"\.meeting-head \{ position:sticky;", css) and re.search(r"\.live-bar-slot \{ position:sticky;", css)
    assert "margin-bottom:calc(8px + var(--head-lost, 0px))" in css           # the shrunk header keeps its room
    assert "inset:0 calc(0px - var(--gutter))" in css and "-32px" not in css  # painted over the page's own gutter
    for width, gutter in (("1280px", "24px"), ("860px", "16px")):
        assert re.search(r"@media \(max-width:%s\) \{ :root \{ --gutter:%s; \} \}" % (width, gutter), css)
    assert "html { scroll-padding-top:" in css                              # focus and #links land below the bars
    assert re.search(r"\.split\.is-live \.seg-list\.follow-box \{ overscroll-behavior-y:auto; \}", css)
    responsive = (HERE / "static" / "responsive.css").read_text(encoding="utf-8")
    assert "@media (max-width: 1280px) {\n  .content { padding:0 24px; }" in responsive    # the gutters this mirrors
    assert ".content { padding:0 16px;" in responsive
    script = (HERE / "static" / "meeting-page.js").read_text(encoding="utf-8")
    assert "--head-lost" in script and 'overflowAnchor = "none"' in script
    live = (HERE / "static" / "live-transcript.js").read_text(encoding="utf-8")
    assert "new-lines" in live and "jump-latest" not in live                # not the chat page's button
    assert "active !== old" in (HERE / "static" / "live.js").read_text(encoding="utf-8")
