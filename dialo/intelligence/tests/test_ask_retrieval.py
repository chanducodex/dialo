"""Dialo AI answers from the meetings that match the question, across every meeting the person may see, and says how
many it read: the best matching reports (search index), the newest ones to fill the room left, and the transcript
moments the engine's search finds."""
import json
from datetime import datetime, timedelta, timezone
from html import unescape

import pytest

from dialo_intel.ask_retrieval import pick_reports
from dialo_intel.models import Analysis, MeetingRef, StoredAnalysis
from tests.collab_world import BEN, MANAGER, MEETING, SAM, browser, make_private, make_world
from tests.fakes import ORIGIN, ROW, World
from tests.test_analyze import SAMPLE

ADMIN = "admin@example.test"
FACT = "Initech asked for SOC 2 Type II evidence before signing."
NOW = datetime.now(timezone.utc)
FIRST_ID = 1000


def stored(meeting_id, summary, when, owner=1, title=None):
    analysis = Analysis.model_validate({**SAMPLE, "summary": summary, "key_points": [], "decisions": [],
                                        "risk_flags": [], "buying_signals": [], "action_items": [], "next_steps": []})
    ref = MeetingRef(platform="teams", native_id=str(meeting_id), meeting_id=meeting_id, owner_id=owner,
                     title=title or f"Call {meeting_id}", started_at=when)
    return StoredAnalysis(meeting=ref, transcript_source="whisper", analysis=analysis, analyzed_at=when)


class Reader:
    """Claude, as far as these tests need: it cites the report (or moment) that holds the words it looks for."""

    def __init__(self, needle, moment=False):
        self.needle, self.moment, self.calls = needle, moment, []

    def complete_json(self, **kwargs):
        self.calls.append(kwargs)
        stdin = kwargs["stdin_text"]
        if self.moment:
            moments = json.loads(stdin.split("TRANSCRIPT MOMENTS", 1)[1].split("\n", 2)[1])
            found = [m for m in moments if self.needle in m["said"]]
            return {"answer": "From the call.", "citations": [{"where": f"moment {m['moment']}", "quote": self.needle}
                                                             for m in found]}
        reports = json.loads(stdin.split("MEETING REPORTS", 1)[1].split("\n", 2)[1])
        found = [r for r in reports if self.needle in r["summary"]]
        return {"answer": f"See meeting {found[0]['meeting']}." if found else "Not in these reports.",
                "citations": [{"where": f"meeting {r['meeting']}", "quote": self.needle} for r in found]}

    @property
    def stdin(self):
        return self.calls[-1]["stdin_text"]

    def reports(self):
        return json.loads(self.stdin.split("MEETING REPORTS", 1)[1].split("\n", 2)[1])


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.operator_engine.rows = [{**ROW, "data": {"title": "Acme intro"}}]
    for i in range(120):                                   # FIRST_ID is the newest; FIRST_ID + 99 the 100th newest
        summary = FACT if i == 99 else f"Routine status update number {i}."
        w.service.store.save(stored(FIRST_ID + i, summary, NOW - timedelta(days=i)))
    return w


def ask(world, question, llm):
    world.service.ask_llm = llm
    return unescape(world.client(ADMIN).post("/ask", data={"question": question}, headers=ORIGIN).text)


def test_a_fact_only_in_the_hundredth_newest_report_is_found_and_cited(world):
    reader = Reader("SOC 2 Type II evidence")
    page = ask(world, "Who asked for SOC 2 evidence?", reader)
    assert f'class="quote-chip" href="/meetings/{FIRST_ID + 99}"' in page
    assert "Answered from 40 of 120 meetings" in page
    reports = reader.reports()
    assert len(reports) == 40 and reports[0]["summary"] == FACT                # the best match comes first
    assert [r["title"] for r in reports[1:4]] == [f"Call {FIRST_ID}", f"Call {FIRST_ID + 1}", f"Call {FIRST_ID + 2}"]


def test_without_the_search_index_the_newest_reports_are_used(world, monkeypatch):
    monkeypatch.setattr(world.service.store.search, "available", False)
    reader = Reader("SOC 2 Type II evidence")
    page = ask(world, "Who asked for SOC 2 evidence?", reader)
    assert FACT not in reader.stdin and len(reader.reports()) == 40 and "Answered from 40 of 120 meetings" in page


def test_a_period_in_the_question_narrows_the_meetings(world):
    reader = Reader("nothing")
    page = ask(world, "What happened in the last 7 days?", reader)
    assert [r["title"] for r in reader.reports()] == [f"Call {FIRST_ID + i}" for i in range(7)]
    assert "Answered from 7 of 120 meetings (last 7 days)." in page                # the narrowing is shown


def test_an_account_named_in_the_question_narrows_the_meetings(world):
    rows = [{"id": FIRST_ID + i, "user_id": 1, "platform": "teams", "native_meeting_id": str(FIRST_ID + i),
             "data": {"attendees": [{"email": "dana@globex.test"}]}} for i in (5, 50, 110)]
    world.service.store.remember_meetings(rows)
    reader = Reader("nothing")
    page = ask(world, "What did Globex push back on?", reader)
    assert sorted(r["title"] for r in reader.reports()) == sorted(f"Call {FIRST_ID + i}" for i in (5, 50, 110))
    assert "Answered from 3 of 120 meetings (globex.test)." in page


def test_a_skill_finds_meetings_by_the_persons_own_words_first(world):
    long_prompt = ("Answer plainly with numbered points, direct quotes, owners, dates, amounts, blockers, decisions, "
                   "promises, concerns and every next step.")
    admin = world.client(ADMIN)
    admin.post("/skills", data={"name": "Brief", "command": "brief", "body": long_prompt}, headers=ORIGIN)
    reader = Reader("SOC 2 Type II evidence")
    ask(world, "/brief SOC 2 Type II evidence", reader)
    assert long_prompt in reader.stdin and FACT in reader.stdin and reader.reports()[0]["summary"] == FACT


def test_the_question_names_the_period_before_any_earlier_words_do():
    seen = [stored(FIRST_ID + i, "Update.", NOW - timedelta(days=i)) for i in range(3)]
    _reports, period, _ = pick_reports(None, seen, "And this year?", NOW, context="What happened yesterday?")
    assert period.label == "this year"
    _reports, period, _ = pick_reports(None, seen, "And their budget?", NOW, context="What happened yesterday?")
    assert period.label == "yesterday"                                       # a follow-up keeps the earlier period


def test_transcript_moments_are_added_and_cited_at_their_moment(world):
    world.operator_engine.hits = [{"meeting_db_id": 6, "platform": "teams", "native_meeting_id": "2908", "start": 75,
                                   "end": 79, "speaker": "Dana", "text": "We need the SOC 2 report by March.",
                                   "snippet": "<b>ignored</b>", "rank": 0.9}]
    reader = Reader("We need the SOC 2 report by March.", moment=True)
    page = ask(world, "When do they need the SOC 2 report?", reader)
    assert "TRANSCRIPT MOMENTS" in reader.stdin and '"speaker": "Dana"' in reader.stdin
    assert 'class="quote-chip" href="/meetings/6?t=75"' in page
    assert "Answered from 41 of 121 meetings" in page                      # 40 reports and one more meeting's moment
    searched = world.operator_engine.searches[-1][0]
    assert "soc" in searched and " or " in searched                          # any of the words, not all of them


def test_the_saved_answer_remembers_the_meetings_it_cites(world):
    ask(world, "Who asked for SOC 2 evidence?", Reader("SOC 2 Type II evidence"))
    user = world.accounts.users.by_email(ADMIN)
    saved = world.service.store.questions(user.id, "all")[0]["answer"]
    assert saved["cites"] == [FIRST_ID + 99]
    assert saved["scope"] == {"used": 40, "seen": 120, "period": "", "accounts": []}


def test_chat_across_all_meetings_reads_the_matching_reports_too(world):
    reader = Reader("SOC 2 Type II evidence")
    world.service.ask_llm = reader
    world.client(ADMIN).post("/chat/send", data={"question": "Who asked for SOC 2 evidence?"}, headers=ORIGIN)
    assert FACT in reader.stdin and len(reader.reports()) == 40
    panel = unescape(world.client(ADMIN).get("/chat").text)
    assert "best match it, from the 120 analysed meetings you can see" in panel           # the scope, honestly


# ---- private meetings ----------------------------------------------------------------------------------------------
@pytest.fixture
def team(tmp_path, monkeypatch):
    w = make_world(tmp_path, monkeypatch)
    sam = w.engine_of(SAM)
    w.service.store.save(stored(MEETING + 1, "Globex renewal is on track.", NOW, owner=sam.account))
    sam.hits = [{"meeting_db_id": MEETING, "platform": "teams", "native_meeting_id": "777", "start": 12, "end": 15,
                 "speaker": "Sam", "text": "Credentialing is our biggest problem.", "snippet": "", "rank": 0.9}]
    return w


def asked_by(world, email, question):
    reader = Reader("nothing")
    world.service.ask_llm = reader
    browser(world, email).post("/ask", data={"question": question}, headers=ORIGIN)
    return reader.stdin if reader.calls else ""                      # nothing to read: Claude isn't asked


def test_a_private_meeting_is_never_retrieved_for_someone_who_was_not_part_of_it(team):
    question = "Where are we on credentialing and the renewal?"
    report, said = "faster provider credentialing", "our biggest problem"           # its report, and its transcript
    first = asked_by(team, MANAGER, question)
    assert report in first and said in first                                         # a team meeting, at first
    make_private(team)
    for email in (MANAGER, BEN):
        stdin = asked_by(team, email, question)
        assert report not in stdin and said not in stdin, email
    mine = asked_by(team, SAM, question)
    assert report in mine and said in mine                                           # still there for its owner
