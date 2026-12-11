"""Email + password sign-in: the policy, hashing, one-time links, the lockout, and the pages."""
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from html import unescape

import pytest

from dialo_intel import passwords as pw
from dialo_intel import users as users_module
from dialo_intel import web_auth
from dialo_intel.accounts import AccountError, PermissionDenied, SignInError
from dialo_intel.users import UserStore
from dialo_intel.web_passwords import HideLinkTokens, mail_link
from tests.fakes import ORIGIN, World

ADMIN, SAM = "admin@example.test", "sam@example.test"
GOOD, OTHER = "plum-orbit-ladder-7", "quiet-harbor-signal-42"


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, allow_registrations=False)
    w.accounts.first_admin(ADMIN, GOOD, w.code())
    return w


def add(world, email=SAM, password=GOOD):
    admin = world.accounts.users.by_email(ADMIN)
    user = world.accounts.invite(admin, email, "member")
    if password:
        world.accounts.users.set_password_hash(user.id, pw.hash_password(password))
    return user


# ---- the policy and hashing -------------------------------------------------------------------
@pytest.mark.parametrize("password, words", [
    ("short", "at least 12"), ("x" * 257, "at most 256"), ("sam@example.test", "email address"),
    ("SAM", "at least 12"), ("Samsamsamsam", None), ("password1234", "too common"),
    ("aaaaaaaaaaaaaa", "too common"), ("abababababab", "too common"), (GOOD, None),
])
def test_the_password_policy(password, words):
    found = pw.problem(password, "sam@example.test")
    assert (found is None) if words is None else (words in found)


def test_a_password_equal_to_the_local_part_is_refused():
    assert "email address" in pw.problem("samuelbeckett", "SamuelBeckett@example.test")


def test_hashes_verify_only_the_right_password():
    stored = pw.hash_password(GOOD)
    assert stored.startswith("$argon2id$") and GOOD not in stored
    assert pw.verify(stored, GOOD) and not pw.verify(stored, OTHER)
    assert not pw.verify(None, GOOD) and not pw.verify("not-a-hash", GOOD)
    assert pw.needs_rehash("not-a-hash")


def test_an_unknown_email_costs_one_check_too(world, monkeypatch):
    calls, real = [], pw._hasher

    class Spy:
        def verify(self, stored, password):
            calls.append(stored)
            return real.verify(stored, password)

    monkeypatch.setattr(pw, "_hasher", Spy())
    with pytest.raises(SignInError, match="Email or password is incorrect"):
        world.accounts.sign_in_password("nobody@example.test", GOOD)
    assert calls == [pw._DUMMY]


# ---- links and the lockout (the store) -----------------------------------------------------------
def test_links_work_once_and_a_new_one_replaces_the_old(tmp_path):
    store = pw.PasswordStore(tmp_path / "p.db")
    first = store.create_link(5)
    second = store.create_link(5)
    assert store.link_user(first) is None and store.link_user(second) == 5
    assert store.use_link(second) == 5 and store.use_link(second) is None
    assert store.link_user("") is None and store.use_link("x" * 300) is None


def test_expired_links_do_nothing(tmp_path):
    store = pw.PasswordStore(tmp_path / "p.db")
    token = store.create_link(5, ttl=timedelta(seconds=-1))
    assert store.link_user(token) is None and store.use_link(token) is None


def test_ten_failures_lock_an_email_for_fifteen_minutes(tmp_path):
    store = pw.PasswordStore(tmp_path / "p.db")
    for _ in range(9):
        store.failed("sam@example.test")
    assert not store.locked("sam@example.test")
    store.failed("sam@example.test")
    assert store.locked("sam@example.test") and not store.locked("ana@example.test")
    store.cleared("sam@example.test")
    assert not store.locked("sam@example.test")
    old = (datetime.now(timezone.utc) - timedelta(minutes=16)).isoformat()
    with sqlite3.connect(tmp_path / "p.db") as db:
        db.executemany("INSERT INTO sign_in_failures VALUES (?, ?)", [("sam@example.test", old)] * 12)
    assert not store.locked("sam@example.test")


# ---- signing in --------------------------------------------------------------------------------
def test_the_first_admin_needs_the_setup_code_and_a_good_password(tmp_path):
    w = World(tmp_path, allow_registrations=False)
    with pytest.raises(SignInError, match="setup code"):
        w.accounts.first_admin(ADMIN, GOOD, "wrong")
    with pytest.raises(SignInError, match="at least 12"):
        w.accounts.first_admin(ADMIN, "short", w.code())
    assert w.accounts.needs_setup()                         # a refused try doesn't use the code up
    user, token = w.accounts.first_admin(ADMIN, GOOD, w.code())
    assert user.role == "admin" and w.accounts.users.has_password(user.id) and token
    with pytest.raises(SignInError, match="incorrect"):
        w.accounts.first_admin("second@example.test", GOOD, "anything")


def test_signing_in_with_the_right_password(world):
    add(world)
    user, token = world.accounts.sign_in_password(" SAM@example.test ", GOOD)
    assert user.email == SAM and world.accounts.user_for_session(token).id == user.id
    assert any(a["action"] == "signed in with a password" for a in world.accounts.users.audit())


@pytest.mark.parametrize("email, password", [(SAM, OTHER), ("nobody@example.test", GOOD), ("not an email", GOOD)])
def test_every_failure_reads_the_same(world, email, password):
    add(world)
    with pytest.raises(SignInError) as failure:
        world.accounts.sign_in_password(email, password)
    assert str(failure.value) == "Email or password is incorrect."


def test_turned_off_people_and_people_without_a_password_cant_sign_in(world):
    add(world, "nopass@example.test", password="")
    sam = add(world)
    world.accounts.set_active(world.accounts.users.by_email(ADMIN), sam.id, False)
    for email in (SAM, "nopass@example.test"):
        with pytest.raises(SignInError, match="incorrect"):
            world.accounts.sign_in_password(email, GOOD)


def test_ten_wrong_passwords_slow_the_email_but_never_refuse_the_right_one(world):
    add(world)
    for _ in range(10):
        with pytest.raises(SignInError):
            world.accounts.sign_in_password(SAM, OTHER)
    assert world.accounts.passwords.locked(SAM) and world.accounts.passwords.delay_s(SAM) > 0
    user, _token = world.accounts.sign_in_password(SAM, GOOD)
    assert user.email == SAM and not world.accounts.passwords.locked(SAM)
    actions = [a["action"] for a in world.accounts.users.audit(30)]
    assert "sign-in failed" in actions


# ---- open sign-up: a set-password link to the mailbox, never a session ------------------------------
@pytest.fixture
def open_world(tmp_path, monkeypatch):
    w = World(tmp_path, allow_registrations=True)
    w.accounts.first_admin(ADMIN, GOOD, w.code())
    w.mailed = []
    monkeypatch.setattr(web_auth, "mail_ready", lambda: True)
    monkeypatch.setattr(web_auth, "mail_link",
                        lambda settings, address, url, **kw: w.mailed.append((address, url, kw)) or True)
    return w


def sign_up(world, email, password=GOOD):
    return world.client().post("/login", data={"email": email, "password": password}, headers=ORIGIN,
                               follow_redirects=False)


def test_open_sign_up_emails_a_link_and_opens_no_session(open_world):
    response = sign_up(open_world, "New@Example.test")
    assert response.status_code == 200 and "Check your inbox" in unescape(response.text)
    assert open_world.settings.session_cookie not in response.headers.get("set-cookie", "")
    user = open_world.accounts.users.by_email("new@example.test")
    assert user.role == "member" and not open_world.accounts.users.has_password(user.id)
    (address, url, kw), = open_world.mailed
    assert address == "new@example.test" and "/set-password?token=" in url and "asked to join" in kw["reason"]
    assert url.split("token=")[1] not in response.text                # only the mailbox sees the link
    with pytest.raises(SignInError, match="incorrect"):               # what was typed at sign-up isn't kept
        open_world.accounts.sign_in_password("new@example.test", GOOD)
    signed_in, _session = open_world.accounts.set_password_with_link(url.split("token=")[1], OTHER)
    assert signed_in.id == user.id and open_world.accounts.users.password_verified(user.id)
    again = sign_up(open_world, "new@example.test")                    # a known address is a sign-in now
    assert again.status_code == 400 and "incorrect" in unescape(again.text) and len(open_world.mailed) == 1


def test_open_sign_up_needs_mail_to_prove_the_address(open_world, monkeypatch):
    monkeypatch.setattr(web_auth, "mail_ready", lambda: False)
    refused = sign_up(open_world, "new@example.test")
    assert refused.status_code == 400 and "Ask a Dialo admin to add you" in unescape(refused.text)
    assert open_world.accounts.users.by_email("new@example.test") is None and open_world.mailed == []


def test_open_sign_up_never_takes_over_an_existing_engine_account(open_world):
    open_world.admin.create_user("old@example.test")      # made on the engine's own screens; no Dialo user has it
    refused = sign_up(open_world, "old@example.test")
    assert refused.status_code == 400 and "Ask a Dialo admin to add you" in unescape(refused.text)
    assert open_world.accounts.users.by_email("old@example.test") is None and open_world.mailed == []
    assert any(a["action"] == "sign-up refused" for a in open_world.accounts.users.audit())


def test_open_sign_up_keeps_to_the_allowed_domains_and_says_when_mail_fails(tmp_path, monkeypatch):
    w = World(tmp_path, allow_registrations=True, allowed_email_domains=("example.test",))
    w.accounts.first_admin(ADMIN, GOOD, w.code())
    monkeypatch.setattr(web_auth, "mail_ready", lambda: True)
    monkeypatch.setattr(web_auth, "mail_link", lambda *args, **kw: False)
    outside = sign_up(w, "new@elsewhere.test")
    assert outside.status_code == 400 and "@example.test" in unescape(outside.text)
    failed = sign_up(w, "new@example.test")
    assert failed.status_code == 503 and "couldn't send" in unescape(failed.text)


def test_passwords_from_before_sign_up_links_count_as_unconfirmed(tmp_path):
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as old:                      # the users table as it was, with two passwords
        old.executescript(users_module.SCHEMA)
        for _column, statement in users_module.MIGRATIONS[:3]:
            old.execute(statement)
        old.executemany("INSERT INTO users (email, role, engine_user_id, created_at, vouched, password_hash) "
                        "VALUES (?, 'member', ?, 'then', ?, 'hash')", [("self@x.test", 7, 0), ("added@x.test", 8, 1)])
    store = UserStore(db)
    assert not store.password_verified(store.by_email("self@x.test").id)      # typed at an old open sign-up
    assert store.password_verified(store.by_email("added@x.test").id)         # an admin added this address


# ---- links and changes (accounts) ------------------------------------------------------------------
def test_a_link_sets_the_password_once_and_signs_out_everywhere_else(world):
    sam = add(world, password="")
    _user, old_session = world.accounts.sign_in(SAM)
    admin = world.accounts.users.by_email(ADMIN)
    target, token = world.accounts.password_link(admin, sam.id)
    with pytest.raises(SignInError, match="at least 12"):
        world.accounts.set_password_with_link(token, "short")
    assert world.accounts.link_owner(token).id == sam.id          # still usable after a refused try
    user, session = world.accounts.set_password_with_link(token, GOOD)
    assert user.id == sam.id and world.accounts.user_for_session(old_session) is None
    assert world.accounts.user_for_session(session).id == sam.id
    with pytest.raises(SignInError, match="expired or was already used"):
        world.accounts.set_password_with_link(token, OTHER)
    assert world.accounts.sign_in_password(SAM, GOOD)[0].id == sam.id


def test_only_admins_create_links_and_the_command_line_can_recover(world):
    sam = add(world)
    with pytest.raises(PermissionDenied):
        world.accounts.password_link(sam, sam.id)
    assert world.accounts.link_owner(world.accounts.recovery_link(SAM)).id == sam.id
    with pytest.raises(AccountError):
        world.accounts.recovery_link("nobody@example.test")


def test_changing_a_password_keeps_this_session_only(world):
    sam = add(world)
    _u, keep = world.accounts.sign_in_password(SAM, GOOD)
    _u, other = world.accounts.sign_in_password(SAM, GOOD)
    with pytest.raises(SignInError, match="current password is incorrect"):
        world.accounts.change_password(sam, OTHER, OTHER, keep)
    with pytest.raises(SignInError, match="too common"):
        world.accounts.change_password(sam, GOOD, "password1234", keep)
    world.accounts.change_password(sam, GOOD, OTHER, keep)
    assert world.accounts.user_for_session(keep) is not None and world.accounts.user_for_session(other) is None
    assert world.accounts.sign_in_password(SAM, OTHER)[0].id == sam.id
    nopass = add(world, "nopass@example.test", password="")
    with pytest.raises(SignInError, match="don't have a password yet"):
        world.accounts.change_password(nopass, "", OTHER, "")


# ---- the pages ---------------------------------------------------------------------------------------
def test_the_sign_in_page_offers_email_and_password(world):
    page = world.client().get("/login").text
    assert 'name="password"' in page and "Sign in with email" in page and "Sign in with Microsoft" not in page


def test_an_invite_shows_the_link_once_and_never_in_a_url(world, monkeypatch):
    monkeypatch.delenv("DIALO_GRAPH_ENV_FILE", raising=False)
    admin = world.client(ADMIN)
    response = admin.post("/admin/users/invite", data={"email": SAM, "role": "member"}, headers=ORIGIN,
                          follow_redirects=False)
    assert response.status_code == 200 and "/set-password?token=" in response.text
    assert "Send it to them yourself" in response.text and 'data-copy="password-link"' in response.text
    assert "/set-password?token=" not in admin.get("/admin/users").text
    sam = world.accounts.users.by_email(SAM)
    again = admin.post(f"/admin/users/{sam.id}/password-link", headers=ORIGIN, follow_redirects=False)
    assert again.status_code == 200 and "earlier links no longer work" in unescape(again.text)


def test_members_cant_create_links(world):
    add(world)
    sam = world.client(SAM)
    assert sam.post("/admin/users/1/password-link", headers=ORIGIN).status_code == 403


def test_setting_a_password_through_the_page(world):
    sam = add(world, password="")
    _t, token = world.accounts.password_link(world.accounts.users.by_email(ADMIN), sam.id)
    browser = world.client()
    assert "expired or was already used" in unescape(browser.get("/set-password?token=nope").text)
    form = browser.get(f"/set-password?token={token}")
    assert form.status_code == 200 and SAM in form.text and token in form.text
    mismatch = browser.post("/set-password", data={"token": token, "password": GOOD, "confirm": OTHER},
                            headers=ORIGIN)
    assert mismatch.status_code == 400 and "don't match" in unescape(mismatch.text)
    done = browser.post("/set-password", data={"token": token, "password": GOOD, "confirm": GOOD},
                        headers=ORIGIN, follow_redirects=False)
    assert done.status_code == 303 and done.headers["location"].startswith("/home")
    assert world.settings.session_cookie in done.headers["set-cookie"] and token not in done.headers["location"]
    assert browser.get("/home").status_code == 200


def test_changing_a_password_through_the_page(world):
    add(world)
    browser = world.client(SAM)
    assert "Change password" in browser.get("/account/password").text
    wrong = browser.post("/account/password", data={"current": OTHER, "password": OTHER, "confirm": OTHER},
                         headers=ORIGIN)
    assert "current password is incorrect" in unescape(wrong.text)
    done = browser.post("/account/password", data={"current": GOOD, "password": OTHER, "confirm": OTHER},
                        headers=ORIGIN)
    assert "Password changed" in done.text and browser.get("/home").status_code == 200
    assert "Change password" in browser.get("/profile").text


def test_link_tokens_never_reach_the_access_log():
    record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                               ("127.0.0.1:5", "GET", "/set-password?token=SECRETVALUE&x=1", "1.1", 200), None)
    HideLinkTokens().filter(record)
    assert "SECRETVALUE" not in record.getMessage() and "token=…" in record.getMessage()


def test_links_are_not_emailed_when_mail_isnt_set_up(world, monkeypatch):
    for name in ("DIALO_GRAPH_ENV_FILE", "DIALO_GRAPH_TENANT_ID", "DIALO_GRAPH_CLIENT_ID",
                 "DIALO_GRAPH_CLIENT_SECRET", "DIALO_MAIL_SENDER"):
        monkeypatch.delenv(name, raising=False)
    assert mail_link(world.settings, SAM, "http://x/set-password?token=t") is False
    assert web_auth.mail_ready() is False


def test_passwords_and_hashes_never_reach_the_log_or_audit(world, caplog):
    add(world)
    with caplog.at_level(logging.DEBUG):
        world.accounts.sign_in_password(SAM, GOOD)
        with pytest.raises(SignInError):
            world.accounts.sign_in_password(SAM, OTHER)
    stored = world.accounts.users.password_hash(world.accounts.users.by_email(SAM).id)
    text = caplog.text + repr(world.accounts.users.audit(50)) + repr(world.accounts.users.by_email(SAM))
    assert GOOD not in text and OTHER not in text and stored not in text
