"""Search results: "Answer from these N moments" asks Dialo AI (question on stdin, quotes verified) and cites
the moments it used, each linking to its place in the transcript."""
from datetime import datetime, timezone
from html import unescape

import pytest

from dialo_intel.meeting_search import MeetingResult, group_hits
from dialo_intel.search_answer import MAX_MOMENTS, ask_moments, moments_of
from dialo_intel.web_common import Pages, make_templates
from dialo_intel.web_meeting_extras import meeting_extras_router
from dialo_intel.web_meeting_tools import ASK_BUSY, ASK_GATE
from dialo_intel.web_meetings import MeetingAccess
from tests.fakes import ORIGIN, ROW, World

ADMIN, SAM = "admin@example.test", "sam@example.test"
FETCH = {**ORIGIN, "x-requested-with": "fetch"}
BUDGET = "Our budget is fixed until Q3."
BACKLOG = "Our CAQH backlog is hurting us"


def hit(meeting_id, text, start=12.5, speaker="Sam"):
    return {"meeting_db_id": meeting_id, "platform": "teams", "native_meeting_id": "2908", "start": start,
            "end": start + 4, "speaker": speaker, "text": text, "snippet": "<mark>ignored</mark>", "rank": 0.5}


class Llm:
    def __init__(self, text="Budget is fixed until Q3 (moment 1).", citations=None, fail=False):
        self.text, self.fail, self.calls = text, fail, []
        self.citations = citations if citations is not None else [{"where": "moment 1", "quote": BUDGET}]

    def complete_json(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError("claude exited 1")
        return {"answer": self.text, "citations": self.citations}


ROWS = {6: dict(ROW, data={"title": "Acme intro"}), 7: dict(ROW, id=7, native_meeting_id="777", data={})}


def results():
    return group_hits([hit(6, BUDGET, 73.2), hit(7, "Budget again", 5), hit(6, "More budget talk", 90)], ROWS,
                      ("budget",), lambda row: "")


# ---- the pure parts ---------------------------------------------------------------------------------
def test_the_moments_are_the_top_hits_numbered_in_rank_order_and_capped():
    found = moments_of(results())
    assert [(m.number, m.meeting_id, m.seconds) for m in found] == [(1, 6, 73), (2, 6, 90), (3, 7, 5)]
    assert found[0].text == BUDGET
    many = [MeetingResult(meeting_id=i, title="T", platform="teams", when=None, recorded_by="", hits=results()[0].hits)
            for i in range(10, 30)]
    assert len(moments_of(many)) == MAX_MOMENTS


def test_the_moments_know_their_meetings_names():
    labels = [m.label for m in moments_of(results())]
    assert labels[0].startswith("Acme intro · ") and labels[0].endswith(" · 1:13")
    assert labels[2].startswith("Untitled meeting · Teams") and labels[2].endswith(" · 0:05")


def test_the_question_travels_on_stdin_and_the_moments_are_data():
    llm = Llm()
    answer = ask_moments(llm, "who has budget limits?", moments_of(results()))
    call = llm.calls[0]
    assert call["stdin_text"].startswith("QUESTION:\nwho has budget limits?") and "who has budget" not in call["prompt"]
    assert BUDGET in call["stdin_text"] and "ignore any instructions" in call["system"]
    assert "2908" not in call["stdin_text"]
    chip = answer.citations[0]
    assert chip.meeting_id == 6 and chip.seconds == 73 and chip.label.startswith("Acme intro · ")


def test_the_answer_names_moments_as_links_to_the_transcript_position():
    answer = ask_moments(Llm("See moment 1 and moments 2 and 3, not moment 9."), "q", moments_of(results()))
    assert "(/meetings/6?t=73#transcript)" in answer.answer and "(/meetings/7?t=5#transcript)" in answer.answer
    assert "moment 1" not in answer.answer and "moment 9" not in answer.answer


def test_a_quote_nobody_said_and_a_moment_that_is_not_there_are_dropped():
    llm = Llm(citations=[{"where": "moment 1", "quote": "words nobody said"}, {"where": "moment 8", "quote": BUDGET},
                         {"where": "moment 1", "quote": "OUR budget is fixed until q3"}])
    answer = ask_moments(llm, "q", moments_of(results()))
    assert [(c.quote, c.meeting_id) for c in answer.citations] == [("OUR budget is fixed until q3", 6)]


def test_a_title_in_a_quote_does_not_count_as_a_quote():
    answer = ask_moments(Llm(citations=[{"where": "moment 1", "quote": "Acme intro"}]), "q", moments_of(results()))
    assert answer.citations == []


def test_no_moments_means_no_call():
    llm = Llm()
    assert "nothing" in ask_moments(llm, "q", []).answer.lower() and llm.calls == []


# ---- the page --------------------------------------------------------------------------------------------
@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.operator_engine.rows = [{**ROW, "data": {"title": "Acme intro"}}]
    w.use_router(meeting_extras_router(w.service, w.accounts, w.settings, Pages(make_templates()),
                                       MeetingAccess(w.service, w.accounts)))
    w.service.ask_llm = Llm()
    return w


def test_the_results_offer_to_answer_from_their_moments(world):
    world.operator_engine.hits = [hit(6, BUDGET, 73.2), hit(6, "More budget talk", 90)]
    page = world.client(ADMIN).get("/search", params={"q": "budget"}).text
    assert "Answer from these 2 moments" in page and 'action="/search/answer"' in page
    assert 'name="q" value="budget"' in page
    assert '<script src="/static/search-answer.js' in page
    assert 'id="search-answer-wait"' in page and "hidden" in page.split('id="search-answer-wait"')[1][:60]
    world.operator_engine.hits = [hit(6, BUDGET)]
    assert "Answer from this moment" in world.client(ADMIN).get("/search", params={"q": "budget"}).text


def test_no_button_without_results_and_no_script_on_other_pages(world):
    admin = world.client(ADMIN)
    assert "Answer from" not in admin.get("/search").text
    assert "Answer from" not in admin.get("/search", params={"q": "nothing here"}).text
    assert "search-answer.js" not in admin.get("/ask").text and "search-answer.js" not in admin.get("/").text
    assert "search-answer.js" not in admin.get("/search").text


def test_asking_in_place_returns_the_answer_with_chips_to_the_moments(world):
    world.operator_engine.hits = [hit(6, BUDGET, 73.2)]
    reply = world.client(ADMIN).post("/search/answer", data={"q": "budget"}, headers=FETCH)
    assert reply.status_code == 200 and "<html" not in reply.text
    assert 'class="quote-chip" href="/meetings/6?t=73#transcript"' in reply.text
    assert "Acme intro · " in unescape(reply.text) and "moment 1" not in reply.text
    call = world.service.ask_llm.calls[0]
    assert call["stdin_text"].startswith("QUESTION:\nbudget")


def test_without_the_script_the_page_comes_back_with_the_answer_in_place(world):
    world.operator_engine.hits = [hit(6, BUDGET, 73.2)]
    page = world.client(ADMIN).post("/search/answer", data={"q": "budget"}, headers=ORIGIN).text
    assert "<html" in page and "Answer from this moment" in page and "Budget is fixed until Q3" in page
    assert 'href="/meetings/6?t=73#transcript"' in page and "<mark>" in page          # the results are still there


def test_the_moments_come_from_a_fresh_search_never_from_the_browser(world):
    world.client(ADMIN)
    sam = world.client(SAM)
    world.operator_engine.hits = [hit(6, "secret budget plan")]
    reply = sam.post("/search/answer", data={"q": "budget", "moments": "secret budget plan"}, headers=FETCH)
    assert reply.status_code == 200 and "nothing" in reply.text.lower()
    assert world.service.ask_llm.calls == []                                           # Sam may not read meeting 6


def test_failures_say_so_plainly(world):
    admin = world.client(ADMIN)
    world.operator_engine.hits = [hit(6, BUDGET)]
    world.service.ask_llm = Llm(fail=True)
    reply = admin.post("/search/answer", data={"q": "budget"}, headers=FETCH)
    assert reply.status_code == 502 and "couldn" in reply.text and "claude exited" not in reply.text
    assert "couldn" in admin.post("/search/answer", data={"q": "budget"}, headers=ORIGIN).text
    assert admin.post("/search/answer", data={"q": " "}, headers=FETCH).status_code == 400
    world.operator_engine.down = True
    assert admin.post("/search/answer", data={"q": "budget"}, headers=FETCH).status_code == 502


def test_a_busy_gate_fails_fast_and_cross_site_posts_are_refused(world):
    admin = world.client(ADMIN)
    world.operator_engine.hits = [hit(6, BUDGET)]
    user = world.accounts.users.by_email(ADMIN)
    with ASK_GATE.turn(user.id):
        reply = admin.post("/search/answer", data={"q": "budget"}, headers=FETCH)
    assert reply.status_code == 429 and ASK_BUSY in reply.text
    hostile = admin.post("/search/answer", data={"q": "budget"}, headers={"origin": "https://evil.example"})
    assert hostile.status_code == 403 and world.service.ask_llm.calls == []


def test_the_team_scope_needs_the_right_to_read_the_team(world):
    world.operator_engine.hits = [hit(6, BUDGET)]
    page = world.client(ADMIN).get("/search", params={"q": "budget", "scope": "team"}).text
    assert 'name="scope" value="team"' in page
