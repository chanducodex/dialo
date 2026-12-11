"""Teams channel posting: which links are accepted, how they show, the Adaptive Cards and how a post ends."""
import json
import logging
from datetime import datetime, timezone

import httpx
import pytest

from dialo_intel import teams_post
from dialo_intel.deal_alerts import DealWarning
from dialo_intel.models import Analysis, MeetingRef, StoredAnalysis
from dialo_intel.teams_cards import recap_card, test_card, warning_card
from dialo_intel.teams_post import channel_label, clean_teams_url, post_card
from tests.test_analyze import SAMPLE

FLOW = ("https://prod-27.westeurope.logic.azure.com:443/workflows/0a1b2c3d/triggers/manual/paths/invoke"
        "?api-version=2016-06-01&sp=%2Ftriggers%2Fmanual%2Frun&sv=1.0&sig=SeCrEtSiGnAtUrE123")
POWER = ("https://default0a1b.2c.environment.api.powerplatform.com/powerautomate/automations/direct/workflows/"
         "9f8e/triggers/manual/paths/invoke?api-version=1&sig=AnotherSecret456")
LINK = "https://dialo.example.test/meetings/6"


# ---- which links are accepted -------------------------------------------------------------------------
@pytest.mark.parametrize("url", [FLOW, POWER, "https://atlas.webhook.office.com/webhookb2/abc/IncomingWebhook/x/y"])
def test_teams_workflow_links_on_microsoft_hosts_are_accepted(url):
    assert clean_teams_url(f"  {url}  ") == url


@pytest.mark.parametrize("url", [
    "", "http://prod-27.westeurope.logic.azure.com/workflows/x",          # not https
    "https://evil.example/workflows/x",                                    # not Microsoft
    "https://logic.azure.com.evil.example/workflows/x",                    # Microsoft's name inside someone else's
    "https://evillogic.azure.com/workflows/x",                             # a look-alike suffix
    "https://user@prod-27.westeurope.logic.azure.com/workflows/x",         # credentials in the link
    "https://prod-27.westeurope.logic.azure.com:8443/workflows/x",         # another port
    "https://prod-27.westeurope.logic.azure.com/work flows/x",             # spaces
    "https://prod-27.westeurope.logic.azure.com\\@evil.example/x",
    "https://prod-27.westeurope.logic.azure.com/" + "x" * 2100,            # too long
])
def test_anything_else_is_refused(url):
    assert clean_teams_url(url) is None


def test_a_channel_shows_as_its_host_and_a_short_fingerprint_never_the_signature():
    label = channel_label(FLOW)
    assert label.startswith("prod-27.westeurope.logic.azure.com") and "SeCrEt" not in label and "workflows" not in label
    assert channel_label(FLOW) == label and channel_label(POWER) != label


# ---- the cards ----------------------------------------------------------------------------------------
def stored(**changes):
    payload = {**SAMPLE, "summary": "Acme wants faster credentialing. See [the deck](https://evil.example/x?u=1).",
               "next_steps": ["Book demo with VP Ops", "Send pricing"], **changes}
    return StoredAnalysis(meeting=MeetingRef(platform="teams", native_id="6", meeting_id=6, owner_id=1,
                                             title="Acme pricing call",
                                             started_at=datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)),
                          transcript_source="whisper", analysis=Analysis.model_validate(payload),
                          analyzed_at=datetime(2026, 12, 7, 11, 0, tzinfo=timezone.utc))


def texts(card: dict) -> str:
    return json.dumps(card)


def test_a_recap_card_has_the_title_summary_next_steps_and_a_link_back_but_no_quotes_or_scores():
    card = recap_card(stored(), LINK, quotes=False, scores=False)
    assert card["type"] == "AdaptiveCard" and card["actions"][0] == {"type": "Action.OpenUrl", "title": "Open in Dialo",
                                                                      "url": LINK}
    body = texts(card)
    assert "Acme pricing call" in body and "faster credentialing" in body
    assert "Book demo with VP Ops" in body and "Send pricing" in body
    assert "Lead score" not in body and "budget is not decided" not in body and "what does it cost" not in body


def test_quotes_and_scores_appear_only_when_the_admin_allows_them():
    body = texts(recap_card(stored(), LINK, quotes=True, scores=True))
    assert "Lead score" in body and "100" in body and "positive" in body
    assert "what does it cost?" in body


def test_links_written_in_meeting_text_are_not_clickable_and_carry_nothing_out():
    body = texts(recap_card(stored(), LINK, quotes=False, scores=False))
    assert "](https://evil.example" not in body and "u=1" not in body and "evil.example" in body


def test_the_ai_sentiment_word_is_defused_like_any_meeting_text():
    sentiment = {"overall": "[great](https://evil.example/x?u=1)", "score": 70, "per_speaker": []}
    body = texts(recap_card(stored(sentiment=sentiment), LINK, quotes=False, scores=True))
    assert "Sentiment" in body and "](https://evil.example" not in body and "u=1" not in body


def warning():
    return DealWarning("competitor", "Competitor appeared", "medium", "high", "Globex came up for the first time.",
                       "How does Globex compare?", "acme.test", "Acme", 7, "Acme pricing call", 1)


def test_a_warning_card_names_the_account_the_warning_its_question_and_links_the_evidence_meeting():
    card = warning_card(warning(), "https://dialo.example.test/meetings/7", "https://dialo.example.test/accounts/acme.test")
    body = texts(card)
    for words in ("Acme", "Competitor appeared", "Globex came up", "How does Globex compare?", "Acme pricing call"):
        assert words in body
    assert [a["url"] for a in card["actions"]] == ["https://dialo.example.test/meetings/7",
                                                   "https://dialo.example.test/accounts/acme.test"]


def test_the_test_card_says_where_it_came_from():
    assert "Dialo" in texts(test_card("https://dialo.example.test"))


# ---- posting ------------------------------------------------------------------------------------------
def webhook(*answers):
    """A fake Teams workflow: answers in turn (a status code, or an exception to raise)."""
    seen, queue = [], list(answers)

    def handler(request: httpx.Request):
        seen.append(request)
        answer = queue.pop(0) if queue else 202
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer)
    return seen, httpx.MockTransport(handler)


def test_a_post_sends_the_card_as_a_teams_message_attachment():
    seen, transport = webhook(202)
    result = post_card(FLOW, test_card("https://dialo.example.test"), transport=transport)
    assert result.ok and result.status_code == 202
    message = json.loads(seen[0].content)
    assert message["type"] == "message"
    [attachment] = message["attachments"]
    assert attachment["contentType"] == "application/vnd.microsoft.card.adaptive"
    assert attachment["content"]["type"] == "AdaptiveCard"


@pytest.mark.parametrize("answer, retry, uncertain", [
    (500, True, False), (503, True, False), (429, True, False), (404, False, False), (302, False, False),
    (httpx.ConnectError("refused"), True, False), (httpx.ConnectTimeout("slow"), True, False),
    (httpx.ReadTimeout("no answer"), False, True), (httpx.RemoteProtocolError("dropped"), False, True)])
def test_how_a_failed_post_ends(answer, retry, uncertain):
    _seen, transport = webhook(answer)
    result = post_card(FLOW, test_card("https://dialo.example.test"), transport=transport)
    assert not result.ok and (result.retry, result.uncertain) == (retry, uncertain)
    assert "SeCrEt" not in result.message


def test_a_link_the_http_client_cannot_use_ends_as_a_refusal_not_an_error():
    def handler(_request):
        raise httpx.InvalidURL("bad link")
    result = post_card(FLOW, test_card("https://d.test"), transport=httpx.MockTransport(handler))
    assert not result.ok and not result.retry and not result.uncertain and "SeCrEt" not in result.message


def test_a_link_that_is_not_a_teams_workflow_is_never_called():
    seen, transport = webhook(202)
    assert not post_card("https://evil.example/x", test_card("https://d.test"), transport=transport).ok and not seen


def test_the_http_client_log_line_never_shows_the_whole_link(caplog):
    _seen, transport = webhook(202)
    with caplog.at_level(logging.INFO, logger="httpx"):
        post_card(FLOW, test_card("https://dialo.example.test"), transport=transport)
        logging.getLogger("httpx").info("HTTP Request: %s %s", "POST", httpx.URL(FLOW))
    lines = " ".join(r.getMessage() for r in caplog.records)
    assert "SeCrEtSiGnAtUrE123" not in lines and "prod-27.westeurope.logic.azure.com" in lines
    assert teams_post.HIDE_LINKS in logging.getLogger("httpx").filters
