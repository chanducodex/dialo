"""Live notes' "Still to cover": the account's open MEDDICC topics, ticked off by the notes or by hand."""
import re
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path

import pytest

from dialo_intel import web_live_notes
from dialo_intel.account_prep import prep_brief
from dialo_intel.accounts_view import MEDDICC, MeetingFact, build_accounts
from dialo_intel.live_checklist import NO_HISTORY, build_checklist
from dialo_intel.live_notes import (Coverage, LiveNotes, LiveNotesStore, checked, notes_schema)
from dialo_intel.private_store import PrivateStore
from tests.fakes import ORIGIN, ROW, World
from tests.test_accounts_web import analysed, engine_row

ADMIN, REP = "admin@atlas.test", "rita@atlas.test"
FETCH = {**ORIGIN, "x-requested-with": "fetch"}
OWN = frozenset({"atlas.test"})
CHAMPION_QUESTION = "Who on your side wants this most and will push it internally?"
SAID = "Our champion is Priya from operations"


def live_row(*emails, **changes):
    return {**ROW, "status": "active", "end_time": None,
            "data": {"title": "Acme follow-up", "attendees": [{"email": e, "name": e.split("@")[0].title()}
                                                              for e in emails]}, **changes}


def prep_for(emails, history):
    """The prep brief for a live meeting with `emails`, from analysed earlier meetings (rows by meeting id)."""
    rows = {m: engine_row(m, *e) for m, e in history.items()}
    facts = [MeetingFact(stored=analysed(m, days_ago=3 + m), row=rows[m]) for m in history]
    return prep_brief(live_row(*emails), build_accounts(facts, OWN, {1: "Admin"}), OWN)


# ---- the pure part -------------------------------------------------------------------------------------
def test_open_topics_are_the_accounts_unanswered_meddicc_letters():
    prep = prep_for(["sam@acme-health.test"], {7: ["sam@acme-health.test"]})
    todo = build_checklist(prep, covered=frozenset(), marks={})
    assert todo.kind == "history"
    # the sample meeting answered Economic buyer and Identified pain: the other five are still to cover
    assert [t.key for t in todo.topics] == ["metrics", "decision_criteria", "decision_process", "champion", "competition"]
    assert {t.state for t in todo.topics} == {"open"}
    assert next(t for t in todo.topics if t.key == "champion").question == CHAMPION_QUESTION


def test_a_topic_the_notes_cover_ticks_itself_and_a_hand_mark_wins():
    prep = prep_for(["sam@acme-health.test"], {7: ["sam@acme-health.test"]})
    todo = build_checklist(prep, covered=frozenset({"champion", "metrics", "economic_buyer"}),
                           marks={"metrics": "hidden", "competition": "ticked"})
    states = {t.key: t.state for t in todo.topics}
    assert states == {"metrics": "hidden", "decision_criteria": "open", "decision_process": "open",
                      "champion": "auto", "competition": "ticked"}          # economic_buyer was never a gap
    assert [t.key for t in todo.shown] == ["decision_criteria", "decision_process", "champion", "competition"]
    assert [t.key for t in todo.hidden] == ["metrics"]
    assert (todo.done, todo.total) == (2, 4)


def test_no_history_is_a_calm_empty_state_with_nothing_filled_in():
    first = build_checklist(prep_for(["new@globex.test"], {7: ["sam@acme-health.test"]}), frozenset({"champion"}), {})
    assert first.kind == "none" and first.topics == () and first.message == NO_HISTORY
    assert NO_HISTORY == "No earlier meetings with this account, so nothing is pre-filled."
    internal = build_checklist(prep_for(["kim@atlas.test"], {}), frozenset(), {})
    assert internal.kind == "none" and internal.message == NO_HISTORY


def test_an_account_with_every_letter_answered_says_so():
    from dialo_intel.models import Analysis
    full = analysed(7, days_ago=3)
    answered = {**full.analysis.model_dump(), "meddicc": {key: f"known {key}" for key, *_ in MEDDICC}}
    facts = [MeetingFact(stored=full.model_copy(update={"analysis": Analysis.model_validate(answered)}),
                         row=engine_row(7, "sam@acme-health.test"))]
    prep = prep_brief(live_row("sam@acme-health.test"), build_accounts(facts, OWN, {}), OWN)
    todo = build_checklist(prep, frozenset(), {})
    assert todo.kind == "history" and todo.topics == () and "answered" in todo.message


# ---- the notes say what was covered ----------------------------------------------------------------------
def test_only_topics_with_a_real_quote_count_as_covered():
    raw = {"summary": "", "notes": [], "people": [], "companies": [], "action_items": [], "open_questions": [],
           "covered": [{"topic": "champion", "quote": SAID}, {"topic": "metrics", "quote": "we will save 40 hours"},
                       {"topic": "not_a_topic", "quote": SAID}]}
    kept = checked(LiveNotes.model_validate(raw), f"[00:05] Sam: {SAID}")
    assert [(c.topic, c.quote) for c in kept.covered] == [("champion", SAID)]


def test_the_schema_asks_for_a_topic_from_the_list_and_old_notes_still_load():
    schema = notes_schema()
    covered = schema["properties"]["covered"]["items"]
    assert "covered" in schema["required"] and covered["additionalProperties"] is False
    assert covered["properties"]["topic"]["enum"] == [key for key, *_ in MEDDICC]
    assert LiveNotes.model_validate({"summary": "old notes"}).covered == []         # stored before topics existed


def test_the_prompt_names_the_topics(tmp_path):
    from dialo_intel.live_notes import PROMPT
    assert all(label in PROMPT for _key, _letter, label, _q in MEDDICC)


# ---- what a person ticked or hid is remembered for this meeting only ----------------------------------------
def test_hand_marks_are_kept_per_meeting_and_person_and_go_with_the_meeting(tmp_path):
    store = LiveNotesStore(tmp_path / "l.db")
    store.turn_on(6, 1, 1)
    store.set_mark(6, 1, "metrics", "ticked")
    store.set_mark(6, 1, "champion", "hidden")
    store.set_mark(6, 2, "metrics", "hidden")
    assert store.marks(6, 1) == {"metrics": "ticked", "champion": "hidden"}
    assert store.marks(6, 2) == {"metrics": "hidden"} and store.marks(7, 1) == {}
    store.set_mark(6, 1, "metrics", "hidden")                       # one mark per topic: the latest
    store.set_mark(6, 1, "champion", None)                          # None clears it
    assert store.marks(6, 1) == {"metrics": "hidden"}
    store.forget(6)
    assert store.marks(6, 1) == {} and store.marks(6, 2) == {}
    with pytest.raises(ValueError):
        store.set_mark(6, 1, "metrics", "shouted")


# ---- on the meeting page --------------------------------------------------------------------------------------
@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(web_live_notes, "GAPS_TTL_S", 0)               # no waiting between two reads in a test
    rows = [live_row("sam@acme-health.test", ADMIN),
            engine_row(7, "sam@acme-health.test", ADMIN, days_ago=5)]
    w = World(tmp_path, rows=rows)
    w.client(ADMIN)
    w.service.store.remember_meetings(rows)
    w.service.store.save(analysed(7, days_ago=5, title="Acme discovery"))
    w.notes = LiveNotesStore(w.settings.data_dir / "dialo.db")          # the app's own store: one file
    return w


def cover_of(html: str) -> str:
    found = re.search(r'<div class="ln-cover"[^>]*>.*?<!--/ln-cover-->', html, re.S)
    assert found, "no Still to cover section"
    return unescape(found.group(0))


def page(world, who=ADMIN) -> str:
    return world.client(who).get("/meetings/6").text


def test_the_live_notes_card_lists_what_is_still_to_cover_inside_its_live_region(world):
    html = page(world)
    live_part = re.search(r'data-live-region="live-notes"[^>]*>(.*?)<!--/live:live-notes-->', html, re.S).group(1)
    section = cover_of(live_part)
    assert "Still to cover" in section and CHAMPION_QUESTION in section
    for label in ("Metrics", "Decision criteria", "Decision process", "Champion", "Competition"):
        assert label in section
    for known in ("Economic buyer", "Identified pain"):                 # already answered in the earlier meeting
        assert known not in section
    assert "0 of 5 covered" in section
    for forbidden in ("<textarea", 'name="question"', 'id="player"', 'class="tabs"'):
        assert forbidden not in live_part                                 # nothing a swap would wipe


def test_a_topic_ticks_itself_when_the_latest_notes_cover_it(world):
    world.notes.turn_on(6, 1, 1)
    world.notes.save(6, LiveNotes(summary="s", covered=[Coverage(topic="champion", quote=SAID)]), lines_seen=4)
    section = cover_of(page(world))
    champion = re.search(r'<li class="ln-topic auto"[^>]*data-topic="champion".*?</li>', section, re.S)
    assert champion and "disabled" in champion.group(0) and "checked" in champion.group(0)
    assert "1 of 5 covered" in section


def test_a_person_ticks_or_hides_a_topic_in_place(world):
    browser = world.client(ADMIN)
    ticked = browser.post("/meetings/6/live-notes/checklist", data={"topic": "metrics", "action": "tick"},
                          headers=FETCH)
    assert ticked.status_code == 200 and 'class="ln-cover"' in ticked.text and "<html" not in ticked.text
    assert re.search(r'ln-topic ticked"[^>]*data-topic="metrics"', ticked.text) and "1 of 5 covered" in ticked.text
    assert 'aria-checked="true"' in ticked.text
    again = cover_of(browser.get("/meetings/6").text)                      # remembered across page loads
    assert re.search(r'ln-topic ticked"[^>]*data-topic="metrics"', again)
    undone = browser.post("/meetings/6/live-notes/checklist", data={"topic": "metrics", "action": "untick"},
                          headers=FETCH)
    assert re.search(r'ln-topic open"[^>]*data-topic="metrics"', undone.text)
    hidden = browser.post("/meetings/6/live-notes/checklist", data={"topic": "champion", "action": "hide"},
                          headers=FETCH).text
    assert "Hidden (1)" in hidden and "0 of 4 covered" in hidden
    assert not re.search(r'ln-topic open"[^>]*data-topic="champion"', hidden)
    shown = browser.post("/meetings/6/live-notes/checklist", data={"topic": "champion", "action": "show"},
                         headers=FETCH).text
    assert "Hidden (" not in shown and re.search(r'ln-topic open"[^>]*data-topic="champion"', shown)


def test_without_script_a_tick_redirects_back_to_the_card(world):
    done = world.client(ADMIN).post("/meetings/6/live-notes/checklist", data={"topic": "metrics", "action": "tick"},
                                    headers=ORIGIN, follow_redirects=False)
    assert done.status_code == 303 and done.headers["location"].endswith("#live-notes")


def test_marks_belong_to_the_person_and_to_this_meeting(world):
    world.client(ADMIN).post("/meetings/6/live-notes/checklist", data={"topic": "metrics", "action": "tick"},
                             headers=FETCH)
    world.add_person(REP, "manager")
    other = cover_of(page(world, REP))
    assert not re.search(r'ln-topic ticked', other)
    assert world.notes.marks(7, 1) == {}


def test_bad_topics_and_meetings_people_cannot_read_are_refused(world):
    browser = world.client(ADMIN)
    assert browser.post("/meetings/6/live-notes/checklist", data={"topic": "budget", "action": "tick"},
                        headers=FETCH).status_code == 400
    assert browser.post("/meetings/6/live-notes/checklist", data={"topic": "metrics", "action": "explode"},
                        headers=FETCH).status_code == 400
    assert browser.post("/meetings/999/live-notes/checklist", data={"topic": "metrics", "action": "tick"},
                        headers=FETCH).status_code == 404
    world.add_person("sam@atlas.test", "member")
    sam = world.client("sam@atlas.test")
    assert sam.post("/meetings/6/live-notes/checklist", data={"topic": "metrics", "action": "tick"},
                    headers=FETCH).status_code == 404
    assert world.notes.marks(6, world.accounts.users.by_email("sam@atlas.test").id) == {}


def test_no_earlier_meetings_shows_the_calm_empty_state(tmp_path):
    rows = [live_row("new@globex.test", ADMIN)]
    w = World(tmp_path, rows=rows)
    section = cover_of(w.client(ADMIN).get("/meetings/6").text)
    assert NO_HISTORY in section and "<li" not in section and "<button" not in section


def test_another_persons_private_meeting_never_fills_a_leaders_checklist(tmp_path, monkeypatch):
    monkeypatch.setattr(web_live_notes, "GAPS_TTL_S", 0)
    rows = [live_row("sam@acme-health.test", ADMIN)]
    w = World(tmp_path, rows=rows)
    w.client(ADMIN)
    rep = w.accounts.invite(w.accounts.users.by_email(ADMIN), REP, "member")
    earlier = engine_row(30, "sam@acme-health.test", REP, owner=rep.engine_user_id, days_ago=4)
    w.service.store.remember_meetings([earlier])
    w.service.store.save(analysed(30, days_ago=4, title="Acme private talk", owner=rep.engine_user_id))
    PrivateStore(w.settings.data_dir / "dialo.db").set_private(30, private=True, owner_engine_id=rep.engine_user_id,
                                                               by_user_id=rep.id)
    section = cover_of(w.client(ADMIN).get("/meetings/6").text)
    assert NO_HISTORY in section and CHAMPION_QUESTION not in section
    # the same earlier meeting, not private, is history
    PrivateStore(w.settings.data_dir / "dialo.db").set_private(30, private=False, owner_engine_id=rep.engine_user_id,
                                                               by_user_id=rep.id)
    assert CHAMPION_QUESTION in cover_of(w.client(ADMIN).get("/meetings/6").text)


def test_the_meeting_itself_is_never_its_own_history(world):
    # a re-run meeting that already has a stored analysis must not fill its own checklist
    world.service.store.save(analysed(6, days_ago=0, title="This one"))
    world.service.store.remember_meetings([live_row("sam@acme-health.test", ADMIN)])
    section = cover_of(page(world))
    assert "Acme discovery" not in section and CHAMPION_QUESTION in section        # only meeting 7 is history


def test_the_checklist_never_caches_an_unfinished_transcript(world):
    # the meeting has only just ended: its last lines are still arriving, so the page, the checklist and a tick
    # must leave the transcript uncached (it is cached only once the meeting is settled)
    just_ended = datetime.now(timezone.utc).isoformat()
    world.operator_engine.rows = [live_row("sam@acme-health.test", ADMIN, status="completed", end_time=just_ended),
                                  world.operator_engine.rows[1]]
    browser = world.client(ADMIN)
    browser.get("/meetings/6")
    browser.post("/meetings/6/live-notes/checklist", data={"topic": "metrics", "action": "tick"}, headers=FETCH)
    assert 6 not in world.service._transcripts


def test_the_page_script_posts_ticks_in_place_without_moving_the_reader():
    script = (Path(web_live_notes.__file__).parent / "static" / "live.js").read_text(encoding="utf-8")
    assert "data-checklist" in script and "X-Requested-With" in script and "ln-cover" in script
    assert "scrollTo" not in script.split("data-checklist", 1)[1]            # the new code never scrolls
