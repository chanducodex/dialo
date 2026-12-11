"""The Gmail transport: configuration, the RFC 2822 message, the token exchange and the send.

No network and no real credentials: every call goes to an httpx mock transport, with made-up values.
"""
import base64
import email as stdlib_email
import json
from email import policy
from urllib.parse import parse_qs

import httpx
import pytest

from dialo_intel.gmail_mailer import SEND_URL, TOKEN_URL, GmailCredentials, GmailMailer, build_message
from dialo_intel.mailer import GraphMailer, MailConfig, MailError, MailUncertain, load_mail_config, make_mailer
from dialo_intel.notify import Email

REFRESH, CLIENT, SECRET = "fake-refresh-token-0001", "fake-client.apps.test", "fake-client-secret-0002"
TOKEN_JSON = json.dumps({"refresh_token": REFRESH, "client_id": CLIENT, "client_secret": SECRET})
GMAIL_ENV = {"DIALO_MAIL_TRANSPORT": "gmail", "DIALO_GMAIL_TOKEN_JSON": TOKEN_JSON}
MAIL = Email("test", "test:1", ("sam@example.test",), "Your code", "<p>Hello <b>there</b></p>", "Hello there")


def parse(raw: bytes):
    return stdlib_email.message_from_bytes(raw, policy=policy.default)


# ---- configuration ---------------------------------------------------------------------------------
def test_gmail_is_chosen_with_the_transport_and_a_token_in_the_environment():
    config = load_mail_config(GMAIL_ENV)
    assert config.transport == "gmail" and config.configured and config.provider == "Gmail"
    assert config.sender == "" and config.sender_label == "the authorised Gmail mailbox"
    shown = repr(config)
    assert REFRESH not in shown and SECRET not in shown


def test_graph_stays_the_default_and_unknown_transports_are_not_configured():
    assert load_mail_config({}).transport == "graph"
    assert load_mail_config({"DIALO_MAIL_TRANSPORT": " GRAPH "}).transport == "graph"
    odd = load_mail_config({**GMAIL_ENV, "DIALO_MAIL_TRANSPORT": "smtp"})
    assert odd.transport == "invalid" and not odd.configured and odd.provider == "an unknown transport"


def test_the_token_can_come_from_a_file_and_the_file_wins(tmp_path):
    path = tmp_path / "gmail.json"
    path.write_text(json.dumps({"refresh_token": "from-file", "client_id": CLIENT, "client_secret": SECRET,
                                "token_uri": "https://evil.example/token"}), encoding="utf-8")
    config = load_mail_config({**GMAIL_ENV, "DIALO_GMAIL_TOKEN_FILE": str(path)})
    assert config.configured and config.gmail.refresh_token == "from-file"


@pytest.mark.parametrize("token_json", ["", "not json", "[1, 2]", "{}", json.dumps({"refresh_token": "a", "client_id": "b"}),
                                        json.dumps({"refresh_token": 1, "client_id": "b", "client_secret": "c"})])
def test_missing_or_unreadable_gmail_credentials_mean_preview_only(token_json, tmp_path):
    assert not load_mail_config({"DIALO_MAIL_TRANSPORT": "gmail", "DIALO_GMAIL_TOKEN_JSON": token_json}).configured
    missing = load_mail_config({"DIALO_MAIL_TRANSPORT": "gmail", "DIALO_GMAIL_TOKEN_FILE": str(tmp_path / "nope.json")})
    assert not missing.configured


def test_a_bad_sender_address_is_refused_but_none_is_fine():
    assert load_mail_config({**GMAIL_ENV, "DIALO_MAIL_SENDER": "dialo@example.test"}).configured
    assert not load_mail_config({**GMAIL_ENV, "DIALO_MAIL_SENDER": "not an address"}).configured


def test_microsoft_settings_are_ignored_when_gmail_is_chosen():
    config = load_mail_config({**GMAIL_ENV, "DIALO_GRAPH_CLIENT_ID": "app", "DIALO_GRAPH_CLIENT_SECRET": "x"})
    assert config.client_id == "" and not config.borrowed


def test_make_mailer_follows_the_transport():
    assert isinstance(make_mailer(load_mail_config(GMAIL_ENV)), GmailMailer)
    assert isinstance(make_mailer(MailConfig()), GraphMailer)


# ---- the message -------------------------------------------------------------------------------------
def test_the_message_is_multipart_alternative_with_text_then_html():
    message = parse(build_message(MAIL, ["sam@example.test"], "dialo@example.test"))
    assert message.get_content_type() == "multipart/alternative"
    plain, html = message.get_payload()
    assert plain.get_content_type() == "text/plain" and plain.get_content().strip() == "Hello there"
    assert html.get_content_type() == "text/html" and "<b>there</b>" in html.get_content()
    assert message["To"] == "sam@example.test" and message["From"] == "dialo@example.test"


def test_a_non_ascii_subject_is_encoded_per_rfc_2047_and_round_trips():
    subject = "Café résumé – 你好 ✓"
    raw = build_message(Email("t", "k", (), subject, "<p>x</p>", "x"), ["sam@example.test"])
    assert b"Subject: =?utf-8?" in raw and subject.encode("utf-8") not in raw
    assert parse(raw)["Subject"] == subject
    body = build_message(Email("t", "k", (), "s", "<p>Grüße ✓</p>", "Grüße ✓"), ["sam@example.test"])
    assert "Grüße ✓" in parse(body).get_payload()[0].get_content()


@pytest.mark.parametrize("field", ["subject", "from_name"])
def test_line_breaks_in_header_values_cannot_start_another_header(field):
    evil = "Hi\r\nBcc: victim@example.test\nX-Injected: yes Cc: other@example.test"
    values = {"subject": "Hello", "from_name": "Asha", field: evil}
    mail = Email("t", "k", (), values["subject"], "<p>x</p>", "x", from_name=values["from_name"])
    raw = build_message(mail, ["sam@example.test"], "dialo@example.test")
    headers = parse(raw)
    assert headers["Bcc"] is None and headers["Cc"] is None and headers["X-Injected"] is None
    assert not any(line.lower().startswith((b"bcc:", b"cc:", b"x-injected:")) for line in raw.split(b"\r\n"))


def test_the_sender_name_is_shown_and_a_missing_sender_leaves_from_to_gmail():
    named = parse(build_message(Email("t", "k", (), "s", "<p>x</p>", "x", from_name="Asha, J. via Dialo"),
                                ["sam@example.test"], "dialo@example.test"))
    assert named["From"].addresses[0].display_name == "Asha, J. via Dialo"
    assert named["From"].addresses[0].addr_spec == "dialo@example.test"
    assert parse(build_message(MAIL, ["sam@example.test"]))["From"] is None


def test_many_recipients_go_in_one_to_line():
    message = parse(build_message(MAIL, ["a@example.test", "b@example.test"]))
    assert [a.addr_spec for a in message["To"].addresses] == ["a@example.test", "b@example.test"]


# ---- the token exchange and the send, over a mock transport ---------------------------------------
class Google:
    """A stand-in for Google's two endpoints that records what it was asked."""

    def __init__(self, token_status=200, send_status=200, send_body=None, boom=None):
        self.requests, self.token_status, self.send_status = [], token_status, send_status
        self.send_body, self.boom = send_body or {"id": "m1"}, boom

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.boom is not None and str(request.url) == self.boom[0]:
            raise self.boom[1]
        if str(request.url) == TOKEN_URL:
            body = {"access_token": "fake-access-token", "expires_in": 3599} if self.token_status < 400 \
                else {"error": "invalid_grant", "error_description": f"bad {REFRESH}"}
            return httpx.Response(self.token_status, json=body)
        assert str(request.url) == SEND_URL
        return httpx.Response(self.send_status, json=self.send_body)

    def mailer(self, sender="dialo@example.test") -> GmailMailer:
        config = MailConfig(sender=sender, transport="gmail", gmail=GmailCredentials(REFRESH, CLIENT, SECRET))
        return GmailMailer(config, httpx.Client(transport=httpx.MockTransport(self)))


def test_each_send_exchanges_the_refresh_token_then_posts_the_message():
    google = Google()
    mailer = google.mailer()
    mailer.send(MAIL, ["sam@example.test"])
    mailer.send(MAIL, ["sam@example.test"])
    token, send, token_again, _ = google.requests
    form = {k: v[0] for k, v in parse_qs(token.content.decode()).items()}
    assert form == {"grant_type": "refresh_token", "refresh_token": REFRESH, "client_id": CLIENT,
                    "client_secret": SECRET}
    assert send.headers["authorization"] == "Bearer fake-access-token"
    raw = json.loads(send.content)["raw"]
    assert "=" not in raw.rstrip("=") and "+" not in raw and "/" not in raw       # base64url
    message = parse(base64.urlsafe_b64decode(raw))
    assert message["Subject"] == "Your code" and message["To"] == "sam@example.test"
    assert str(token_again.url) == TOKEN_URL                                          # a fresh token every send


def test_a_refused_token_exchange_says_so_without_leaking_anything():
    google = Google(token_status=400)
    with pytest.raises(MailError) as caught:
        google.mailer().send(MAIL, ["sam@example.test"])
    shown = str(caught.value)
    assert "400" in shown and "invalid_grant" in shown
    assert REFRESH not in shown and SECRET not in shown and len(google.requests) == 1


def test_a_refused_send_names_the_reason_not_the_response_text():
    google = Google(send_status=403, send_body={"error": {"code": 403, "status": "PERMISSION_DENIED",
                                                          "message": "echo of hello there"}})
    with pytest.raises(MailError) as caught:
        google.mailer().send(MAIL, ["sam@example.test"])
    assert "403" in str(caught.value) and "PERMISSION_DENIED" in str(caught.value)
    assert "hello there" not in str(caught.value) and not isinstance(caught.value, MailUncertain)


def test_a_timeout_after_handing_over_the_message_is_uncertain_but_one_before_it_is_not():
    after = Google(boom=(SEND_URL, httpx.ReadTimeout("slow")))
    with pytest.raises(MailUncertain, match="may or may not"):
        after.mailer().send(MAIL, ["sam@example.test"])
    before = Google(boom=(TOKEN_URL, httpx.ConnectTimeout("slow")))
    with pytest.raises(MailError, match="Google sign-in") as caught:
        before.mailer().send(MAIL, ["sam@example.test"])
    assert not isinstance(caught.value, MailUncertain)
    refused = Google(boom=(SEND_URL, httpx.ConnectError("down")))
    with pytest.raises(MailError, match="Can't reach Gmail"):
        refused.mailer().send(MAIL, ["sam@example.test"])


def test_a_token_answer_without_an_access_token_is_an_error():
    broken = Google()
    broken.token_status = 200
    mailer = broken.mailer()
    mailer._client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"nope": 1})))
    with pytest.raises(MailError, match="no access token"):
        mailer.send(MAIL, ["sam@example.test"])


@pytest.mark.parametrize("to", [[], ["not an address"], ["a@example.test\r\nBcc: b@example.test"],
                                [f"u{n}@example.test" for n in range(51)]])
def test_unusable_recipients_are_refused_before_any_call(to):
    google = Google()
    with pytest.raises(MailError, match="recipients"):
        google.mailer().send(MAIL, to)
    assert google.requests == []


def test_an_unset_up_mailer_refuses_to_send():
    google = Google()
    mailer = GmailMailer(MailConfig(transport="gmail"), httpx.Client(transport=httpx.MockTransport(google)))
    with pytest.raises(MailError, match="isn't set up"):
        mailer.send(MAIL, ["sam@example.test"])
    assert google.requests == []


# ---- the sender name and Reply-To (both transports) -------------------------------------------------------
def test_the_sender_name_defaults_to_the_company_and_cannot_carry_line_breaks():
    assert load_mail_config(GMAIL_ENV).sender_name == "Dialo by Atlas Systems"
    custom = load_mail_config({**GMAIL_ENV, "DIALO_MAIL_SENDER_NAME": "Dialo Team\r\nBcc: x@example.test"})
    assert "\n" not in custom.sender_name and "\r" not in custom.sender_name and custom.sender_name.startswith("Dialo Team")
    assert load_mail_config({**GMAIL_ENV, "DIALO_MAIL_SENDER_NAME": "  "}).sender_name == "Dialo by Atlas Systems"


def test_reply_to_exists_only_when_configured_and_valid():
    assert load_mail_config(GMAIL_ENV).reply_to == ""
    assert load_mail_config({**GMAIL_ENV, "DIALO_MAIL_REPLY_TO": "help@example.test"}).reply_to == "help@example.test"
    assert load_mail_config({**GMAIL_ENV, "DIALO_MAIL_REPLY_TO": "nonsense"}).reply_to == ""


def test_gmail_messages_show_the_company_name_and_add_reply_to_only_when_asked():
    plain = parse(build_message(MAIL, ["sam@example.test"], "dialo@example.test", "Dialo by Atlas Systems"))
    assert plain["From"].addresses[0].display_name == "Dialo by Atlas Systems" and plain["Reply-To"] is None
    replying = parse(build_message(MAIL, ["sam@example.test"], "dialo@example.test", "Dialo by Atlas Systems",
                                   "help@example.test"))
    assert replying["Reply-To"].addresses[0].addr_spec == "help@example.test"
    named = Email("t", "k", (), "s", "<p>x</p>", "x", from_name="Asha via Dialo")
    assert parse(build_message(named, ["sam@example.test"], "dialo@example.test", "Dialo by Atlas Systems"))[
        "From"].addresses[0].display_name == "Asha via Dialo"


def test_graph_messages_carry_the_same_name_and_reply_to():
    sent = []

    def graph(request: httpx.Request) -> httpx.Response:
        if "oauth2" in str(request.url):
            return httpx.Response(200, json={"access_token": "fake", "expires_in": 3600})
        sent.append(json.loads(request.content)["message"])
        return httpx.Response(202)

    tenant = "11111111-2222-3333-4444-555555555555"
    base = dict(tenant_id=tenant, client_id="app", client_secret="s", sender="dialo@example.test")
    for extra, replies in (({}, None), ({"reply_to": "help@example.test"}, [{"emailAddress": {"address": "help@example.test"}}])):
        mailer = GraphMailer(MailConfig(**base, **extra), httpx.Client(transport=httpx.MockTransport(graph)))
        mailer.send(MAIL, ["sam@example.test"])
        assert sent[-1]["from"]["emailAddress"] == {"address": "dialo@example.test", "name": "Dialo by Atlas Systems"}
        assert sent[-1].get("replyTo") == replies
