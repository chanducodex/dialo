"""Every place Dialo sends an email goes through the chosen transport (DIALO_MAIL_TRANSPORT=gmail).

Each test drives one real sender path (sign-in code, invitation, password reset, open sign-up, a recap or weekly
test email, a mention, a routine result) with Gmail chosen, and proves the message reached Gmail's send endpoint and
never Microsoft. All HTTP goes to a mock transport: no network, made-up credentials.
"""
import base64
import json
import threading
from email import message_from_bytes, policy
from types import SimpleNamespace

import httpx
import pytest

from dialo_intel.email_log import EmailLog
from dialo_intel.gmail_mailer import SEND_URL, TOKEN_URL
from dialo_intel.web_notifications import MentionMailer
from dialo_intel.web_routines import mail_delivery
from tests.fakes import ORIGIN, World
from tests.test_routines import spec

ADMIN, SAM, NEW = "admin@example.test", "sam@example.test", "new@example.test"
PASSWORD = "plum-orbit-ladder-7"


class Google:
    """Google's two endpoints; anything else (such as Microsoft) fails the test."""

    def __init__(self):
        self.requests = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        assert url in (TOKEN_URL, SEND_URL), f"unexpected call to {url}"
        if url == TOKEN_URL:
            return httpx.Response(200, json={"access_token": "fake-access-token", "expires_in": 3599})
        return httpx.Response(200, json={"id": "m1"})

    @property
    def sent(self) -> list:
        """The messages handed to Gmail's send endpoint, parsed."""
        out = []
        for request in self.requests:
            if str(request.url) == SEND_URL:
                assert request.headers["authorization"] == "Bearer fake-access-token"
                out.append(message_from_bytes(base64.urlsafe_b64decode(json.loads(request.content)["raw"]),
                                              policy=policy.default))
        return out


@pytest.fixture
def gmail(monkeypatch):
    for name in ("DIALO_GRAPH_TENANT_ID", "DIALO_GRAPH_CLIENT_ID", "DIALO_GRAPH_CLIENT_SECRET", "DIALO_GRAPH_ENV_FILE",
                 "DIALO_GMAIL_TOKEN_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DIALO_MAIL_TRANSPORT", "gmail")
    monkeypatch.setenv("DIALO_GMAIL_TOKEN_JSON", json.dumps({"refresh_token": "fake-r", "client_id": "fake-c",
                                                             "client_secret": "fake-s"}))
    monkeypatch.setenv("DIALO_MAIL_SENDER", "dialo@example.test")
    google, real = Google(), httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(google), **kw))
    return google


def make_world(tmp_path, **settings):
    """Built after the environment is set: the Emails routes read the mail setup when the app is built."""
    w = World(tmp_path, allow_registrations=settings.pop("allow_registrations", False), **settings)
    w.accounts.first_admin(ADMIN, PASSWORD, w.code())
    return w


def only(google, to):
    (message,) = google.sent
    assert message["To"] == to and message["From"].addresses[0].addr_spec == "dialo@example.test"
    return message


def test_the_sign_in_code_goes_through_gmail(gmail, tmp_path):
    w = make_world(tmp_path)
    w.add_person(SAM)
    response = w.client().post("/login/code/send", data={"email": SAM}, headers=ORIGIN, follow_redirects=False)
    assert response.status_code == 303
    message = only(gmail, SAM)
    assert message["Subject"].endswith("is your Dialo sign-in code")


def test_invitations_and_password_resets_go_through_gmail(gmail, tmp_path):
    w = make_world(tmp_path)
    admin = w.client(ADMIN)
    admin.post("/admin/users/invite", data={"email": NEW, "role": "member"}, headers=ORIGIN)
    invite = only(gmail, NEW)
    assert invite["Subject"] == "Set your Dialo password"
    assert "/set-password?token=" in invite.get_body(("plain",)).get_content()
    gmail.requests.clear()
    new = w.accounts.users.by_email(NEW)
    admin.post(f"/admin/users/{new.id}/password-link", headers=ORIGIN)
    assert only(gmail, NEW)["Subject"] == "Reset your Dialo password"


def test_the_open_sign_up_link_goes_through_gmail(gmail, tmp_path):
    w = make_world(tmp_path, allow_registrations=True)
    w.client().post("/login", data={"email": NEW, "password": ""}, headers=ORIGIN)
    message = only(gmail, NEW)
    assert "asked to join Dialo" in message.get_body(("plain",)).get_content()


def test_recap_and_weekly_test_emails_go_through_gmail(gmail, tmp_path):
    w = make_world(tmp_path)
    w.service.analyze(w.operator_engine, 6)
    admin = w.client(ADMIN)
    admin.post("/emails/test", data={"kind": "recap", "ref": "6"}, headers=ORIGIN)
    assert only(gmail, ADMIN)["Subject"].startswith("Meeting Notes for")
    gmail.requests.clear()
    admin.post("/emails/test", data={"kind": "weekly", "ref": "rep"}, headers=ORIGIN)
    assert only(gmail, ADMIN)["Subject"].startswith("Your week in Dialo")


def test_mention_emails_go_through_gmail(gmail, tmp_path):
    w = make_world(tmp_path)
    sam = w.add_person(SAM)
    admin = w.accounts.users.by_email(ADMIN)
    mailer = MentionMailer(w.service, w.accounts, w.settings)
    comment = SimpleNamespace(id=7, at_seconds=61, body="please look", mentions=[sam.id])
    mailer.send_later(sam, admin, "Pricing call", comment, "/meetings/6#comments")
    for thread in threading.enumerate():
        if thread.name == "dialo-mention-email":
            thread.join(timeout=10)
    message = only(gmail, SAM)
    assert "mentioned you" in message["Subject"]


def test_routine_results_go_through_gmail(gmail, tmp_path):
    w = make_world(tmp_path)
    deliver = mail_delivery(w.settings, email_log=EmailLog(tmp_path / "mail.db"))
    assert deliver is not None
    routine = SimpleNamespace(id=1, spec=spec(email=True))
    run = SimpleNamespace(id=1, answer={"answer": "Two deals are at risk.", "citations": []})
    assert deliver(w.accounts.users.by_email(ADMIN), routine, run)
    assert only(gmail, ADMIN)["Subject"] == "Dialo: Risks"


def test_nothing_is_sent_when_gmail_is_chosen_but_not_set_up(gmail, tmp_path, monkeypatch):
    monkeypatch.delenv("DIALO_GMAIL_TOKEN_JSON")
    w = make_world(tmp_path)
    w.add_person(SAM)
    answer = w.client().post("/login/code/send", data={"email": SAM}, headers=ORIGIN)
    assert answer.status_code == 503 and "Email is not set up yet" in answer.text and gmail.requests == []
    assert mail_delivery(w.settings) is None
