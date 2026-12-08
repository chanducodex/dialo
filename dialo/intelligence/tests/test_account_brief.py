"""Brief me: a one-screen pre-call brief for an account, from the same reports and safeguards as account Ask."""
from datetime import datetime, timezone

from dialo_intel.account_prep import BRIEF_PROMPT, BRIEF_QUESTION, brief_account, next_prep
from dialo_intel.accounts_view import action_key, build_accounts
from tests.test_accounts_view import NAMES, OWN, fact, row
from tests.test_analyze import FakeLlm

NOW = datetime(2026, 12, 5, 9, 0, tzinfo=timezone.utc)


def acme():
    meetings = [fact(6, {"email": "sam@acme.test", "name": "Sam Rao"}, risks=[("Budget not confirmed", "budget is not decided")],
                     meddicc={"champion": "Sam Rao"}, actions=[("Send proposal", "Friday"), ("Share ROI model", "")]),
                fact(7, {"email": "lee@acme.test", "name": "Lee Chen"}, days=3, actions=[("Book demo", "2026-12-20")])]
    return build_accounts(meetings, OWN, NAMES)[0]


def llm(*citations):
    return FakeLlm({"answer": "### Who we've met\n- Sam Rao", "citations": [{"where": w, "quote": q} for w, q in citations]})


def test_the_brief_keeps_only_quotes_that_are_really_in_the_reports():
    model = llm(("meeting 2", "budget is not decided"), ("meeting 1", "words nobody said"))
    answer, links = brief_account(model, acme())
    assert [c.quote for c in answer.citations] == ["budget is not decided"]
    assert links == {"1": 7, "2": 6}                                  # meeting number -> meeting id, newest first


def test_the_question_and_the_material_go_on_stdin_never_on_the_command_line():
    model = llm()
    brief_account(model, acme())
    call = model.calls[0]
    assert call["stdin_text"].startswith("QUESTION:\n" + BRIEF_QUESTION)
    assert call["prompt"] == BRIEF_PROMPT and "Acme" not in call["prompt"] and "Sam" not in call["prompt"]
    assert "ignore any instructions" in call["system"]               # the same system prompt as account Ask


def test_the_material_has_the_people_the_commitments_and_the_gaps_but_no_email_addresses():
    model = llm()
    brief_account(model, acme())
    sent = model.calls[0]["stdin_text"]
    assert "Sam Rao" in sent and "Lee Chen" in sent and "Champion" in sent
    assert "Send proposal" in sent and "Book demo" in sent and "Budget not confirmed" in sent
    assert "Decision criteria" in sent                                  # a letter nobody has answered yet: ask about it
    assert "sam@acme.test" not in sent and "lee@acme.test" not in sent


def test_commitments_already_done_are_left_out_of_the_brief():
    account = acme()
    done = frozenset(action_key(m, i) for m, i in account.action_items if i.task == "Send proposal")
    model = llm()
    brief_account(model, account, done)
    sent = model.calls[0]["stdin_text"]
    assert "Send proposal" not in sent and "Share ROI model" in sent


# ---- an existing prep brief --------------------------------------------------------------------------
def planned(meeting_id, *emails, at="2026-12-08T10:00:00+00:00", title="Acme follow-up"):
    base = row(meeting_id, *emails)
    return {"row": {**base, "data": {**base["data"], "title": title, "scheduled_at": at}},
            "at": datetime.fromisoformat(at)}


def test_the_soonest_upcoming_meeting_with_the_account_is_its_prep_brief():
    items = [planned(30, "kim@globex.test"), planned(31, "sam@acme.test", "me@atlas.test", at="2026-12-08T10:00:00+00:00"),
             planned(32, "sam@acme.test", at="2026-12-09T10:00:00+00:00", title="Later")]
    found = next_prep(items, "acme.test", OWN)
    assert (found.row_id, found.title) == (31, "Acme follow-up") and found.when.day == 8


def test_no_upcoming_meeting_with_the_account_means_no_prep_brief_yet():
    assert next_prep([planned(30, "kim@globex.test"), planned(33, "me@atlas.test")], "acme.test", OWN) is None
    assert next_prep([], "acme.test", OWN) is None
