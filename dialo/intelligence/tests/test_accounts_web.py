"""The Accounts pages: the list, one account, Ask about the account, and the prep brief."""
import re
from datetime import datetime, timedelta, timezone
from html import unescape

import pytest

from dialo_intel.llm import LlmError
from dialo_intel.models import Analysis, MeetingRef, StoredAnalysis
from dialo_intel.web_meeting_tools import ASK_BUSY, ASK_FAILED, ASK_GATE
from tests.fakes import ORIGIN, World
from tests.test_analyze import SAMPLE, FakeLlm

ADMIN = "admin@atlas.test"
NOW = datetime.now(timezone.utc).replace(microsecond=0)


def analysed(meeting_id, *, days_ago, score=60, title=None, owner=1, actions=None):
    when = NOW - timedelta(days=days_ago)
    extra = ({"action_items": [{"owner": "Atlas", "task": t, "due": d, "quote": "I will"} for t, d in actions]}
             if actions is not None else {})
    return StoredAnalysis(meeting=MeetingRef(platform="teams", native_id=str(meeting_id), meeting_id=meeting_id,
                                             owner_id=owner, title=title or f"Acme call {meeting_id}", started_at=when),
                          transcript_source="whisper",
                          analysis=Analysis.model_validate({**SAMPLE, **extra, "lead_score": {"score": score, "reasons": []}}),
                          analyzed_at=when)


def engine_row(meeting_id, *emails, status="completed", days_ago=1, owner=1):
    at = NOW - timedelta(days=days_ago)
    return {"id": meeting_id, "user_id": owner, "platform": "teams", "native_meeting_id": str(meeting_id),
            "status": status, "start_time": None if status == "scheduled" else at.isoformat(), "end_time": None,
            "data": {"title": f"Meeting {meeting_id}", "scheduled_at": at.isoformat(), "calendar_managed": True,
                     "attendees": [{"email": e, "name": e.split("@")[0].title()} for e in emails]}}


@pytest.fixture
def world(tmp_path):
    rows = [engine_row(6, "sam@acme-health.test", ADMIN, days_ago=5),
            engine_row(7, "sam@acme-health.test", "lee@acme-health.test", days_ago=1),
            engine_row(8, "kim@atlas.test", ADMIN, days_ago=2),
            engine_row(20, "sam@acme-health.test", "new@acme-health.test", status="scheduled", days_ago=-1)]
    w = World(tmp_path, rows=rows)
    for stored in (analysed(6, days_ago=5, score=80), analysed(7, days_ago=1, score=55, title="Acme pricing"),
                   analysed(8, days_ago=2, title="Internal sync")):
        w.service.store.save(stored)
    w.service.store.remember_meetings(rows)
    w.service.store.log_sync(6, "preview", "98765", {}, None)
    return w


def test_the_list_shows_customer_companies_not_internal_meetings(world):
    page = unescape(world.client(ADMIN).get("/accounts").text)
    assert "Acme Health" in page and 'data-href="/accounts/acme-health.test"' in page
    assert "kim@atlas.test" not in page and "Internal sync" not in page
    assert "At risk" in page and "/7" in page and "98765" in page


def test_search_filters_the_list(world):
    browser = world.client(ADMIN)
    assert "Acme Health" in browser.get("/accounts?q=acme").text
    assert "Acme Health" not in browser.get("/accounts?q=globex").text


def test_one_account_has_health_meddicc_risks_people_and_a_timeline(world):
    page = unescape(world.client(ADMIN).get("/accounts/acme-health.test").text)
    assert "Is this deal on track?" in page and "Lead score fell from 80 to 55" in page
    assert "Economic buyer" in page and "VP Operations" in page and "Who on your side wants this most" in page
    assert "budget not confirmed" in page.lower() and "budget is not decided" in page
    assert "lee@acme-health.test" in page and 'href="/meetings/7"' in page and 'href="/meetings/6"' in page
    assert "<polyline" in page and "Send proposal" in page


def test_unknown_or_malformed_accounts_are_not_found(world):
    browser = world.client(ADMIN)
    assert browser.get("/accounts/globex.test").status_code == 404
    assert browser.get("/accounts/..%2F..%2Fetc").status_code == 404


def test_people_see_only_accounts_from_meetings_they_may_read(world):
    world.client(ADMIN)                                       # the first sign-in becomes the admin
    sam = world.client("sam@atlas.test")                      # signed up, never invited to the meetings
    assert "Acme Health" not in sam.get("/accounts").text
    assert sam.get("/accounts/acme-health.test").status_code == 404


def test_invited_colleagues_see_the_accounts_of_meetings_they_were_on(world):
    world.client(ADMIN)
    admin = world.accounts.users.by_email(ADMIN)
    extra = engine_row(9, "pat@atlas.test", "sam@acme-health.test", days_ago=3)
    world.service.store.remember_meetings([extra])
    world.service.store.save(analysed(9, days_ago=3, title="Acme intro with Pat"))
    for email in ("kim@atlas.test", "pat@atlas.test"):
        world.accounts.invite(admin, email, "member")
    kim = unescape(world.client("kim@atlas.test").get("/accounts").text)
    assert "Acme Health" not in kim                          # Kim was only on the internal meeting
    pat = world.client("pat@atlas.test")
    page = unescape(pat.get("/accounts/acme-health.test").text)
    assert "Acme intro with Pat" in page and "Acme pricing" not in page


def test_ask_about_the_account_answers_from_its_meetings_with_checked_quotes(world):
    world.service.ask_llm = FakeLlm({"answer": "They want faster credentialing.", "citations": [
        {"where": "meeting 1", "quote": "Acme Health wants faster provider credentialing"},
        {"where": "meeting 2", "quote": "words nobody said"}]})
    browser = world.client(ADMIN)
    done = browser.post("/accounts/acme-health.test/ask", data={"question": "What do they want?"}, headers=ORIGIN)
    page = unescape(done.text)
    assert "They want faster credentialing." in page and "words nobody said" not in page
    sent = world.service.ask_llm.calls[0]["stdin_text"]
    assert "Acme pricing" in sent and "Internal sync" not in sent              # only this account's meetings
    assert "Type a question" in unescape(browser.post("/accounts/acme-health.test/ask", data={"question": " "},
                                                      headers=ORIGIN).text)


def test_the_prep_brief_uses_the_accounts_history(world):
    page = unescape(world.client(ADMIN).get("/accounts/prep/20").text)
    assert "Prep" in page and "Acme Health" in page and "new@acme-health.test" in page
    assert "Recap the last meeting" in page and "Who on your side wants this most" in page
    assert "budget not confirmed" in page.lower()


def test_prep_refuses_meetings_that_arent_yours(world):
    assert world.client(ADMIN).get("/accounts/prep/999").status_code == 404


def test_coming_up_links_to_the_prep_brief_for_meetings_with_customers(world):
    page = world.client(ADMIN).get("/").text
    assert 'href="/accounts/prep/20"' in page


def test_the_list_and_account_show_prospect_sentiment_and_follow_ups(world):
    browser = world.client(ADMIN)
    listed = unescape(browser.get("/accounts").text)
    assert "Prospect sentiment" in listed and "100% positive of 2" in listed          # Sam, in both meetings
    assert "1 follow-up" in listed and "first after 4 days" in listed
    page = unescape(browser.get("/accounts/acme-health.test").text)
    assert "Prospect response" in page and 'href="/meetings/6"' in page and "acct-moodbar" in page


# ---- the Ask bar at the top ---------------------------------------------------------------------------
ACCOUNT = "/accounts/acme-health.test"
FETCH = {**ORIGIN, "x-requested-with": "fetch"}


def without_upcoming(world):
    world.operator_engine.rows = [r for r in world.operator_engine.rows if r["status"] != "scheduled"]


def test_the_ask_bar_sits_under_the_header_above_the_health_card_with_chips_from_the_accounts_data(world):
    page = unescape(world.client(ADMIN).get(ACCOUNT).text)
    assert page.index("<h1>") < page.index('id="ask"') < page.index("Is this deal on track?")
    assert 'action="/accounts/acme-health.test/ask"' in page and 'maxlength="500"' in page
    chips = re.findall(r'<button class="chip"[^>]*name="question" value="([^"]*)"[^>]*>([^<]*)</button>', page)
    assert len(chips) == 3
    assert "budget not confirmed" in chips[0][0] and "Book demo with VP Ops" in chips[1][0]
    assert 'aria-label="Ask about this account"' in page                      # not labelled by placeholder only


def test_a_chip_asks_its_question_and_the_answer_shows_right_under_the_bar(world):
    world.service.ask_llm = FakeLlm({"answer": "Budget is the open point.", "citations": []})
    browser = world.client(ADMIN)
    chip = re.search(r'name="question" value="([^"]*)"', browser.get(ACCOUNT).text.split('class="chip"', 1)[1]).group(1)
    page = unescape(browser.post(f"{ACCOUNT}/ask", data={"question": unescape(chip)}, headers=ORIGIN).text)
    assert "Budget is the open point." in page
    assert page.index("Budget is the open point.") < page.index("Is this deal on track?")
    assert "budget not confirmed" in world.service.ask_llm.calls[0]["stdin_text"].split("MEETING REPORTS")[0]


def test_earlier_questions_fold_away_under_the_latest(world):
    world.service.ask_llm = FakeLlm({"answer": "An answer.", "citations": []})
    browser = world.client(ADMIN)
    for text in ("First question?", "Second question?"):
        browser.post(f"{ACCOUNT}/ask", data={"question": text}, headers=ORIGIN)
    page = unescape(browser.get(ACCOUNT).text)
    assert page.index("Second question?") < page.index("acct-earlier") < page.index("First question?")
    assert page.index("acct-earlier") < page.index("Is this deal on track?")


# ---- Brief me ----------------------------------------------------------------------------------------
def test_brief_me_is_a_button_at_the_top_that_works_in_place(world):
    without_upcoming(world)
    page = unescape(world.client(ADMIN).get(ACCOUNT).text)
    assert 'action="/accounts/acme-health.test/brief"' in page and "Brief me" in page
    assert page.index("Brief me") < page.index("Is this deal on track?")
    assert 'id="brief"' in page and 'aria-live="polite"' in page
    assert page.count("/static/account.js") == 1


def test_an_existing_prep_brief_is_linked_instead_of_a_second_brief(world):
    page = unescape(world.client(ADMIN).get(ACCOUNT).text)          # a call with them is on the calendar (meeting 20)
    assert 'href="/accounts/prep/20"' in page and "Prep brief" in page
    assert "/brief" not in page.replace("/accounts/prep/20", "")


def test_brief_me_answers_from_this_accounts_reports_with_checked_quotes(world):
    without_upcoming(world)
    world.service.ask_llm = FakeLlm({"answer": "### Risks\n- Budget is not decided yet.", "citations": [
        {"where": "meeting 1", "quote": "Acme Health wants faster provider credentialing"},
        {"where": "meeting 2", "quote": "words nobody said"}]})
    done = world.client(ADMIN).post(f"{ACCOUNT}/brief", headers=FETCH)
    page = unescape(done.text)
    assert done.status_code == 200 and "<h3>Risks</h3>" in page and "Budget is not decided yet." in page
    assert "words nobody said" not in page and 'href="/meetings/7"' in page
    assert "<html" not in page                                                # a fragment, not the whole page
    call = world.service.ask_llm.calls[0]
    assert "Acme pricing" in call["stdin_text"] and "Internal sync" not in call["stdin_text"]
    assert call["stdin_text"].startswith("QUESTION:\n") and "Acme" not in call["prompt"]


def test_brief_me_failures_come_back_as_plain_text(world):
    class Down:
        def complete_json(self, **_):
            raise LlmError("claude: exit 1 with secret-token-123 in stderr")

    world.service.ask_llm = Down()
    browser = world.client(ADMIN)
    failed = browser.post(f"{ACCOUNT}/brief", headers=FETCH)
    assert failed.status_code == 502 and failed.headers["content-type"].startswith("text/plain")
    assert failed.text == ASK_FAILED and "secret-token" not in failed.text
    with ASK_GATE.turn(world.accounts.users.by_email(ADMIN).id):             # already answering something else
        busy = browser.post(f"{ACCOUNT}/brief", headers=FETCH)
    assert busy.status_code == 429 and busy.text == ASK_BUSY


def test_brief_me_is_refused_for_accounts_you_cannot_see(world):
    world.client(ADMIN)
    sam = world.client("sam@atlas.test")
    assert sam.post(f"{ACCOUNT}/brief", headers=FETCH).status_code == 404
    assert world.client(ADMIN).post("/accounts/globex.test/brief", headers=FETCH).status_code == 404


def test_without_javascript_brief_me_saves_the_brief_with_the_questions_asked(world):
    without_upcoming(world)
    world.service.ask_llm = FakeLlm({"answer": "A saved brief.", "citations": []})
    browser = world.client(ADMIN)
    sent = browser.post(f"{ACCOUNT}/brief", headers=ORIGIN, follow_redirects=False)
    assert sent.status_code == 303 and sent.headers["location"].startswith(ACCOUNT)
    assert "A saved brief." in unescape(browser.get(ACCOUNT).text)


# ---- the trend chart ---------------------------------------------------------------------------------
def test_the_trend_chart_shows_points_the_latest_value_and_the_change_in_words(world):
    page = unescape(world.client(ADMIN).get(ACCOUNT).text)
    assert page.count('<circle class="pt ') == 4                                        # two meetings, lead score and sentiment
    assert "Lead score down 25 since the first call" in page
    assert re.search(r"<text[^>]*>55</text>", page)
    assert 'preserveAspectRatio="none"' not in page                            # round points, not a stretched line


# ---- action items: done and overdue first ------------------------------------------------------------
@pytest.fixture
def with_actions(world):
    world.service.store.save(analysed(7, days_ago=1, score=55, title="Acme pricing", actions=[
        ("Plan rollout", "2999-01-01"), ("Send contract", "2020-01-01"), ("Share deck", "")]))
    world.service.store.save(analysed(6, days_ago=5, score=80, actions=[("Recap email", "")]))
    return world


def keys_in(page):
    return {task: key for key, task in re.findall(
        r'/actions/([0-9a-f]{16})/done"[^>]*>\s*(?:<[^>]*>\s*)*<input[^>]*aria-label="Done: ([^"]*)"', page)}


def checkbox_of(page, task):
    return re.search(r'<input[^>]*type="checkbox"[^>]*aria-label="Done: ' + re.escape(task) + r'"[^>]*>', page).group(0)


def test_action_items_have_a_done_checkbox_and_overdue_ones_come_first(with_actions):
    page = unescape(with_actions.client(ADMIN).get(ACCOUNT).text)
    assert page.index("Send contract") < page.index("Plan rollout") < page.index("Share deck")
    assert page.count('class="pill bad">Overdue') == 1
    assert 'id="actions"' in page and "checked" not in checkbox_of(page, "Send contract")


def test_done_is_saved_and_done_items_drop_to_the_bottom(with_actions):
    browser = with_actions.client(ADMIN)
    key = keys_in(unescape(browser.get(ACCOUNT).text))["Send contract"]
    marked = browser.post(f"{ACCOUNT}/actions/{key}/done", data={"done": "1"}, headers=FETCH)
    assert marked.status_code == 200 and marked.json() == {"done": True}
    page = unescape(browser.get(ACCOUNT).text)
    assert "checked" in checkbox_of(page, "Send contract") and "Overdue" not in page
    assert page.index("Plan rollout") < page.index("Share deck") < page.index("Send contract")
    unmarked = browser.post(f"{ACCOUNT}/actions/{key}/done", data={"done": "0"}, headers=FETCH)
    assert unmarked.json() == {"done": False}
    assert "checked" not in checkbox_of(unescape(browser.get(ACCOUNT).text), "Send contract")


def test_done_only_works_for_the_accounts_own_items_and_for_people_who_can_see_it(with_actions):
    browser = with_actions.client(ADMIN)
    assert browser.post(f"{ACCOUNT}/actions/{'0' * 16}/done", data={"done": "1"}, headers=FETCH).status_code == 404
    assert browser.post(f"{ACCOUNT}/actions/not-a-key/done", data={"done": "1"}, headers=FETCH).status_code == 404
    key = next(iter(keys_in(unescape(browser.get(ACCOUNT).text)).values()))
    assert with_actions.client("sam@atlas.test").post(f"{ACCOUNT}/actions/{key}/done", data={"done": "1"},
                                                      headers=FETCH).status_code == 404
    plain = browser.post(f"{ACCOUNT}/actions/{key}/done", data={"done": "1"}, headers=ORIGIN, follow_redirects=False)
    assert plain.status_code == 303 and plain.headers["location"] == f"{ACCOUNT}#actions"
