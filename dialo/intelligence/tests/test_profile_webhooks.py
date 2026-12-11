"""Profile: webhook events, a test delivery, rotating the signing secret, the delivery log, API key details
and the bot limit."""
import json
from html import unescape

import httpx
import pytest

from dialo_intel import web_profile, webhook_test
from dialo_intel.webhook_test import (EVENTS, TestResult, WebhookTestError, enabled_events, public_address,
                                      send_test)
from tests.fakes import ORIGIN, World

ADMIN, SAM = "admin@example.test", "sam@example.test"
HOOK = "https://hooks.example/dialo"


def resolver(*ips):
    def resolve(host, port, *args, **kwargs):
        return [(2, 1, 6, "", (ip, port)) for ip in ips]
    return resolve


# ---- which events go out ---------------------------------------------------------------------------
def test_only_meeting_completed_is_sent_until_chosen_otherwise():
    assert enabled_events(None) == {"meeting.completed": True, "meeting.started": False,
                                    "meeting.status_change": False, "bot.failed": False}
    chosen = enabled_events({"bot.failed": True, "meeting.completed": False})
    assert chosen["bot.failed"] is True and chosen["meeting.completed"] is False
    assert [e[0] for e in EVENTS] == ["meeting.completed", "meeting.started", "meeting.status_change", "bot.failed"]


# ---- the test delivery is pinned to a public address ---------------------------------------------------
def test_public_addresses_only():
    assert public_address("hooks.example", 443, resolver("93.184.216.34")) == "93.184.216.34"
    for ips in (("10.0.0.5",), ("93.184.216.34", "127.0.0.1"), ("::ffff:192.168.1.1",), ("169.254.169.254",)):
        with pytest.raises(WebhookTestError):
            public_address("hooks.example", 443, resolver(*ips))
    with pytest.raises(WebhookTestError):
        public_address("hooks.example", 443, lambda *a, **k: [])


def capture(status=204, raise_error=None):
    seen = []

    def handler(request: httpx.Request):
        seen.append(request)
        if raise_error:
            raise raise_error
        return httpx.Response(status, headers={"location": "https://elsewhere.example/"} if status == 302 else {})
    return seen, httpx.MockTransport(handler)


def test_a_test_event_goes_to_the_checked_address_with_the_real_host_name():
    seen, transport = capture(204)
    result = send_test(HOOK, resolver=resolver("93.184.216.34"), transport=transport)
    assert result.ok and result.status_code == 204
    request = seen[0]
    assert request.url.host == "93.184.216.34" and request.headers["host"] == "hooks.example"
    body = json.loads(request.content)
    assert body["event_type"] == "webhook.test" and body["api_version"] == webhook_test.API_VERSION
    assert request.headers["x-dialo-test"] == "1"


@pytest.mark.parametrize("status, words", [(500, "answered 500"), (302, "redirect")])
def test_failed_or_redirected_tests_say_so(status, words):
    _seen, transport = capture(status)
    result = send_test(HOOK, resolver=resolver("93.184.216.34"), transport=transport)
    assert not result.ok and words in result.message


def test_unreachable_and_unsafe_targets_are_reported_not_raised():
    _seen, transport = capture(raise_error=httpx.ConnectError("refused"))
    assert "couldn't connect" in send_test(HOOK, resolver=resolver("93.184.216.34"), transport=transport).message
    assert not send_test("http://hooks.example/x", resolver=resolver("93.184.216.34")).ok
    private = send_test(HOOK, resolver=resolver("10.1.2.3"), transport=transport)
    assert not private.ok and "public" in private.message


# ---- the Profile page ------------------------------------------------------------------------------------
@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_events_are_chosen_and_saved_with_the_link(world):
    admin = world.client(ADMIN)
    page = admin.get("/profile").text
    assert 'name="events" value="meeting.completed" checked' in page and "bot.failed" in page
    saved = admin.post("/profile/webhook", data={"url": HOOK, "events_shown": "1",
                                                     "events": ["bot.failed", "meeting.started", "nope"]},
                       headers=ORIGIN)
    assert "Webhook saved" in saved.text
    assert world.operator_engine.hook["webhook_events"] == {"meeting.completed": False, "meeting.started": True,
                                                            "meeting.status_change": False, "bot.failed": True}


def test_rotating_the_secret_shows_it_once(world):
    admin = world.client(ADMIN)
    assert "Save a webhook link first" in unescape(admin.post("/profile/webhook/rotate", headers=ORIGIN).text)
    admin.post("/profile/webhook", data={"url": HOOK, "events_shown": "1", "events": ["meeting.completed"]},
               headers=ORIGIN)
    rotated = admin.post("/profile/webhook/rotate", headers=ORIGIN)
    secret = world.operator_engine.hook["webhook_secret"]
    assert len(secret) >= 32 and secret in rotated.text and "won't show it again" in unescape(rotated.text)
    assert secret not in admin.get("/profile").text
    assert world.operator_engine.hook["webhook_events"]["meeting.completed"] is True      # events kept


def test_a_form_without_the_boxes_keeps_the_chosen_events(world):
    admin = world.client(ADMIN)
    admin.post("/profile/webhook", data={"url": HOOK, "events_shown": "1", "events": ["bot.failed"]}, headers=ORIGIN)
    admin.post("/profile/webhook", data={"url": HOOK, "secret": "new-secret"}, headers=ORIGIN)
    assert world.operator_engine.hook["webhook_events"]["bot.failed"] is True


def test_tests_are_spaced_out(world, monkeypatch):
    admin = world.client(ADMIN)
    admin.post("/profile/webhook", data={"url": HOOK}, headers=ORIGIN)
    monkeypatch.setattr(web_profile, "send_webhook_test", lambda url: TestResult(True, 200, "Delivered", 5))
    assert "Test delivered" in admin.post("/profile/webhook/test", headers=ORIGIN).text
    assert "Wait a few seconds" in admin.post("/profile/webhook/test", headers=ORIGIN).text


def test_send_test_reports_the_outcome(world, monkeypatch):
    monkeypatch.setattr(web_profile, "TEST_GAP_S", 0)
    admin = world.client(ADMIN)
    assert "Save a webhook link first" in unescape(admin.post("/profile/webhook/test", headers=ORIGIN).text)
    admin.post("/profile/webhook", data={"url": HOOK}, headers=ORIGIN)
    sent = []
    monkeypatch.setattr(web_profile, "send_webhook_test",
                        lambda url: sent.append(url) or TestResult(True, 200, "Delivered", 41))
    assert "Test delivered" in admin.post("/profile/webhook/test", headers=ORIGIN).text and sent == [HOOK]
    monkeypatch.setattr(web_profile, "send_webhook_test", lambda url: TestResult(False, 500, "Your link answered 500", 12))
    assert "answered 500" in admin.post("/profile/webhook/test", headers=ORIGIN).text


def test_the_delivery_log_is_a_table(world):
    browser = world.client(ADMIN)
    world.operator_engine.webhook_deliveries = lambda limit=20: [
        {"event_type": "meeting.completed", "outcome": "delivered", "status_code": 200, "attempt": 0,
         "created_at": "2026-12-08T10:00:00+00:00", "meeting_id": 6, "target_host": "hooks.example"},
        {"event_type": "bot.failed", "outcome": "failed", "status_code": 503, "attempt": 2,
         "created_at": "2026-12-08T11:00:00+00:00", "meeting_id": None, "target_host": "hooks.example"}]
    page = browser.get("/profile").text
    assert "<table class=\"deliveries\">" in page and 'href="/meetings/6"' in page and "503" in page
    assert "pill bad" in page and "pill good" in page


def test_api_keys_show_scopes_use_and_expiry_and_everyone_sees_their_bot_limit(world):
    admin = world.client(ADMIN)
    world.admin.keys = lambda user_id: [{"id": 7, "name": "dialo-api:Reports", "scopes": ["bot", "tx"],
                                         "created_at": "2026-12-01T10:00:00", "last_used_at": None,
                                         "expires_at": "2027-12-01T10:00:00"}]
    page = admin.get("/profile").text
    assert "bot, tx" in page and "01 Dec 2027" in page and "never" in page
    assert "3 notetakers at once" in page
    sam = world.client(SAM)
    assert "notetakers at once" in sam.get("/profile").text
