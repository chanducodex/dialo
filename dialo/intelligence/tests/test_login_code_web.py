"""Sign in with an emailed one-time code, in the browser: the flow, no account enumeration, limits, mail not set up."""
import base64
import json
import re
from html import unescape
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from dialo_intel import web_auth, web_login_code
from dialo_intel.gmail_mailer import SEND_URL, TOKEN_URL, GmailMailer
from tests.fakes import ORIGIN, World

ADMIN, SAM, OFF = "admin@example.test", "sam@example.test", "off@example.test"
PASSWORD = "plum-orbit-ladder-7"
SIX = re.compile(r"\b\d{6}\b")


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path, allow_registrations=False)
    w.accounts.first_admin(ADMIN, PASSWORD, w.code())
    w.add_person(SAM)
    w.sent = []
    monkeypatch.setattr(web_auth, "mail_ready", lambda: True)
    monkeypatch.setattr(web_login_code, "send_code_email",
                        lambda settings, address, code: w.sent.append((address, code)) or True)
    return w


def ask(browser, email=SAM, **extra):
    return browser.post("/login/code/send", data={"email": email, **extra}, headers=ORIGIN, follow_redirects=False)


def enter(browser, email, code, **extra):
    return browser.post("/login/code", data={"email": email, "code": code, **extra}, headers=ORIGIN,
                        follow_redirects=False)


def wrong(code):
    return f"{(int(code) + 1) % 10 ** 6:06d}"


def words(response):
    return unescape(re.sub(r"<[^>]+>", " ", response.text))


# ---- the sign-in page --------------------------------------------------------------------------------
def test_the_sign_in_page_offers_a_code_form_that_works_without_scripts(world):
    page = world.client().get("/login").text
    assert 'action="/login/code/send"' in page and "Email me a code" in page
    assert '<label class="sr-only" for="code-email">' in page and 'autocomplete="email"' in page
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", page) and " onclick=" not in page


def test_the_sign_in_page_says_when_email_is_not_set_up(world, monkeypatch):
    monkeypatch.setattr(web_auth, "mail_ready", lambda: False)
    page = world.client().get("/login").text
    assert "Email is not set up yet" in page and 'action="/login/code/send"' not in page


def test_the_first_sign_in_has_no_code_option(tmp_path, monkeypatch):
    monkeypatch.setattr(web_auth, "mail_ready", lambda: True)
    empty = World(tmp_path)
    assert "/login/code/send" not in empty.client().get("/login").text
    assert ask(empty.client()).status_code == 400


# ---- asking for a code ---------------------------------------------------------------------------------
def test_asking_emails_a_code_and_shows_the_entry_page(world):
    browser = world.client()
    response = ask(browser)
    assert response.status_code == 303 and urlparse(response.headers["location"]).path == "/login/code"
    (address, code), = world.sent
    assert address == SAM and SIX.fullmatch(code)
    page = browser.get(response.headers["location"])
    text = words(page)
    assert "a 6-digit code is on its way" in text and code not in page.text and "Enter your sign-in code" in text
    assert f'value="{SAM}"' in page.text                                    # filled in for the person
    assert 'autocomplete="one-time-code"' in page.text and 'inputmode="numeric"' in page.text
    assert '<label class="sr-only" for="code-value">' in page.text and "<form method=\"post\" action=\"/login/code\"" in page.text


def test_asking_gives_the_same_answer_whether_or_not_there_is_an_account(world):
    world.add_person(OFF)
    world.accounts.set_active(world.accounts.users.by_email(ADMIN), world.accounts.users.by_email(OFF).id, False)
    answers = {email: ask(world.client(), email) for email in (SAM, "nobody@example.test", OFF)}
    assert len({(r.status_code, r.headers["location"]) for r in answers.values()}) == 1
    pages = {email: words(world.client().get(r.headers["location"])) for email, r in answers.items()}
    assert len({re.sub(re.escape(email), "EMAIL", text) for email, text in pages.items()}) == 1
    assert [address for address, _ in world.sent] == [SAM]                    # only the real, active person
    assert world.accounts.users.by_email("nobody@example.test") is None      # and nobody is created


def test_the_email_is_sent_after_the_answer_and_a_failed_send_changes_nothing(world, monkeypatch):
    monkeypatch.setattr(web_login_code, "send_code_email", lambda *args: False)
    failed, unknown = ask(world.client()), ask(world.client(), "nobody@example.test")
    assert (failed.status_code, failed.headers["location"]) == (unknown.status_code, unknown.headers["location"])


def test_a_bad_address_is_refused_and_next_survives(world):
    assert ask(world.client(), "nonsense").status_code == 400
    kept = ask(world.client(), next="/digest")
    assert parse_qs(urlparse(kept.headers["location"]).query)["next"] == ["/digest"]
    evil = ask(world.client(), next="//evil.example")
    assert parse_qs(urlparse(evil.headers["location"]).query)["next"] == ["/home"]


def test_the_page_banner_is_signed_so_it_cannot_be_forged(world):
    forged = world.client().get("/login/code?message=Welcome+to+evil.example&sig=0123")
    assert "evil.example" not in forged.text


def test_posts_from_other_sites_are_refused(world):
    elsewhere = {"origin": "https://evil.example"}
    assert world.client().post("/login/code/send", data={"email": SAM}, headers=elsewhere).status_code == 403
    assert world.client().post("/login/code", data={"email": SAM, "code": "123456"}).status_code == 403
    assert world.sent == []


def test_when_email_is_not_set_up_it_says_so_and_sends_and_stores_nothing(world, monkeypatch):
    monkeypatch.setattr(web_auth, "mail_ready", lambda: False)
    response = ask(world.client())
    assert response.status_code == 503 and "Email is not set up yet" in unescape(response.text)
    assert "on its way" not in response.text and world.sent == []
    assert not world.accounts.codes.active(world.accounts.users.by_email(SAM).id)
    assert world.client().get("/login/code").status_code == 503


def test_asking_is_limited_per_email_and_per_address(world):
    browser = world.client()
    codes = [ask(browser).status_code for _ in range(web_login_code.ASKS_PER_EMAIL + 1)]
    assert codes[:-1] == [303] * web_login_code.ASKS_PER_EMAIL and codes[-1] == 429
    assert ask(browser, "other@example.test").status_code == 303                # another email is not held up
    many = [ask(browser, f"x{n}@example.test").status_code for n in range(web_login_code.ASKS_PER_ADDRESS)]
    assert many[-1] == 429                                                    # the address has spent its own allowance


def test_unknown_addresses_use_up_the_allowance_like_real_ones(world):
    browser = world.client()
    codes = [ask(browser, "nobody@example.test").status_code for _ in range(web_login_code.ASKS_PER_EMAIL + 1)]
    assert codes[-1] == 429


# ---- entering it -------------------------------------------------------------------------------------------
def test_the_right_code_signs_in_once_like_a_password_does(world):
    browser = world.client()
    ask(browser, next="/digest")
    (_, code), = world.sent
    response = enter(browser, SAM, f" {code[:3]} {code[3:]} ", next="/digest")
    cookie = response.headers["set-cookie"].lower()
    assert response.status_code == 303 and response.headers["location"] == "/digest"
    assert "httponly" in cookie and "samesite=lax" in cookie and "max-age=604800" in cookie
    assert browser.get("/", follow_redirects=False).status_code == 200
    assert "sign-in" not in browser.get("/home").url.path
    again = enter(world.client(), SAM, code)
    assert again.status_code == 400 and "incorrect or has expired" in unescape(again.text)


def test_wrong_codes_say_the_same_thing_for_everyone(world):
    ask(world.client())
    (_, code), = world.sent
    refused = [enter(world.client(), email, typed) for email, typed in
               [(SAM, wrong(code)), ("nobody@example.test", code), (SAM, "abc"), (SAM, "")]]
    assert {r.status_code for r in refused} == {400}
    assert len({re.sub(r'value="[^"]*"', "", r.text) for r in refused}) == 1
    assert all("incorrect or has expired" in unescape(r.text) for r in refused)
    assert all("set-cookie" not in r.headers or world.settings.session_cookie not in r.headers["set-cookie"] for r in refused)


def test_five_wrong_tries_use_the_code_up(world):
    browser = world.client()
    ask(browser)
    (_, code), = world.sent
    for _ in range(5):
        assert enter(browser, SAM, wrong(code)).status_code == 400
    assert enter(browser, SAM, code).status_code == 400
    ask(browser)                                                            # a new code works
    assert enter(browser, SAM, world.sent[-1][1]).status_code == 303


def test_a_newer_code_replaces_the_older_one(world):
    browser = world.client()
    ask(browser)
    ask(browser)
    old, new = world.sent[0][1], world.sent[1][1]
    if old != new:
        assert enter(browser, SAM, old).status_code == 400
    assert enter(browser, SAM, new).status_code == 303


def test_wrong_codes_count_against_the_sign_in_failure_limits(world):
    browser = world.client()
    codes = [enter(browser, SAM, "000000").status_code for _ in range(web_auth.FAILED_PER_EMAIL + 1)]
    assert codes[-1] == 429 and set(codes[:-1]) == {400}


def test_a_person_who_was_turned_off_after_asking_cannot_sign_in(world):
    browser = world.client()
    ask(browser)
    (_, code), = world.sent
    sam = world.accounts.users.by_email(SAM)
    world.accounts.set_active(world.accounts.users.by_email(ADMIN), sam.id, False)
    assert enter(browser, SAM, code).status_code == 400


def test_the_entry_page_works_without_the_remembered_email(world):
    page = world.client().get("/login/code")
    assert page.status_code == 200 and 'value=""' in page.text and "autofocus" in page.text


def test_signed_in_people_are_sent_on(world):
    browser = world.client(SAM)
    assert browser.get("/login/code?next=/digest", follow_redirects=False).headers["location"] == "/digest"


def test_codes_never_reach_the_logs(world, caplog):
    import logging
    with caplog.at_level(logging.DEBUG):
        browser = world.client()
        ask(browser)
        (_, code), = world.sent
        enter(browser, SAM, wrong(code))
        enter(browser, SAM, code)
    assert code not in caplog.text


# ---- all the way through Gmail (a mock transport, made-up credentials) --------------------------------------
def test_a_code_goes_out_through_the_gmail_transport_and_signs_in(tmp_path, monkeypatch):
    from dialo_intel import login_code_email
    w = World(tmp_path, allow_registrations=False)
    w.accounts.first_admin(ADMIN, PASSWORD, w.code())
    w.add_person(SAM)
    for name in ("DIALO_GRAPH_TENANT_ID", "DIALO_GRAPH_CLIENT_ID", "DIALO_GRAPH_CLIENT_SECRET", "DIALO_GRAPH_ENV_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DIALO_MAIL_TRANSPORT", "gmail")
    monkeypatch.setenv("DIALO_GMAIL_TOKEN_JSON", json.dumps({"refresh_token": "fake-r", "client_id": "fake-c",
                                                             "client_secret": "fake-s"}))
    monkeypatch.setenv("DIALO_MAIL_SENDER", "dialo@example.test")
    calls = []

    def google(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if str(request.url) == TOKEN_URL:
            return httpx.Response(200, json={"access_token": "fake-access", "expires_in": 3599})
        assert str(request.url) == SEND_URL
        return httpx.Response(200, json={"id": "m1"})

    monkeypatch.setattr(login_code_email, "make_mailer",
                        lambda config: GmailMailer(config, httpx.Client(transport=httpx.MockTransport(google))))
    browser = w.client()
    assert 'action="/login/code/send"' in browser.get("/login").text
    assert ask(browser).status_code == 303
    assert [str(c.url) for c in calls] == [TOKEN_URL, SEND_URL]
    from email import message_from_bytes, policy
    raw = base64.urlsafe_b64decode(json.loads(calls[1].content)["raw"])
    message = message_from_bytes(raw, policy=policy.default)
    text = message.get_body(("plain",)).get_content()
    code = SIX.search(message["Subject"]).group()
    assert message["To"] == SAM and message["From"].addresses[0].display_name == "Dialo by Atlas Systems" and f"{code[:3]} {code[3:]}" in text
    assert enter(browser, SAM, code).status_code == 303
    assert enter(w.client(), "nobody@example.test", code).status_code == 400


# ---- company domains only ---------------------------------------------------------------------------------
COMPANY = "atlassystems.test"


@pytest.fixture
def company(tmp_path, monkeypatch):
    """Dialo limited to one company domain; some accounts exist outside it (an address changed, or made before)."""
    w = World(tmp_path, allow_registrations=False, allowed_email_domains=(COMPANY,))
    w.accounts.first_admin(f"admin@{COMPANY}", PASSWORD, w.code())
    w.add_person(f"jo@{COMPANY}")
    w.sent = []
    monkeypatch.setattr(web_auth, "mail_ready", lambda: True)
    monkeypatch.setattr(web_login_code, "send_code_email",
                        lambda settings, address, code: w.sent.append((address, code)) or True)
    return w


OFF_LIST = ["jo@atlassystems.test.evil.test", "jo@evilatlassystems.test", "jo@sub.atlassystems.test",
            "jo@atlassystems.test.", "atlassystems.test@evil.test", "jo@other.test"]


def have_accounts_outside_the_list(world):
    for number, address in enumerate(OFF_LIST):
        world.accounts.users.add(address, None, "member", 900 + number)


def test_an_on_list_person_gets_a_code_whatever_the_case(company):
    assert ask(company.client(), f"Jo@AtlasSystems.TEST").status_code == 303
    browser = company.client()                                   # a code works in the browser that asked for it
    assert ask(browser, f"  jo@{COMPANY}  ").status_code == 303
    assert [address for address, _ in company.sent] == [f"jo@{COMPANY}"] * 2
    assert enter(browser, f"JO@{COMPANY}", company.sent[-1][1]).status_code == 303


@pytest.mark.parametrize("address", OFF_LIST)
def test_off_list_addresses_get_the_same_answer_and_no_email(company, address):
    have_accounts_outside_the_list(company)
    on_list = ask(company.client(), f"jo@{COMPANY}")
    company.sent.clear()
    off_list = ask(company.client(), address)
    assert (off_list.status_code, off_list.headers["location"]) == (on_list.status_code, on_list.headers["location"])
    assert company.sent == []
    assert not company.accounts.codes.active(company.accounts.users.by_email(address).id)


def test_a_code_made_before_the_list_cannot_be_used_off_it(company):
    have_accounts_outside_the_list(company)
    outsider = company.accounts.users.by_email("jo@other.test")
    code = company.accounts.codes.issue(outsider.id)
    refused = enter(company.client(), "jo@other.test", code)
    assert refused.status_code == 400 and "incorrect or has expired" in unescape(refused.text)


def test_with_no_list_any_existing_person_can_ask(world):
    assert world.accounts.settings.allowed_email_domains == ()
    world.accounts.users.add("jo@elsewhere.test", None, "member", 950)
    assert ask(world.client(), "jo@elsewhere.test").status_code == 303 and world.sent[-1][0] == "jo@elsewhere.test"


def test_the_email_logo_opens_without_signing_in(world):
    logo = world.client().get("/static/email/dialo-mark-white.png")
    assert logo.status_code == 200 and logo.headers["content-type"] == "image/png" and logo.content[:4] == b"\x89PNG"
