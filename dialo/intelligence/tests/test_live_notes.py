"""Live notes: checked quotes, one pass at a time, a cap, a final pass when the meeting ends, the panel."""
from html import unescape

import pytest

from dialo_intel import live_notes as ln
from dialo_intel.live_notes import LiveNotes, LiveNotesRunner, LiveNotesStore, checked, notes_schema, write_notes
from dialo_intel.models import Line
from dialo_intel.web_common import Pages, make_templates
from dialo_intel.web_live_notes import live_notes_router
from dialo_intel.web_meetings import MeetingAccess
from tests.fakes import ORIGIN, ROW, World

ADMIN, SAM = "admin@example.test", "sam@example.test"
SAID = "Our CAQH backlog is hurting us"
RAW = {"summary": "Acme has a credentialing backlog.",
       "notes": [{"point": "Backlog hurts", "quote": SAID}, {"point": "Made up", "quote": "we love it"}],
       "people": [{"name": "Sam", "about": "speaker"}, {"name": "Zed", "about": "never said"}],
       "companies": [{"name": "CAQH", "about": "credentialing body"}],
       "action_items": [{"task": "Send pricing", "owner": "Atlas", "quote": "backlog is hurting"}],
       "open_questions": [{"question": "Budget?", "quote": "not in the transcript"}],
       "covered": [{"topic": "identify_pain", "quote": SAID}]}


class NotesLlm:
    def __init__(self, fail=False):
        self.fail, self.calls = fail, []

    def complete_json(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError("timeout")
        return RAW


def test_only_supported_notes_survive():
    kept = checked(LiveNotes.model_validate(RAW), f"[00:01] Sam: {SAID}")
    assert [n.quote for n in kept.notes] == [SAID] and [p.name for p in kept.people] == ["Sam"]
    assert [c.name for c in kept.companies] == ["CAQH"] and len(kept.action_items) == 1 and kept.open_questions == []


def test_the_transcript_goes_on_stdin_with_a_strict_schema():
    llm = NotesLlm()
    notes = write_notes(llm, [Line(speaker="Sam", text=SAID, start_ms=0)])
    assert notes.summary.startswith("Acme") and SAID in llm.calls[0]["stdin_text"]
    schema = notes_schema()
    assert schema["additionalProperties"] is False and set(schema["required"]) == set(RAW)


def test_the_store_keeps_state_per_meeting(tmp_path):
    store = LiveNotesStore(tmp_path / "l.db")
    assert store.state(6) is None
    store.turn_on(6, user_id=1, owner_id=1)
    store.save(6, LiveNotes(summary="s"), lines_seen=3)
    store.failed(6, "nope")
    state = store.state(6)
    assert (state.status, state.passes, state.lines_seen, state.notes.summary, state.error) == ("on", 2, 3, "s", "nope")
    assert store.running() == [(6, 1)]
    store.set_status(6, "off")
    assert store.running() == [] and store.state(6).notes.summary == "s"


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, rows=[{**ROW, "status": "active"}])
    w.client(ADMIN)
    w.service.ask_llm = NotesLlm()
    w.runner = LiveNotesRunner(w.service, w.accounts, LiveNotesStore(tmp_path / "l.db"), every_s=0)
    w.started = []
    w.runner.start = lambda meeting_id, owner_id: w.started.append((meeting_id, owner_id))
    w.use_router(live_notes_router(w.service, w.accounts, w.settings, Pages(make_templates()),
                                           MeetingAccess(w.service, w.accounts), w.runner))
    return w


def test_a_pass_runs_only_when_something_new_was_said(world):
    world.runner.store.turn_on(6, 1, 1)
    assert world.runner.tick(6, 1) is True
    state = world.runner.store.state(6)
    assert state.passes == 1 and state.notes.notes[0].quote == SAID
    assert world.runner.tick(6, 1) is True and len(world.service.ask_llm.calls) == 1


def test_the_meeting_ending_gives_one_final_pass(world):
    world.runner.store.turn_on(6, 1, 1)
    world.operator_engine.rows = [{**ROW, "status": "completed"}]
    assert world.runner.tick(6, 1) is False
    state = world.runner.store.state(6)
    assert state.status == "done" and state.passes == 1


def test_failures_cap_and_off_switch(world, monkeypatch):
    world.runner.store.turn_on(6, 1, 1)
    world.service.ask_llm = NotesLlm(fail=True)
    assert world.runner.tick(6, 1) is True and "couldn't update" in world.runner.store.state(6).error
    monkeypatch.setattr(ln, "MAX_PASSES", 1)
    assert world.runner.tick(6, 1) is False and world.runner.store.state(6).status == "done"
    world.runner.store.turn_on(6, 1, 1)
    world.runner.store.set_status(6, "off")
    calls = len(world.service.ask_llm.calls)
    assert world.runner.tick(6, 1) is False and len(world.service.ask_llm.calls) == calls
    world.runner.store.turn_on(6, 1, 99)                       # an owner with no Dialo account
    assert world.runner.tick(6, 99) is False and world.runner.store.state(6).status == "off"


def test_people_who_may_read_turn_them_on_while_live(world):
    browser = world.client(ADMIN)
    done = browser.post("/meetings/6/live-notes", data={"action": "on"}, headers=ORIGIN, follow_redirects=False)
    assert "#live-notes" in done.headers["location"] and world.started == [(6, 1)]
    assert world.runner.store.state(6).status == "on"
    browser.post("/meetings/6/live-notes", data={"action": "off"}, headers=ORIGIN)
    assert world.runner.store.state(6).status == "off"
    world.operator_engine.rows = [{**ROW, "status": "completed"}]
    refused = unescape(browser.post("/meetings/6/live-notes", data={"action": "on"}, headers=ORIGIN).text)
    assert "while the meeting is going on" in refused
    sam = world.client(SAM)
    assert "isn't yours" in unescape(sam.post("/meetings/6/live-notes", data={"action": "on"}, headers=ORIGIN).text)


def test_the_panel_shows_the_latest_notes(tmp_path):
    store = LiveNotesStore(tmp_path / "l.db")
    store.turn_on(6, 1, 1)
    store.save(6, checked(LiveNotes.model_validate(RAW), SAID + " Sam CAQH"), 1)
    env = make_templates().env
    env.globals["live_notes_for"] = store.state
    ref = type("Ref", (), {"meeting_id": 6})()
    html = unescape(env.get_template("_live_notes.html").render(ref=ref, live=True))
    assert "Live notes" in html and "Backlog hurts" in html and "Turn off" in html and "Made up" not in html
    store.set_status(6, "done")
    after = unescape(env.get_template("_live_notes.html").render(ref=ref, live=False))
    assert "Final notes" in after and "Turn on" not in after
    assert env.get_template("_live_notes.html").render(ref=type("R", (), {"meeting_id": 7})(), live=False).strip() == ""


def test_the_tick_after_the_end_never_caches_an_unfinished_transcript(world):
    # The meeting has only just ended: the last lines are still arriving, so the transcript must not be cached as
    # final (the analysis, downloads and share pages would all miss the closing minutes)
    from datetime import datetime, timezone
    just_ended = datetime.now(timezone.utc).isoformat()
    world.operator_engine.rows = [{**ROW, "status": "completed", "end_time": just_ended}]
    world.runner.store.turn_on(6, 1, 1)
    assert world.runner.tick(6, 1) is False                       # finished: the notes are done
    assert 6 not in world.service._transcripts


def test_needs_help_is_still_live(world):
    world.operator_engine.rows = [{**ROW, "status": "needs_help", "end_time": None}]
    world.runner.store.turn_on(6, 1, 1)
    assert world.runner.tick(6, 1) is True and world.runner.store.state(6).status == "on"


def _loops(meeting_id: int) -> list:
    import threading
    return [t for t in threading.enumerate() if t.name == f"dialo-live-notes-{meeting_id}"]


def _until(check, seconds: float = 5.0) -> bool:
    import time
    deadline = time.monotonic() + seconds
    while not check():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def test_forgetting_a_meeting_stops_its_loop_and_drops_its_notes(world, tmp_path):
    store = LiveNotesStore(tmp_path / "loop.db")
    runner = LiveNotesRunner(world.service, world.accounts, store, every_s=3600)
    store.turn_on(6, 1, 1)
    before = set(_loops(6))
    runner.start(6, 1)
    assert _until(lambda: store.state(6).passes == 1)             # one pass, then it waits an hour for the next
    loops = [t for t in _loops(6) if t not in before]
    assert loops and all(t.is_alive() for t in loops)
    runner.forget(6)
    assert _until(lambda: not any(t.is_alive() for t in loops))
    assert store.state(6) is None and store.running() == []
    runner.forget(6)                                              # nothing running, nothing kept: still fine
