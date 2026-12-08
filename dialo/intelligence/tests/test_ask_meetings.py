"""Answers name meetings by title and date, never by the prompt's own numbering ("meeting 1")."""
import re
from datetime import datetime, timezone

import pytest

from dialo_intel.ask import Answer, Citation, MeetingMap, ask_across, upgrade_stored
from dialo_intel.models import Analysis, MeetingRef, StoredAnalysis
from tests.fakes import ORIGIN, ROW, World
from tests.test_analyze import SAMPLE

ADMIN = "admin@example.test"
JUN = datetime(2026, 6, 12, 9, 0, tzinfo=timezone.utc)
DEC = datetime(2026, 12, 7, 10, 25, tzinfo=timezone.utc)
QUOTE = "Acme Health wants faster provider credentialing."


def stored(meeting_id, title, when=JUN, ai_title="", native_id="2908751753843158"):
    ref = MeetingRef(platform="teams", native_id=native_id, title=title, meeting_id=meeting_id, owner_id=1,
                     started_at=when)
    return StoredAnalysis(meeting=ref, transcript_source="whisper", analyzed_at=when, model="fake",
                          analysis=Analysis.model_validate({**SAMPLE, "ai_title": ai_title}))


class Llm:
    def __init__(self, text, citations):
        self.text, self.citations, self.calls = text, citations, []

    def complete_json(self, **kwargs):
        self.calls.append(kwargs)
        return {"answer": self.text, "citations": self.citations}


def cite(where, quote=QUOTE):
    return {"where": where, "quote": quote}


REPORTS = [stored(6, "Acme intro"), stored(9, None, ai_title="Globex pricing call", when=DEC),
           stored(12, None, native_id="777")]


# ---- the one place numbers become meetings -------------------------------------------------------
def test_a_citation_shows_the_meeting_title_and_date_and_links_to_it():
    llm = Llm("Acme wants speed.", [cite("meeting 1")])
    answer, links = ask_across(llm, "Who?", REPORTS)
    chip = answer.citations[0]
    assert chip.label == "Acme intro · 12 Jun" and chip.meeting_id == 6 and chip.seconds is None
    assert links == {"1": 6, "2": 9, "3": 12}


def test_the_model_sees_titles_not_engine_ids_and_the_question_stays_on_stdin():
    llm = Llm("x", [])
    ask_across(llm, "Who?", REPORTS)
    stdin = llm.calls[0]["stdin_text"]
    assert stdin.startswith("QUESTION:\nWho?") and "Globex pricing call" in stdin
    assert "2908751753843158" not in stdin and "Who?" not in llm.calls[0]["prompt"]


def test_an_untitled_meeting_uses_its_ai_title_or_the_untitled_label_once():
    answer, _ = ask_across(Llm("a", [cite("meeting 2"), cite("Meeting #3")]), "Who?", REPORTS)
    assert [c.label for c in answer.citations] == ["Globex pricing call · 07 Dec", "Untitled meeting · Teams · 12 Jun"]


def test_a_number_the_map_does_not_have_drops_the_chip_and_invents_nothing():
    llm = Llm("See meeting 7.", [cite("meeting 7"), cite("meeting 1"), cite("Acme intro")])
    answer, _ = ask_across(llm, "Who?", REPORTS)
    assert [c.meeting_id for c in answer.citations] == [6]
    assert "meeting 7" not in answer.answer and "a meeting" in answer.answer


def test_quotes_must_still_be_word_for_word_from_the_reports():
    llm = Llm("x", [cite("meeting 1", "words nobody said"), cite("meeting 1", "ACME health WANTS faster provider credentialing")])
    answer, _ = ask_across(llm, "Who?", REPORTS)
    assert [c.quote for c in answer.citations] == ["ACME health WANTS faster provider credentialing"]


def test_the_answer_text_links_titles_instead_of_meeting_numbers():
    llm = Llm("In **meeting 1** they asked; meetings 2 and 3 agreed. Meeting #2 again.", [])
    answer, _ = ask_across(llm, "Who?", REPORTS)
    assert answer.answer == ("In **[Acme intro · 12 Jun](/meetings/6)** they asked; "
                             "[Globex pricing call · 07 Dec](/meetings/9) and [Untitled meeting · Teams · 12 Jun](/meetings/12) agreed. "
                             "[Globex pricing call · 07 Dec](/meetings/9) again.")


def test_titles_can_not_break_out_of_the_link():
    mean = [stored(6, "Acme [x](/evil) *bold* `code`\nsecond line")]
    answer, _ = ask_across(Llm("See meeting 1.", [cite("meeting 1")]), "Who?", mean)
    assert answer.answer.count("](") == 1 and "\n" not in answer.citations[0].label
    assert "*" not in answer.citations[0].label and "[" not in answer.citations[0].label


def test_without_links_the_text_just_names_the_meeting():
    answer, _ = ask_across(Llm("In meeting 1 and meeting 2.", [cite("meeting 1")]), "Who?", REPORTS, link_text=False)
    assert answer.answer == "In Acme intro · 12 Jun and Globex pricing call · 07 Dec."


def test_a_moment_in_the_citation_is_kept_for_the_link():
    answer, _ = ask_across(Llm("x", [cite("meeting 1 [03:12]")]), "Who?", REPORTS)
    assert answer.citations[0].seconds == 192


def test_the_map_is_one_class_with_a_noun():
    found = MeetingMap.for_reports(REPORTS)
    assert found.get("1").meeting_id == 6 and found.get("5") is None and found.get("") is None
    resolved = found.resolve(Answer(answer="meeting 1", citations=[Citation(where="meeting 1", quote="q")]))
    assert resolved.citations[0].label == "Acme intro · 12 Jun"


# ---- the pages ----------------------------------------------------------------------------------------
@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.operator_engine.rows = [{**ROW, "data": {"title": "Acme intro"}}]          # a copy: ROW is shared by every test
    w.service.analyze(w.operator_engine, 6)
    return w


def test_quick_ask_shows_titles_and_dates_and_no_meeting_numbers(world):
    admin = world.client(ADMIN)
    world.service.ask_llm = Llm("Budget came up in meeting 1.", [cite("meeting #1"), cite("meeting 4")])
    page = admin.post("/ask", data={"question": "Budget?"}, headers=ORIGIN).text
    assert re.search(r'<a class="quote-chip" href="/meetings/6" title="[^"]*Acme intro · 07 Dec', page)
    assert '<a href="/meetings/6">Acme intro · 07 Dec</a>' in page
    assert not re.search(r"[Mm]eeting #?\d", page.split("<h1>Quick ask</h1>")[1])
    assert page.count('class="quote-chip"') == 1


def test_old_saved_answers_are_named_too(world):
    admin = world.client(ADMIN)
    user = world.accounts.users.by_email(ADMIN)
    world.service.store.save_question(user.id, "all", "Old?", {
        "answer": "Seen in meeting 1 and meeting 2.", "citations": [
            {"where": "meeting 1", "quote": QUOTE}, {"where": "meeting 2", "quote": "gone"}],
        "meeting_ids": [6, 999], "cites": [6]})
    page = admin.get("/ask").text
    assert 'href="/meetings/6"' in page and "Acme intro · 07 Dec" in page
    assert page.count('class="quote-chip"') == 1                       # the one we can't name is dropped
    assert "meeting 1" not in page and "meeting 2" not in page


def test_upgrading_a_stored_answer_leaves_a_new_one_alone():
    labels = {6: "Acme intro · 12 Jun"}
    new = {"answer": "x", "citations": [{"where": "meeting 1", "quote": "q", "label": "Done", "meeting_id": 6, "seconds": None}],
           "meeting_ids": [6]}
    assert upgrade_stored(new, labels) == new


# ---- the shared answer macro stays backward compatible ----------------------------------------------------------
def test_the_macro_still_takes_the_old_arguments():
    from dialo_intel.web_common import make_templates
    env = make_templates().env
    html = env.from_string('{% from "_answer.html" import answer %}'
                           '{{ answer("Hi", [{"where": "[00:04]", "quote": "q"}, {"where": "meeting 2", "quote": "r"}], [6, 9]) }}'
                           '{{ answer("One", [{"where": "[01:00]", "quote": "q"}], meeting=3) }}'
                           '{{ answer("New", [{"where": "meeting 1", "quote": "q", "label": "Acme intro · 12 Jun", "meeting_id": 6, "seconds": 192}]) }}'
                           ).render()
    assert 'href="/meetings/6?t=4"' in html and 'href="/meetings/9"' in html and "meeting 2" in html
    assert 'href="/meetings/3?t=60"' in html
    assert 'href="/meetings/6?t=192"' in html and "Acme intro · 12 Jun" in html and "meeting 1" not in html.split("New")[1].split("<ul")[0]


def test_the_macro_can_anchor_a_moment_to_the_transcript():
    from dialo_intel.web_common import make_templates
    html = make_templates().env.from_string(
        '{% from "_answer.html" import answer %}'
        '{{ answer("x", [{"where": "moment 1", "quote": "q", "label": "L", "meeting_id": 6, "seconds": 5}], anchor="#transcript") }}'
    ).render()
    assert 'href="/meetings/6?t=5#transcript"' in html
