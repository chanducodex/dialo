"""This week: what changed. A short narrative written from numbers Dialo already computes; every number in it must
come from those numbers, or Dialo shows templated sentences instead."""
import json
import re
from datetime import datetime, timedelta, timezone
from html import unescape

import pytest

from dialo_intel import week_story as ws
from dialo_intel.accounts_view import MeetingFact, action_key, build_accounts
from dialo_intel.private_store import PrivateStore
from dialo_intel.week_story_store import WeekStoryStore
from tests.fakes import ORIGIN, World
from tests.test_accounts_web import analysed, engine_row

ADMIN, REP = "admin@atlas.test", "rita@atlas.test"
OWN = frozenset({"atlas.test"})
NOW = datetime.now(timezone.utc).replace(microsecond=0)


def scenario(owner=1):
    """Acme Health moved up (50 to 80) and has an overdue item; Globex has waited 9 days; Initech is new this week."""
    rows = [engine_row(10, "sam@acme-health.test", days_ago=10, owner=owner),
            engine_row(11, "sam@acme-health.test", days_ago=2, owner=owner),
            engine_row(12, "ana@globex.test", days_ago=9, owner=owner),
            engine_row(13, "ira@initech.test", days_ago=1, owner=owner)]
    stored = [analysed(10, days_ago=10, score=50, title="Acme Health intro", owner=owner, actions=[]),
              analysed(11, days_ago=2, score=80, title="Acme Health pricing", owner=owner,
                       actions=[("Send the ROI model", "2020-01-01"), ("Book the demo", "")]),
              analysed(12, days_ago=9, score=60, title="Globex board talk", owner=owner, actions=[]),
              analysed(13, days_ago=1, score=70, title="Initech call", owner=owner, actions=[])]
    return rows, stored


def facts_of(stored, rows, done=frozenset(), audience="you"):
    by_id = {r["id"]: r for r in rows}
    accts = build_accounts([MeetingFact(stored=s, row=by_id[s.meeting.meeting_id]) for s in stored], OWN, {}, now=NOW)
    return ws.week_facts(stored, accts, done, NOW, audience)


# ---- the numbers ----------------------------------------------------------------------------------------------
def test_the_facts_are_the_weeks_numbers_against_the_week_before():
    rows, stored = scenario()
    facts = facts_of(stored, rows)
    assert (facts.meetings, facts.meetings_before) == (2, 2)
    assert (facts.score, facts.score_before) == (75, 55) and facts.score_change == 20
    assert [(m.account, m.before, m.after) for m in facts.moved_up] == [("Acme Health", 50, 80)]
    assert facts.moved_down == ()
    assert [(s.account, s.days) for s in facts.stalled] == [("Globex", 9)]
    assert facts.overdue == 1


def test_an_item_ticked_off_is_not_overdue():
    rows, stored = scenario()
    item = stored[1].analysis.action_items[0]
    done = frozenset({action_key(MeetingFact(stored=stored[1], row=rows[1]), item)})
    assert facts_of(stored, rows, done).overdue == 0


def test_a_quiet_week_is_quiet():
    assert facts_of([], []).quiet and not facts_of(*reversed(scenario())).quiet


# ---- the templated fallback ------------------------------------------------------------------------------------
def test_the_templated_sentences_tell_the_same_story():
    rows, stored = scenario()
    assert ws.fallback_sentences(facts_of(stored, rows)) == [
        "You held 2 meetings in the last 7 days (2 the week before).",
        "Average lead score rose to 75 from 55, up 20.",
        "Deals that moved: Acme Health up from 50 to 80.",
        "1 deal is waiting on a follow-up meeting: Globex (9 days).",
        "1 follow-up is overdue."]
    team = ws.fallback_sentences(facts_of(stored, rows, audience="the team"))
    assert team[0].startswith("The team held 2 meetings")


def test_the_fallback_for_a_quiet_week_still_reads_as_a_summary():
    sentences = ws.fallback_sentences(facts_of([], []))
    assert 3 <= len(sentences) <= 5 and sentences[0].startswith("You held no meetings in the last 7 days")
    assert "No follow-ups are overdue." in sentences


def test_the_fallback_always_passes_its_own_number_check():
    rows, stored = scenario()
    for facts in (facts_of(stored, rows), facts_of([], []), facts_of(stored[:1], rows[:1], audience="the team")):
        assert ws.check_sentences({"sentences": ws.fallback_sentences(facts)}, facts.as_data()) is not None


# ---- the number check ------------------------------------------------------------------------------------------
DATA = {"meetings_held": 4, "window_days": 7, "average_lead_score": 62.5, "score_change": -3,
        "deals_stalled": [{"account": "Acme 2", "days_waiting": 9}]}
GOOD = ["You held 4 meetings in the last 7 days.", "Average lead score fell 3 points to 62.5.",
        "Acme 2 has waited 9 days for a follow-up."]


def test_numbers_are_read_whatever_the_way_they_are_written():
    assert ws.numbers_in("4 meetings, 62.5 avg, 1,200 hours, 3% and 2nd") == {4.0, 62.5, 1200.0, 3.0, 2.0}
    assert ws.numbers_in("two and twenty, a dozen, twice") == {2.0, 20.0, 12.0, 2.0}
    assert ws.numbers_in("one of them, but one deal and one meeting") == {1.0}


def test_sentences_with_only_numbers_from_the_data_pass():
    assert ws.check_sentences({"sentences": GOOD}, DATA) == tuple(GOOD)
    spaced = ["  You held 4 meetings.\n", *GOOD[1:]]
    assert ws.check_sentences({"sentences": spaced}, DATA)[0] == "You held 4 meetings."


@pytest.mark.parametrize("invented", [
    "You held 5 meetings in the last 7 days.",            # a different number
    "You held five meetings this week.",                  # a number in words
    "One deal stalled this week.",                        # 'one' as a number
    "Scores are up 12% on last month.",                   # not in the data
    "Average lead score reached 62.6.",                   # close is not the same
])
def test_a_number_that_is_not_in_the_data_rejects_the_whole_text(invented):
    assert ws.check_sentences({"sentences": [GOOD[0], GOOD[1], invented]}, DATA) is None


@pytest.mark.parametrize("bad", [
    {"sentences": GOOD[:2]},                              # too few
    {"sentences": GOOD + GOOD[:3]},                       # too many
    {"sentences": [*GOOD[:2], ""]},                       # an empty sentence
    {"sentences": [*GOOD[:2], "- a bullet"]},             # markdown
    {"sentences": [*GOOD[:2], "x" * 400]},                # not a sentence
    {"sentences": "You held 4 meetings."},                # not a list
    {"text": "You held 4 meetings."},                     # not the schema
])
def test_text_that_is_not_three_to_five_plain_sentences_is_rejected(bad):
    assert ws.check_sentences(bad, DATA) is None


# ---- asking Claude ---------------------------------------------------------------------------------------------
class StoryLlm:
    def __init__(self, sentences=None, fail=False):
        self.sentences, self.fail, self.calls = sentences, fail, []

    def complete_json(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError("timeout")
        return {"sentences": self.sentences}


def test_the_numbers_go_on_stdin_with_the_question_and_a_strict_schema():
    rows, stored = scenario()
    facts = facts_of(stored, rows)
    llm = StoryLlm(ws.fallback_sentences(facts))
    story = ws.write_story(llm, facts)
    call = llm.calls[0]
    assert story.source == "ai" and list(story.sentences) == ws.fallback_sentences(facts)
    assert call["stdin_text"].startswith("QUESTION:\nWhat changed this week?")
    assert json.loads(call["stdin_text"].split("DATA:\n", 1)[1])["meetings_held"] == 2
    assert "Acme Health" in call["stdin_text"] and "Acme Health" not in call["prompt"]
    schema = call["schema"]
    assert schema["additionalProperties"] is False and schema["required"] == ["sentences"]
    assert schema["properties"]["sentences"]["minItems"] == 3 and schema["properties"]["sentences"]["maxItems"] == 5


def test_text_with_an_invented_number_falls_back_to_the_templated_sentences():
    rows, stored = scenario()
    facts = facts_of(stored, rows)
    made_up = ["You held 11 meetings in the last 7 days.", "Scores rose.", "Deals moved."]
    story = ws.write_story(StoryLlm(made_up), facts)
    assert story.source == "template" and list(story.sentences) == ws.fallback_sentences(facts)


def test_a_failing_model_falls_back_too():
    rows, stored = scenario()
    facts = facts_of(stored, rows)
    assert ws.write_story(StoryLlm(fail=True), facts).source == "template"


def test_a_quiet_week_does_not_ask_the_model():
    llm = StoryLlm(["x"] * 3)
    story = ws.write_story(llm, facts_of([], []))
    assert llm.calls == [] and story.source == "template"


# ---- kept per person and week ----------------------------------------------------------------------------------
def test_a_story_is_made_once_per_person_and_week_and_again_only_when_the_numbers_change(tmp_path):
    store, rows_stored = WeekStoryStore(tmp_path / "w.db"), scenario()
    rows, stored = rows_stored
    facts = facts_of(stored, rows)
    llm = StoryLlm(ws.fallback_sentences(facts))
    first = ws.story_for(store, llm, facts, 1, "mine", NOW)
    again = ws.story_for(store, llm, facts, 1, "mine", NOW + timedelta(hours=3))
    assert len(llm.calls) == 1 and again.sentences == first.sentences
    ws.story_for(store, llm, facts, 2, "mine", NOW)                       # someone else: their own
    ws.story_for(store, llm, facts, 1, "team", NOW)                       # another scope: its own
    assert len(llm.calls) == 3
    newer = facts_of(stored[:3], rows[:3])
    llm.sentences = ws.fallback_sentences(newer)
    ws.story_for(store, llm, newer, 1, "mine", NOW)                       # a meeting fewer: new numbers
    assert len(llm.calls) == 4
    next_week = ws.story_for(store, llm, newer, 1, "mine", NOW + timedelta(days=7))
    assert len(llm.calls) == 5 and next_week.source == "ai"


def test_templated_sentences_are_tried_again_after_a_while_not_on_every_view(tmp_path):
    store = WeekStoryStore(tmp_path / "w.db")
    rows, stored = scenario()
    facts = facts_of(stored, rows)
    llm = StoryLlm(fail=True)
    ws.story_for(store, llm, facts, 1, "mine", NOW)
    ws.story_for(store, llm, facts, 1, "mine", NOW + timedelta(minutes=5))
    assert len(llm.calls) == 1                                            # a failing model isn't hammered
    llm.fail, llm.sentences = False, ws.fallback_sentences(facts)
    later = ws.story_for(store, llm, facts, 1, "mine", NOW + ws.RETRY_AFTER + timedelta(minutes=1))
    assert len(llm.calls) == 2 and later.source == "ai"


def test_looking_without_asking_returns_only_what_is_kept(tmp_path):
    store = WeekStoryStore(tmp_path / "w.db")
    rows, stored = scenario()
    facts = facts_of(stored, rows)
    assert ws.cached_story(store, facts, 1, "mine", NOW) is None
    ws.story_for(store, StoryLlm(ws.fallback_sentences(facts)), facts, 1, "mine", NOW)
    assert ws.cached_story(store, facts, 1, "mine", NOW).source == "ai"
    assert ws.cached_story(store, facts_of(stored[:2], rows[:2]), 1, "mine", NOW) is None     # numbers changed


# ---- on the pages -----------------------------------------------------------------------------------------------
CARD = "This week: what changed"


@pytest.fixture
def world(tmp_path):
    rows, stored = scenario()
    w = World(tmp_path, rows=rows)
    w.client(ADMIN)
    w.service.store.remember_meetings(rows)
    for s in stored:
        w.service.store.save(s)
    w.rows, w.stored = rows, stored
    w.llm = StoryLlm(["You held 2 meetings in the last 7 days (2 the week before).",
                      "The team's average lead score rose to 75 from 55.",
                      "Acme Health moved up from 50 to 80, and Globex has waited 9 days.",
                      "1 follow-up is overdue."])
    w.service.ask_llm = w.llm
    return w


def card_of(html: str) -> str:
    found = re.search(r'<section class="card week-story"[^>]*>.*?</section>', html, re.S)
    assert found, "no week story card"
    return unescape(found.group(0))


def test_the_digest_opens_with_the_card_at_once_and_never_waits_for_the_model(world):
    html = world.client(ADMIN).get("/digest?scope=team").text
    card = card_of(html)
    assert CARD in card and "The team held 2 meetings in the last 7 days" in card and "data-pending" in card
    assert 'data-src="/week-story?scope=team"' in card and "Dialo is writing a fuller summary" in card
    assert html.index(CARD) < html.index("Hottest deals")               # at the very top
    assert world.llm.calls == []


def test_the_story_is_written_on_request_and_then_kept(world):
    browser = world.client(ADMIN)
    fragment = browser.get("/week-story?scope=team", headers={"x-requested-with": "fetch"})
    assert fragment.status_code == 200 and "<html" not in fragment.text
    card = card_of(fragment.text)
    assert "The team's average lead score rose to 75 from 55." in card and "data-pending" not in card
    assert len(world.llm.calls) == 1
    browser.get("/week-story?scope=team")
    assert len(world.llm.calls) == 1                                    # kept for the week
    page = card_of(browser.get("/digest?scope=team").text)
    assert "The team's average lead score rose" in page and "data-pending" not in page
    assert len(world.llm.calls) == 1


def test_an_invented_number_never_reaches_the_page(world):
    world.llm.sentences = ["You held 11 meetings.", "Scores rose by 31 points.", "Three deals moved."]
    card = card_of(world.client(ADMIN).get("/week-story?scope=team").text)
    assert "11 meetings" not in card and "31" not in card and "The team held 2 meetings" in card


def test_everyone_gets_their_own_story_and_a_member_never_gets_the_teams(world):
    world.add_person(REP, "member")
    rep = world.client(REP)
    card = card_of(rep.get("/week-story?scope=team").text)             # asking for the team's isn't allowed to members
    assert 'scope=mine' in card or 'data-src="/week-story?scope=mine"' in card or "You held no meetings" in card
    assert "Acme Health" not in card and "Globex" not in card           # none of those are the member's meetings
    stdin = world.llm.calls[-1]["stdin_text"] if world.llm.calls else ""
    assert "Acme Health" not in stdin and "Globex" not in stdin


def test_a_private_meeting_is_never_in_the_teams_story_even_for_a_leader_in_it(world):
    admin = world.accounts.users.by_email(ADMIN)
    PrivateStore(world.settings.data_dir / "dialo.db").set_private(
        12, private=True, owner_engine_id=admin.engine_user_id, by_user_id=admin.id)
    world.client(ADMIN).get("/week-story?scope=team")
    sent = world.llm.calls[0]["stdin_text"]
    assert "Globex" not in sent and "Globex" not in card_of(world.client(ADMIN).get("/digest?scope=team").text)
    assert json.loads(sent.split("DATA:\n", 1)[1])["deals_stalled_count"] == 0


def test_the_dashboard_has_the_short_version_with_a_link_to_the_digest(world):
    html = world.client(ADMIN).get("/analytics").text
    card = card_of(html)
    assert CARD in card and 'href="/digest?scope=team"' in card
    assert card.count("week-story-sentence") == 2                        # a short version: two sentences
    assert html.index(CARD) < html.index("Call quality") and "week-story.js" in html


def test_the_full_card_has_all_the_sentences(world):
    browser = world.client(ADMIN)
    browser.get("/week-story?scope=team")
    assert card_of(browser.get("/digest?scope=team").text).count("week-story-sentence") == 4
    assert card_of(browser.get("/week-story?scope=team&short=1").text).count("week-story-sentence") == 2


def test_a_busy_model_shows_the_templated_sentences_and_keeps_nothing(world):
    from dialo_intel.web_meeting_tools import ASK_GATE
    admin = world.accounts.users.by_email(ADMIN)
    with ASK_GATE.turn(admin.id):
        card = card_of(world.client(ADMIN).get("/week-story?scope=team").text)
    assert "The team held 2 meetings" in card and world.llm.calls == []
    assert "The team's average lead score" in card_of(world.client(ADMIN).get("/week-story?scope=team").text)


def test_the_digest_groups_action_items_by_owner(world):
    html = unescape(world.client(ADMIN).get("/digest?scope=team").text)
    assert 'class="owner-group' in html and "Atlas" in html
    assert html.index("Open action items") < html.index('class="owner-group')
    assert "overdue" in html.lower() and "meeting(s)" not in html


def test_a_ticked_item_leaves_the_digest(world):
    item = world.stored[1].analysis.action_items[1]
    key = action_key(MeetingFact(stored=world.stored[1], row=world.rows[1]), item)
    before = unescape(world.client(ADMIN).get("/digest?scope=team").text)
    assert "Book the demo" in before
    from dialo_intel.followup_store import FollowUpStore
    FollowUpStore(world.settings.data_dir / "dialo.db").set_done(key, 1, True)
    assert "Book the demo" not in unescape(world.client(ADMIN).get("/digest?scope=team").text)


def test_the_page_script_swaps_the_card_in_place_and_without_inline_script(world):
    from pathlib import Path

    import dialo_intel
    js = (Path(dialo_intel.__file__).parent / "static" / "week-story.js").read_text(encoding="utf-8")
    assert "data-week-story" in js and "X-Requested-With" in js and "scrollTo" not in js
    html = world.client(ADMIN).get("/digest?scope=team").text
    assert "<script>" not in card_of(html) and "onclick" not in card_of(html)
