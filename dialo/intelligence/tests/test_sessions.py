"""Sessions: the list on Profile, signing out every other session, the idle timeout, and Change password ending
the session after too many wrong current passwords."""
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from html import unescape
from urllib.parse import parse_qs, urlparse

import pytest

from dialo_intel.account_auth import CHANGE_HELD, CHANGE_TRIES, SIGNED_OUT_FOR_GUESSING
from dialo_intel.accounts import SignInError
from dialo_intel.account_sessions import idle_words
from dialo_intel.users import UserStore
from tests.fakes import ORIGIN, World

ADMIN, SAM = "admin@example.test", "sam@example.test"
WRONG, NEW = "not-the-password-9", "a-brand-new-passphrase-4"


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, allow_registrations=False)
    w.client(ADMIN)
    return w


def banner(response):
    query = parse_qs(urlparse(response.headers["location"]).query)
    return (query.get("message") or query.get("error") or [""])[0]


def change(browser, current):
    return browser.post("/account/password", data={"current": current, "password": NEW, "confirm": NEW},
                        headers=ORIGIN, follow_redirects=False)


def signed_in(browser):
    return browser.get("/home", follow_redirects=False).status_code == 200


# ---- Change password: wrong current passwords are limited -----------------------------------------------------
def test_wrong_current_passwords_end_the_session_on_the_fifth_try(world):
    browser = world.client(SAM)
    for _ in range(CHANGE_TRIES - 1):
        refused = change(browser, WRONG)
        assert "incorrect" in banner(refused) and signed_in(browser)
    last = change(browser, WRONG)
    assert urlparse(last.headers["location"]).path == "/login" and "Sign in again" in banner(last)
    assert world.settings.session_cookie in last.headers.get("set-cookie", "")       # the cookie is cleared
    assert not signed_in(browser)
    assert world.accounts.sign_in_password(SAM, World.PASSWORD)                       # the password is unchanged


def test_after_the_limit_other_sessions_cannot_keep_guessing_for_a_while(world):
    guesser, other = world.client(SAM), world.client(SAM)
    for _ in range(CHANGE_TRIES):
        change(guesser, WRONG)
    held = change(other, World.PASSWORD)                     # even the right one waits out the window
    assert "Too many" in banner(held) and signed_in(other)
    assert world.accounts.sign_in_password(SAM, World.PASSWORD)


def test_a_right_change_clears_the_count(world):
    browser = world.client(SAM)
    for _ in range(CHANGE_TRIES - 1):
        change(browser, WRONG)
    assert "Password changed" in banner(change(browser, World.PASSWORD)) and signed_in(browser)


def test_the_right_current_password_starts_the_count_again_even_when_the_new_one_is_refused(world):
    browser = world.client(SAM)
    for _ in range(CHANGE_TRIES - 1):
        change(browser, WRONG)
    weak = browser.post("/account/password", data={"current": World.PASSWORD, "password": "short", "confirm": "short"},
                        headers=ORIGIN, follow_redirects=False)
    assert "at least" in banner(weak)
    for _ in range(CHANGE_TRIES - 1):
        assert "incorrect" in banner(change(browser, WRONG))
    assert signed_in(browser)


def test_tries_sent_side_by_side_cannot_get_past_the_limit(world):
    world.client(SAM)
    sam = world.accounts.users.by_email(SAM)
    _user, token = world.accounts.sign_in_password(SAM, World.PASSWORD)
    tries = CHANGE_TRIES * 3
    start, outcomes = threading.Barrier(tries), []

    def guess():
        start.wait()
        try:
            world.accounts.change_password(sam, WRONG, NEW, keep_session=token)
        except SignInError as error:
            outcomes.append(str(error))

    threads = [threading.Thread(target=guess) for _ in range(tries)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    checked = [o for o in outcomes if o != CHANGE_HELD]
    assert len(outcomes) == tries and len(checked) == CHANGE_TRIES
    assert outcomes.count(SIGNED_OUT_FOR_GUESSING) == 1 and world.accounts.user_for_session(token) is None
    assert world.accounts.sign_in_password(SAM, World.PASSWORD)                       # the password is unchanged


# ---- the session list and "Sign out other sessions" -----------------------------------------------------------
def test_profile_lists_this_persons_sessions_only(world):
    laptop, _phone = world.client(SAM), world.client(SAM)
    page = unescape(laptop.get("/profile").text)
    assert "Signed-in sessions" in page and page.count('class="session-row') == 2
    assert page.count("This browser") == 1 and "Password" in page
    assert "Sign out other sessions" in page and 'action="/profile/sessions/sign-out-others"' in page


def test_signing_out_other_sessions_keeps_only_this_one(world):
    laptop, phone, tablet = world.client(SAM), world.client(SAM), world.client(SAM)
    admin = world.client(ADMIN)
    done = laptop.post("/profile/sessions/sign-out-others", headers=ORIGIN, follow_redirects=False)
    assert urlparse(done.headers["location"]).path == "/profile" and "signed out" in banner(done).lower()
    assert signed_in(laptop) and not signed_in(phone) and not signed_in(tablet)
    assert signed_in(admin)                                                         # nobody else's
    sam = world.accounts.users.by_email(SAM)
    assert len(world.accounts.sessions_of(sam, "")) == 1
    assert any(a["action"] == "signed out other sessions" for a in world.accounts.users.audit(20))


def test_signing_out_others_needs_a_post_from_dialo(world):
    laptop, phone = world.client(SAM), world.client(SAM)
    assert laptop.get("/profile/sessions/sign-out-others").status_code in (404, 405)
    assert laptop.post("/profile/sessions/sign-out-others",
                       headers={"origin": "https://evil.example"}).status_code == 403
    assert signed_in(phone)


# ---- idle sessions end ----------------------------------------------------------------------------------------
def store_with_session(tmp_path):
    store = UserStore(tmp_path / "u.db")
    user = store.add("sam@example.test", None, "member", 7)
    return store, store.create_session(user.id, timedelta(days=7))


def test_a_session_ends_after_the_idle_time_and_use_keeps_it_alive(tmp_path):
    store, token = store_with_session(tmp_path)
    start, idle = datetime.now(timezone.utc), timedelta(hours=24)
    assert store.session_user(token, idle=idle, now=start + timedelta(hours=23)) is not None
    assert store.session_user(token, idle=idle, now=start + timedelta(hours=46)) is not None   # seen at 23 h
    assert store.session_user(token, idle=idle, now=start + timedelta(hours=71)) is None
    assert store.session_user(token, idle=idle, now=start + timedelta(hours=72)) is None        # and it's gone


def test_sessions_from_before_the_idle_timeout_keep_working(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE sessions (token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, "
                   "created_at TEXT NOT NULL, expires_at TEXT NOT NULL)")
    store = UserStore(path)
    user = store.add("sam@example.test", None, "member", 7)
    token = store.create_session(user.id, timedelta(days=7))
    with sqlite3.connect(path) as db:
        db.execute("UPDATE sessions SET last_seen = NULL")
    assert store.session_user(token, idle=timedelta(hours=24)) is not None


def last_used(world, browser, hours_ago: float) -> None:
    """Pretend this browser's session was last used `hours_ago` hours ago."""
    key = world.accounts.users.session_key(browser.cookies.get(world.settings.session_cookie))
    seen = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()
    with sqlite3.connect(world.settings.data_dir / "d.db") as db:
        db.execute("UPDATE sessions SET last_seen = ? WHERE token_hash = ?", (seen, key))


def test_the_app_applies_the_idle_timeout_from_settings(tmp_path):
    w = World(tmp_path, allow_registrations=False, session_idle_hours=12)
    kept, idle = w.client(ADMIN), w.client(ADMIN)
    last_used(w, kept, 11)
    last_used(w, idle, 13)
    assert signed_in(kept) and not signed_in(idle)
    assert "A session ends after 12 hours without use" in " ".join(unescape(kept.get("/profile").text).split())


def test_profile_lists_and_counts_only_sessions_that_still_work(world):
    laptop, phone, old_tablet = world.client(SAM), world.client(SAM), world.client(SAM)
    last_used(world, old_tablet, 25)                         # past the 24-hour idle time, not yet cleaned up
    page = unescape(laptop.get("/profile").text)
    assert page.count('class="session-row') == 2
    done = laptop.post("/profile/sessions/sign-out-others", headers=ORIGIN, follow_redirects=False)
    assert banner(done) == "Signed out of 1 other session."
    assert signed_in(laptop) and not signed_in(phone)


def test_idle_words_read_naturally():
    assert [idle_words(h) for h in (1, 12, 24, 36, 48, 2160)] == ["1 hour", "12 hours", "24 hours", "36 hours",
                                                                   "2 days", "90 days"]
