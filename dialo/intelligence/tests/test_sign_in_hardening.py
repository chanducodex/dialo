"""Sign-in hardening: emailed codes have a daily guess cap that a new code doesn't reset, and work only in the
browser that asked for them; other people's wrong passwords slow an email down but never refuse the right
password; an account locked again and again reaches the admins."""
import re
from datetime import datetime, timedelta, timezone
from html import unescape

import pytest
from fastapi.testclient import TestClient

from dialo_intel import web_auth, web_login_code
from dialo_intel.account_emails import code_email
from dialo_intel.accounts import SignInError
from dialo_intel.login_codes import DAILY_FAILURES, MAX_TRIES, CodeStore
from dialo_intel.notifications_store import NotificationStore
from dialo_intel.passwords import LOCK_AFTER, MAX_DELAY_S, PasswordStore
from tests.fakes import ORIGIN, World

ADMIN, SAM = "admin@example.test", "sam@example.test"
PASSWORD = "plum-orbit-ladder-7"
WRONG = "not-the-password-9"


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path, allow_registrations=False)
    w.accounts.first_admin(ADMIN, PASSWORD, w.code())
    w.add_person(SAM)
    w.give_password(SAM)
    w.sent, w.paused = [], []

    async def pause(seconds):
        w.paused.append(seconds)

    monkeypatch.setattr(web_auth, "mail_ready", lambda: True)
    monkeypatch.setattr(web_auth, "PAUSE", pause)
    monkeypatch.setattr(web_login_code, "send_code_email",
                        lambda settings, address, code: w.sent.append((address, code)) or True)
    return w


def browser_at(world, address):
    return TestClient(world.app, base_url="http://127.0.0.1:3220", client=(address, 50000))


def ask(browser, email=SAM):
    return browser.post("/login/code/send", data={"email": email}, headers=ORIGIN, follow_redirects=False)


def enter(browser, email, code):
    return browser.post("/login/code", data={"email": email, "code": code}, headers=ORIGIN, follow_redirects=False)


def wrong(code):
    return f"{(int(code) + 1) % 10 ** 6:06d}"


def sign_in(browser, password=PASSWORD, email=SAM):
    return browser.post("/login", data={"email": email, "password": password}, headers=ORIGIN, follow_redirects=False)


# ---- emailed codes: a daily cap, and the browser that asked ---------------------------------------------------
def test_a_new_code_does_not_reset_the_days_wrong_guesses(tmp_path):
    store, guesses = CodeStore(tmp_path / "c.db"), 0
    while guesses < DAILY_FAILURES:
        code = store.issue(1, browser="b")
        for _ in range(min(MAX_TRIES, DAILY_FAILURES - guesses)):
            assert not store.redeem(1, wrong(code), browser="b")
            guesses += 1
    code = store.issue(1, browser="b")
    assert not store.redeem(1, code, browser="b")                 # the right code: the day's guesses are spent
    assert store.capped(1) and not store.capped(2)
    later = datetime.now(timezone.utc) + timedelta(hours=25)
    fresh = store.issue(1, now=later, browser="b")
    assert store.redeem(1, fresh, now=later, browser="b")           # a day later it works again


def test_tries_from_a_browser_that_never_asked_are_not_guesses(tmp_path):
    store = CodeStore(tmp_path / "c.db")
    code = store.issue(1, browser="asker")
    for _ in range(DAILY_FAILURES + 2):
        assert not store.redeem(1, code, browser="someone-else")
    assert not store.capped(1) and store.redeem(1, code, browser="asker")


def test_a_code_works_only_in_the_browser_that_asked_for_it(world):
    asker, other = world.client(), world.client()
    asked = ask(asker)
    assert any("httponly" in c.lower() and "path=/login" in c.lower() for c in asked.headers.get_list("set-cookie"))
    (_, code), = world.sent
    refused = enter(other, SAM, code)
    assert refused.status_code == 400 and "incorrect or has expired" in unescape(refused.text)
    assert world.settings.session_cookie not in refused.headers.get("set-cookie", "")
    assert enter(asker, SAM, code).status_code == 303          # the other browser's try didn't use it up


def test_people_are_told_the_code_works_only_in_the_browser_that_asked(world):
    browser = world.client()
    page = " ".join(unescape(browser.get(ask(browser).headers["location"]).text).split())
    assert "It works once, in this browser" in page
    assert "browser where you asked for it" in code_email(SAM, "123456", "https://dialo.example.test").text


def test_once_the_days_guesses_are_spent_no_code_is_sent_until_an_admin_link_resets_it(world):
    browser, sam = world.client(), world.accounts.users.by_email(SAM)
    while not world.accounts.codes.capped(sam.id):
        ask(browser)
        for _ in range(MAX_TRIES):
            if not world.accounts.codes.capped(sam.id):
                enter(browser, SAM, wrong(world.sent[-1][1]))
    world.sent.clear()
    again = ask(world.client())
    unknown = ask(world.client(), "nobody@example.test")
    assert (again.status_code, again.headers["location"]) == (unknown.status_code, unknown.headers["location"])
    assert world.sent == []                                     # no more codes to the victim's inbox today
    _target, token = world.accounts.password_link(world.accounts.users.by_email(ADMIN), sam.id)
    world.accounts.set_password_with_link(token, "a-brand-new-passphrase-4")
    assert not world.accounts.codes.capped(sam.id)


def test_wrong_codes_count_as_sign_in_failures_for_the_email(world):
    for _ in range(3):
        with pytest.raises(SignInError):
            world.accounts.sign_in_with_code(SAM, "000000")
    assert world.accounts.passwords.recent_failures(SAM) == 3


# ---- passwords: slowed, never refused for other people's failures -----------------------------------------------
def test_failures_slow_an_email_down_more_and_more(tmp_path):
    store, delays = PasswordStore(tmp_path / "p.db"), []
    for _ in range(LOCK_AFTER + 4):
        store.failed(SAM)
        delays.append(store.delay_s(SAM))
    assert delays[:LOCK_AFTER - 1] == [0] * (LOCK_AFTER - 1)
    assert 0 < delays[LOCK_AFTER - 1] < delays[LOCK_AFTER] < delays[LOCK_AFTER + 1] and max(delays) <= MAX_DELAY_S
    assert store.delay_s("ana@example.test") == 0


def test_the_right_password_still_signs_in_after_many_failures(world):
    for _ in range(LOCK_AFTER + 2):
        with pytest.raises(SignInError):
            world.accounts.sign_in_password(SAM, WRONG)
    user, token = world.accounts.sign_in_password(SAM, PASSWORD)
    assert user.email == SAM and world.accounts.user_for_session(token).id == user.id


def test_failures_from_one_address_do_not_block_the_right_password_from_another(world):
    attacker = browser_at(world, "198.51.100.7")
    codes = [sign_in(attacker, WRONG).status_code for _ in range(LOCK_AFTER + 2)]
    assert set(codes[:LOCK_AFTER]) == {400} and codes[-1] == 429      # that address is stopped for this email
    assert sign_in(browser_at(world, "203.0.113.9")).status_code == 303
    assert world.paused and world.paused[-1] > 0                       # the right password waited, then got in


def test_failures_for_one_email_do_not_slow_another(world):
    attacker = browser_at(world, "198.51.100.7")
    for _ in range(LOCK_AFTER):
        sign_in(attacker, WRONG)
    world.paused.clear()
    assert sign_in(browser_at(world, "203.0.113.9"), email=ADMIN).status_code == 303
    assert world.paused == []


def test_a_valid_code_signs_in_while_the_password_is_slowed(world):
    for _ in range(LOCK_AFTER + 2):
        sign_in(browser_at(world, "198.51.100.7"), WRONG)
    browser = browser_at(world, "203.0.113.9")
    ask(browser)
    assert enter(browser, SAM, world.sent[-1][1]).status_code == 303


# ---- admins hear about an account locked again and again --------------------------------------------------------
def lock(world, email=SAM):
    for _ in range(LOCK_AFTER):
        with pytest.raises(SignInError):
            world.accounts.sign_in_password(email, WRONG)


def test_admins_are_told_once_when_an_account_is_locked_again(world):
    alerts = NotificationStore(world.settings.data_dir / "dialo.db")
    admin, sam = world.accounts.users.by_email(ADMIN), world.accounts.users.by_email(SAM)
    lock(world)
    assert alerts.recent(admin.id) == []                          # once can be a typo streak
    world.accounts.sign_in_password(SAM, PASSWORD)                # the real person gets in; then it starts again
    lock(world)
    told = alerts.recent(admin.id)
    assert len(told) == 1 and SAM in told[0].text and told[0].kind == "security"
    assert alerts.recent(sam.id) == []                            # only admins
    assert any(a["action"] == "sign-in locked repeatedly" for a in world.accounts.users.audit(50))
    world.accounts.sign_in_password(SAM, PASSWORD)
    lock(world)
    assert len(alerts.recent(admin.id)) == 1                      # at most one notice a day per account
    assert not re.search(r"\b\d{6}\b", told[0].text) and WRONG not in told[0].text


def test_admins_are_told_when_wrong_passwords_keep_coming_without_a_break(world):
    alerts = NotificationStore(world.settings.data_dir / "dialo.db")
    admin = world.accounts.users.by_email(ADMIN)
    lock(world)
    assert alerts.recent(admin.id) == []
    lock(world)                                                   # still locked: the guessing never stopped
    assert len(alerts.recent(admin.id)) == 1 and SAM in alerts.recent(admin.id)[0].text
