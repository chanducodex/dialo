"""Live notes that run light: each pass sends only what was said since the last one plus the notes so far, within a
budget; settled topics never untick; agenda items tick from the notes; a loop stops when the meeting is gone."""
import json

import pytest

from dialo_intel import live_notes as ln
from dialo_intel.agenda import agenda_key
from dialo_intel.engine_client import EngineError
from dialo_intel.live_notes import (AgendaHit, Coverage, LiveNotes, LiveNotesRunner, LiveNotesStore, notes_schema,
                                    write_notes)
from dialo_intel.live_pass import MAX_PASS_CHARS
from dialo_intel.models import Line
from tests.fakes import ROW, World

EARLY = "We spend four hours a day on credentialing"
LATE = "Priya from operations will champion this internally"
AGENDA = ("Introductions", "Pilot results", "Pricing and next steps")


class ScriptedLlm:
    """Answers each pass with the next scripted notes, and keeps what it was sent."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def complete_json(self, **kwargs):
        self.calls.append(kwargs)
        return self.answers.pop(0) if self.answers else {"summary": "", "notes": [], "people": [], "companies": [],
                                                        "action_items": [], "open_questions": [], "covered": []}


def notes(summary="", points=(), covered=(), agenda=None):
    raw = {"summary": summary, "notes": [{"point": p, "quote": q} for p, q in points], "people": [], "companies": [],
           "action_items": [], "open_questions": [], "covered": [{"topic": t, "quote": q} for t, q in covered]}
    if agenda is not None:
        raw["agenda_covered"] = [{"item": n, "quote": q} for n, q in agenda]
    return raw


def hour_of_talk() -> list[Line]:
    """Sixty minutes, a line every five seconds, the first one saying EARLY and the last LATE."""
    lines = [Line(speaker="Sam" if n % 2 else "Asha", start_ms=n * 5000,
                  text=f"Line {n}: we went over the rollout plan, the timeline and who signs off on it")
             for n in range(720)]
    return [Line(speaker="Sam", text=EARLY, start_ms=0), *lines[1:-1], Line(speaker="Asha", text=LATE,
                                                                             start_ms=719 * 5000)]


def test_a_pass_over_an_hour_long_call_stays_inside_the_budget():
    lines = hour_of_talk()
    first = ScriptedLlm(notes("Credentialing pain", [("Hours lost", EARLY)], [("identify_pain", EARLY)]))
    done = write_notes(first, lines[:600])
    assert len(first.calls[0]["stdin_text"]) <= MAX_PASS_CHARS
    later = ScriptedLlm(notes("Champion found", [("Hours lost", EARLY), ("Champion", LATE)], [("champion", LATE)]))
    update = write_notes(later, lines, previous=done, seen=600)
    sent = later.calls[0]["stdin_text"]
    assert len(sent) <= MAX_PASS_CHARS and "Line 650" in sent and "Line 500:" not in sent      # only the new lines
    assert "Credentialing pain" in sent and "PREVIOUS NOTES" in sent
    # quotes are still checked against the whole call: the early quote survives, though it wasn't sent this time
    assert [n.quote for n in update.notes] == [EARLY, LATE]


def test_new_lines_keep_the_calls_own_clock():
    lines = [Line(speaker="Sam", text="hello", start_ms=10_000), Line(speaker="Asha", text=LATE, start_ms=130_000)]
    llm = ScriptedLlm(notes())
    write_notes(llm, lines, previous=LiveNotes(summary="s"), seen=1)
    assert "[02:00] Asha: " + LATE in llm.calls[0]["stdin_text"]


def test_settled_topics_stay_ticked_when_a_later_pass_drops_them():
    lines = [Line(speaker="Sam", text=EARLY, start_ms=0), Line(speaker="Asha", text=LATE, start_ms=60_000)]
    before = LiveNotes(summary="s", covered=[Coverage(topic="identify_pain", quote=EARLY)])
    after = write_notes(ScriptedLlm(notes("t", covered=[("champion", LATE), ("identify_pain", "made up")])), lines,
                        previous=before, seen=1)
    assert [(c.topic, c.quote) for c in after.covered] == [("identify_pain", EARLY), ("champion", LATE)]


def test_agenda_items_tick_by_key_from_a_real_quote_and_the_agenda_is_sent_as_data():
    lines = [Line(speaker="Sam", text=EARLY, start_ms=0), Line(speaker="Asha", text=LATE, start_ms=60_000)]
    llm = ScriptedLlm(notes("s", agenda=[(2, LATE), (3, "nobody said this"), (9, LATE)]))
    done = write_notes(llm, lines, agenda=AGENDA)
    assert [h.key for h in done.agenda_covered] == [agenda_key("Pilot results")]
    call = llm.calls[0]
    assert "2. Pilot results" in call["stdin_text"] and "Pilot results" not in call["prompt"]
    schema = call["schema"]
    assert "agenda_covered" in schema["required"]
    assert schema["properties"]["agenda_covered"]["items"]["properties"]["item"]["enum"] == [1, 2, 3]
    assert "agenda_covered" not in notes_schema()["required"]               # no agenda: the schema is unchanged
    again = write_notes(ScriptedLlm(notes("s", agenda=[])), lines, previous=done, seen=2, agenda=AGENDA)
    assert [h.key for h in again.agenda_covered] == [agenda_key("Pilot results")]          # forward only


def test_old_stored_notes_without_agenda_still_load():
    assert LiveNotes.model_validate({"summary": "old"}).agenda_covered == []
    kept = LiveNotes(summary="s", agenda_covered=[AgendaHit(key="abc", quote="q")])
    assert LiveNotes.model_validate(json.loads(kept.model_dump_json())).agenda_covered[0].key == "abc"


# ---- the loop ----------------------------------------------------------------------------------------------
@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, rows=[{**ROW, "status": "active", "end_time": None}])
    w.client("admin@example.test")
    w.service.ask_llm = ScriptedLlm()
    w.store = LiveNotesStore(tmp_path / "l.db")
    w.runner = LiveNotesRunner(w.service, w.accounts, w.store, every_s=0)
    return w


def said(count: int, late: tuple = ()) -> list[dict]:
    """`count` confirmed segments ten seconds apart ("Point 0", "Point 1", ...), plus any `late` (start, text)."""
    found = [{"speaker": "Sam", "text": f"Point {n} about the CAQH backlog", "start": n * 10, "completed": True}
             for n in range(count)]
    return sorted([*found, *({"speaker": "Asha", "text": t, "start": s, "completed": True} for s, t in late)],
                  key=lambda s: s["start"])


def test_each_pass_sends_only_the_lines_since_the_last_one(world):
    world.store.turn_on(6, 1, 1)
    calls = world.service.ask_llm.calls
    world.operator_engine.segments = lambda meeting_id: said(10)
    assert world.runner.tick(6, 1) is True and world.store.state(6).lines_seen == 10
    world.operator_engine.segments = lambda meeting_id: said(20)
    world.service._transcripts.clear()
    assert world.runner.tick(6, 1) is True and len(calls) == 2
    new = calls[1]["stdin_text"].split("NEW TRANSCRIPT")[1]
    assert "Point 19 " in new and "Point 10 " in new
    # the last few lines of the previous update go again, nothing older
    assert "Point 5 " not in new and len(calls[1]["stdin_text"]) < len(calls[0]["stdin_text"]) * 2


def test_a_line_confirmed_late_that_sorts_before_lines_already_sent_is_still_sent(world):
    world.store.turn_on(6, 1, 1)
    calls = world.service.ask_llm.calls
    world.operator_engine.segments = lambda meeting_id: said(10)
    world.runner.tick(6, 1)
    # Asha's line started at 85 s but was confirmed after Sam's line at 90 s had already gone to Claude
    world.operator_engine.segments = lambda meeting_id: said(12, late=[(85, LATE)])
    world.service._transcripts.clear()
    world.runner.tick(6, 1)
    assert LATE in calls[1]["stdin_text"].split("NEW TRANSCRIPT")[1]


def test_long_notes_so_far_keep_every_item_with_shorter_quotes():
    from dialo_intel.live_pass import MAX_PREVIOUS_CHARS, previous_json
    long_quote = " ".join(f"word{n}" for n in range(200))
    big = LiveNotes.model_validate(notes("The summary", [(f"Point {n}", long_quote) for n in range(12)]))
    sent = previous_json(big)
    kept = json.loads(sent)
    assert len(sent) <= MAX_PREVIOUS_CHARS and kept["summary"] == "The summary"
    assert [p["point"] for p in kept["notes"]] == [f"Point {n}" for n in range(12)]
    # each shortened quote is still words copied from the transcript, so the next pass's check keeps it
    assert all(long_quote.startswith(p["quote"]) and p["quote"] for p in kept["notes"])


def test_a_refused_meeting_stops_the_loop(world):
    world.store.turn_on(6, 1, 1)
    world.operator_engine.rows = []                                  # deleted, or no longer this key's to read
    assert world.runner.tick(6, 1) is False
    assert world.store.state(6).status == "done" and world.service.ask_llm.calls == []


def test_the_loop_gives_up_after_several_engine_errors_in_a_row(world, monkeypatch):
    monkeypatch.setattr(ln, "MAX_ENGINE_ERRORS", 3)
    world.store.turn_on(6, 1, 1)
    world.operator_engine.down = True
    assert world.runner.tick(6, 1) is True and world.runner.tick(6, 1) is True
    world.operator_engine.down = False
    assert world.runner.tick(6, 1) is True                          # a good read resets the count
    world.operator_engine.down = True
    assert [world.runner.tick(6, 1) for _ in range(3)] == [True, True, False]
    state = world.store.state(6)
    assert state.status == "off" and "couldn't reach" in state.error


def test_notes_that_gave_up_say_so_without_promising_a_retry(world):
    app_store = LiveNotesStore(world.settings.data_dir / "dialo.db")       # the one the meeting page reads
    app_store.turn_on(6, 1, 1)
    app_store.give_up(6, ln.GAVE_UP)
    browser = world.client("admin@example.test")
    page = browser.get("/meetings/6").text
    assert "reach the meeting for a while" in page and "Trying again at the next update" not in page
    app_store.turn_on(6, 1, 1)
    app_store.failed(6, "Claude couldn't update the notes this time.")
    assert "Trying again at the next update" in browser.get("/meetings/6").text


def test_the_runner_asks_for_the_meetings_agenda_once(world):
    asked = []

    def agenda_for(owner_id, row):
        asked.append((owner_id, row["id"]))
        return AGENDA

    world.runner.agenda_for = agenda_for
    world.service.ask_llm = ScriptedLlm(notes("s", agenda=[(1, "Our CAQH backlog is hurting us")]))
    world.store.turn_on(6, 1, 1)
    world.runner.tick(6, 1)
    world.service._transcripts.clear()
    world.operator_engine.segments = lambda meeting_id: [
        {"speaker": "Sam", "text": "Our CAQH backlog is hurting us", "start": 1, "completed": True},
        {"speaker": "Asha", "text": LATE, "start": 70, "completed": True}]
    world.runner.tick(6, 1)
    assert asked == [(1, 6)]
    assert [h.key for h in world.store.state(6).notes.agenda_covered] == [agenda_key("Introductions")]


def test_engine_error_type_is_what_the_loop_sees(world):
    assert EngineError("x", 404).refused and not EngineError("down").refused
