"""A temporary password must be replaced first: every page but the change-password one sends the person there."""
import sqlite3
from html import unescape
from urllib.parse import unquote_plus, urlparse

import pytest

from dialo_intel import cli, users as users_module, web_auth, web_login_code
from dialo_intel.users import UserStore
from tests.fakes import ORIGIN, World

ADMIN, SAM = "admin@example.test", "sam@example.test"
TEMP, CHOSEN = "plum-orbit-ladder-7", "quiet-harbor-signal-42"
CHANGE = "/account/password"
PROTECTED = ["/home", "/meetings", "/meetings/6", "/digest", "/emails", "/admin/users", "/profile", "/settings",
             "/ask", "/connections", "/calendar", "/account/other", "/no-such-page"]


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path, allow_registrations=False)
    w.accounts.first_admin(ADMIN, TEMP, w.code())
    w.add_person(SAM)
    w.give_password(SAM, TEMP)
    w.sent = []
    monkeypatch.setattr(web_auth, "mail_ready", lambda: True)
    monkeypatch.setattr(web_login_code, "send_code_email",
                        lambda settings, address, code: w.sent.append((address, code)) or True)
    return w


def flag(world, email=SAM):
    return world.accounts.require_password_change(email)


def sign_in(world, email=SAM):
    browser = world.client()
    assert browser.post("/login", data={"email": email, "password": TEMP}, headers=ORIGIN,
                        follow_redirects=False).status_code == 303
    return browser


def sign_in_with_code(world, email=SAM):
    browser = world.client()
    browser.post("/login/code/send", data={"email": email}, headers=ORIGIN)
    code = world.sent[-1][1]
    assert browser.post("/login/code", data={"email": email, "code": code}, headers=ORIGIN,
                        follow_redirects=False).status_code == 303
    return browser


def change(browser, current, new=CHOSEN, confirm=None):
    return browser.post(CHANGE, data={"current": current, "password": new, "confirm": confirm or new},
                        headers=ORIGIN, follow_redirects=False)


def where(response) -> str:
    return unquote_plus(response.headers["location"])


# ---- the flag -----------------------------------------------------------------------------------------------
def test_the_flag_is_off_by_default_set_by_the_command_and_cleared_by_a_new_password(world):
    assert not world.accounts.users.by_email(SAM).must_change_password
    assert flag(world).must_change_password and world.accounts.users.by_email(SAM).must_change_password
    assert any(a["action"] == "required a password change" for a in world.accounts.users.audit())
    browser = sign_in(world)
    assert change(browser, TEMP).status_code == 303
    assert not world.accounts.users.by_email(SAM).must_change_password


def test_the_flag_survives_a_restart(world, tmp_path):
    flag(world)
    again = UserStore(tmp_path / "d.db")
    assert again.by_email(SAM).must_change_password and not again.by_email(ADMIN).must_change_password


def test_an_older_database_gets_the_columns_with_everyone_unflagged(tmp_path):
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as old:
        old.executescript(users_module.SCHEMA)
        for _column, statement in users_module.MIGRATIONS[:4]:
            old.execute(statement)
        old.execute("INSERT INTO users (email, role, engine_user_id, created_at) VALUES ('a@x.test', 'member', 7, 'then')")
    store = UserStore(db)
    assert store.by_email("a@x.test").must_change_password is False and store.session_method("not-a-token") is None


def test_the_command_flags_an_existing_account_and_refuses_an_unknown_one(world, monkeypatch, capsys):
    monkeypatch.setattr(cli, "build_accounts", lambda settings: world.accounts)
    assert cli.main(["require-password-change", "--email", " SAM@example.test "]) == 0
    assert world.accounts.users.by_email(SAM).must_change_password
    assert "must choose a new password" in capsys.readouterr().out
    assert cli.main(["require-password-change", "--email", "nobody@example.test"]) == 1
    assert "No Dialo account" in capsys.readouterr().err


# ---- the redirect ----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("path", PROTECTED)
def test_every_other_page_sends_a_flagged_person_to_the_change_page(world, path):
    browser = sign_in(world)
    flag(world)
    response = browser.get(path, follow_redirects=False)
    assert response.status_code == 303 and urlparse(response.headers["location"]).path == CHANGE


def test_the_page_says_why_and_there_is_no_redirect_loop(world):
    flag(world)
    browser = sign_in(world)
    page = browser.get("/home", follow_redirects=True)
    assert page.status_code == 200 and urlparse(str(page.url)).path == CHANGE
    text = unescape(page.text)
    assert "Choose your own password to continue" in text and "temporary password" in text
    assert browser.get(CHANGE).status_code == 200                              # the page itself never redirects


def test_posts_to_other_pages_do_nothing_and_go_to_the_change_page(world):
    browser = sign_in(world)
    flag(world)
    response = browser.post("/join", data={"meeting_url": "https://teams.microsoft.com/meet/1"}, headers=ORIGIN,
                            follow_redirects=False)
    assert response.status_code == 303 and urlparse(response.headers["location"]).path == CHANGE
    assert world.engine_of(SAM).sent == []


def test_script_and_api_calls_get_a_clear_403_not_a_redirect(world):
    browser = sign_in(world)
    flag(world)
    for headers in ({"accept": "application/json"}, {"x-requested-with": "fetch"}, {"sec-fetch-dest": "empty"}):
        response = browser.get("/meetings/6", headers=headers, follow_redirects=False)
        assert response.status_code == 403 and "Choose your own password" in response.json()["error"]
    posted = browser.post("/join", json={"meeting_url": "https://teams.microsoft.com/meet/1"}, headers=ORIGIN)
    assert posted.status_code == 403 and posted.json()["change_password"] == CHANGE


def test_the_allowed_pages_still_work(world):
    browser = sign_in(world)
    flag(world)
    assert browser.get(CHANGE).status_code == 200
    assert browser.get("/healthz").json() == {"ok": True}
    assert browser.get("/static/loader.css").status_code == 200
    out = browser.post("/logout", headers=ORIGIN, follow_redirects=False)
    assert out.status_code == 303 and out.headers["location"].startswith("/login")
    assert browser.get("/home", follow_redirects=False).headers["location"].startswith("/login")


def test_other_people_are_not_held_up(world):
    flag(world)
    assert world.client(ADMIN).get("/home", follow_redirects=False).status_code == 200


# ---- changing it ------------------------------------------------------------------------------------------------
def test_a_password_sign_in_must_give_the_temporary_password_and_the_page_says_so(world):
    flag(world)
    browser = sign_in(world)
    page = unescape(browser.get(CHANGE).text)
    assert 'name="current"' in page and "Enter the temporary password you just signed in with" in page
    wrong = change(browser, "not-the-temporary-1")
    assert wrong.status_code == 303 and "incorrect" in where(wrong)
    assert world.accounts.users.by_email(SAM).must_change_password


@pytest.mark.parametrize("new, confirm, words", [("short", "short", "at least 12"), (TEMP, TEMP, "different password"),
                                                  (CHOSEN, "another-one-entirely-1", "don't match")])
def test_the_new_password_follows_the_rules(world, new, confirm, words):
    flag(world)
    browser = sign_in(world)
    refused = change(browser, TEMP, new, confirm)
    assert words in where(refused) and world.accounts.users.by_email(SAM).must_change_password


def test_a_good_change_clears_the_flag_ends_other_sessions_and_opens_the_app(world):
    flag(world)
    here, elsewhere = sign_in(world), sign_in(world)
    done = change(here, TEMP)
    assert done.status_code == 303 and done.headers["location"].startswith("/home")
    assert here.get("/home", follow_redirects=False).status_code == 200
    assert elsewhere.get("/home", follow_redirects=False).status_code == 303          # signed out everywhere else
    assert world.accounts.sign_in_password(SAM, CHOSEN) and not world.accounts.users.by_email(SAM).must_change_password


def test_an_emailed_code_sign_in_of_a_flagged_person_also_redirects_and_needs_no_temporary_password(world):
    flag(world)
    browser = sign_in_with_code(world)
    first = browser.get("/home", follow_redirects=False)
    assert first.status_code == 303 and urlparse(first.headers["location"]).path == CHANGE
    page = unescape(browser.get(CHANGE).text)
    assert "Choose your own password to continue" in page and 'name="current"' not in page
    assert "you don't need the temporary password" in page
    elsewhere = sign_in(world)
    done = browser.post(CHANGE, data={"password": CHOSEN, "confirm": CHOSEN}, headers=ORIGIN, follow_redirects=False)
    assert done.headers["location"].startswith("/home")
    assert browser.get("/home", follow_redirects=False).status_code == 200
    assert elsewhere.get("/home", follow_redirects=False).status_code == 303


def test_a_proven_mailbox_session_of_an_unflagged_person_still_needs_the_current_password(world):
    browser = sign_in_with_code(world)
    assert 'name="current"' in browser.get(CHANGE).text
    refused = browser.post(CHANGE, data={"current": "", "password": CHOSEN, "confirm": CHOSEN}, headers=ORIGIN,
                           follow_redirects=False)
    assert "incorrect" in where(refused)


def test_a_microsoft_sign_in_proves_the_mailbox_too(world):
    flag(world)
    user, token = world.accounts.sign_in_microsoft(SAM, "oid-sam-1")
    assert world.accounts.users.session_method(token) == "microsoft"
    assert user.must_change_password and not world.accounts.needs_current_password(user, token)
    _user, session = world.accounts.sign_in_password(SAM, TEMP)
    assert world.accounts.needs_current_password(world.accounts.users.by_email(SAM), session)


def test_a_set_password_link_replaces_the_temporary_password_and_clears_the_flag(world):
    flag(world)
    admin, sam = world.accounts.users.by_email(ADMIN), world.accounts.users.by_email(SAM)
    _user, token = world.accounts.password_link(admin, sam.id)
    world.accounts.set_password_with_link(token, CHOSEN)
    assert not world.accounts.users.by_email(SAM).must_change_password
