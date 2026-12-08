"""Sign in with Microsoft: the flow, the ID token checks, account binding, and the settings."""
import logging
import time
from datetime import timedelta
from html import unescape
from urllib.parse import parse_qs, urlparse

import pytest

from dialo_intel import ms_auth
from dialo_intel.accounts import SignInError
from dialo_intel.config import Settings
from dialo_intel.passwords import hash_password
from tests.fakes import ORIGIN, World

TENANT = "11111111-1111-1111-1111-111111111111"
CLIENT = "22222222-2222-2222-2222-222222222222"
SECRET = "s3cret-value-never-shown"
ADMIN, SAM = "admin@example.test", "sam@example.test"
SQUATTER = "quiet-harbor-signal-42"
MS = {"ms_tenant_id": TENANT, "ms_client_id": CLIENT, "ms_client_secret": SECRET}


def claims(email=ADMIN, oid="oid-1", **changes):
    return {"tid": TENANT, "aud": CLIENT, "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
            "exp": time.time() + 3600, "oid": oid, "preferred_username": email.upper(), "name": "Pat Admin",
            **changes}


class FakeMsal:
    """MSAL's ConfidentialClientApplication, offline: one flow per start, claims set by the test."""

    def __init__(self):
        self.claims, self.error, self.count = claims(), None, 0

    def initiate_auth_code_flow(self, scopes, redirect_uri=None, prompt=None, response_mode=None):
        assert response_mode == "query"
        self.count += 1
        state = f"state-{self.count}"
        auth_uri = (f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/authorize?client_id={CLIENT}"
                    f"&redirect_uri={redirect_uri}&state={state}&code_challenge=x&prompt={prompt}")
        return {"auth_uri": auth_uri, "state": state, "nonce": f"nonce-{self.count}", "code_verifier": "v",
                "redirect_uri": redirect_uri, "scope": list(scopes)}

    def acquire_token_by_auth_code_flow(self, flow, params):
        if params.get("state") != flow["state"]:
            raise ValueError("state mismatch")
        return {"error": self.error} if self.error else {"id_token_claims": self.claims, "access_token": "at"}


@pytest.fixture
def msal(monkeypatch):
    fake = FakeMsal()
    monkeypatch.setattr(ms_auth, "_default_app", lambda settings: fake)
    return fake


def world_with(tmp_path, msal, admin=True, **settings):
    w = World(tmp_path, allow_registrations=False, **{**MS, **settings})
    if admin:
        w.accounts.first_admin(ADMIN, "plum-orbit-ladder-7", w.code())
    return w


def sign_in(browser, next_path="/digest", state=None):
    start = browser.get(f"/auth/microsoft/start?next={next_path}", follow_redirects=False)
    assert start.status_code == 303
    sent_state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    return browser.get(f"/auth/microsoft/callback?code=abc&state={state or sent_state}", follow_redirects=False)


# ---- the flow ----------------------------------------------------------------------------------
def test_start_sends_people_to_microsoft_and_keeps_the_flow_on_the_server(tmp_path, msal):
    w = world_with(tmp_path, msal)
    start = w.client().get("/auth/microsoft/start?next=/digest", follow_redirects=False)
    target = urlparse(start.headers["location"])
    query = parse_qs(target.query)
    assert target.netloc == "login.microsoftonline.com" and TENANT in target.path
    assert query["client_id"] == [CLIENT]
    assert query["redirect_uri"] == ["http://dialo.localhost:3220/auth/microsoft/callback"]
    cookie = start.headers["set-cookie"].lower()
    assert "dialo_session_ms=" in cookie and "httponly" in cookie and "samesite=lax" in cookie
    assert "path=/auth/microsoft" in cookie and "nonce" not in start.headers["location"]


def test_a_known_person_signs_in_and_is_bound_to_their_microsoft_account(tmp_path, msal, caplog):
    w = world_with(tmp_path, msal)
    browser = w.client()
    with caplog.at_level(logging.INFO):
        done = sign_in(browser)
    assert done.status_code == 303 and done.headers["location"] == "/digest"
    assert "dialo_session=" in done.headers["set-cookie"]
    assert browser.get("/home").status_code == 200
    assert w.accounts.users.by_email(ADMIN).entra_oid == "oid-1"
    assert any(a["action"] == "signed in with Microsoft" for a in w.accounts.users.audit())
    assert "microsoft sign-in ok for admin@example.test" in caplog.text


def test_password_sign_in_still_works_for_a_microsoft_account(tmp_path, msal):
    w = world_with(tmp_path, msal)
    sign_in(w.client())
    assert w.accounts.sign_in_password(ADMIN, "plum-orbit-ladder-7")[0].entra_oid == "oid-1"


def test_microsoft_sign_in_removes_a_password_nobody_confirmed(tmp_path, msal):
    w = world_with(tmp_path, msal)
    sam = w.accounts.invite(w.accounts.users.by_email(ADMIN), SAM, "member")
    w.accounts.users.set_password_hash(sam.id, hash_password(SQUATTER))      # e.g. typed at an old open sign-up
    _user, squatters_session = w.accounts.sign_in_password(SAM, SQUATTER)
    msal.claims = claims(email=SAM, oid="oid-2")
    browser = w.client()
    assert sign_in(browser).status_code == 303 and browser.get("/home").status_code == 200
    assert not w.accounts.users.has_password(sam.id) and w.accounts.user_for_session(squatters_session) is None
    with pytest.raises(SignInError, match="incorrect"):
        w.accounts.sign_in_password(SAM, SQUATTER)
    assert any(a["action"] == "password removed" for a in w.accounts.users.audit())


def test_microsoft_sign_in_keeps_a_password_set_through_a_link(tmp_path, msal):
    w = world_with(tmp_path, msal)
    admin = w.accounts.users.by_email(ADMIN)
    sam = w.accounts.invite(admin, SAM, "member")
    _target, token = w.accounts.password_link(admin, sam.id)
    _user, kept = w.accounts.set_password_with_link(token, SQUATTER)
    msal.claims = claims(email=SAM, oid="oid-2")
    sign_in(w.client())
    assert w.accounts.sign_in_password(SAM, SQUATTER)[0].entra_oid == "oid-2"
    assert w.accounts.user_for_session(kept) is not None


@pytest.mark.parametrize("change, words", [
    ({"tid": "99999999-9999-9999-9999-999999999999"}, "organisation's directory"),
    ({"aud": "someone-else"}, "organisation's directory"),
    ({"iss": "https://login.microsoftonline.com/other/v2.0"}, "organisation's directory"),
    ({"exp": time.time() - 3600}, "organisation's directory"),
    ({"oid": ""}, "which work account"),
    ({"preferred_username": ""}, "which work account"),
])
def test_tokens_for_another_tenant_app_or_time_are_refused(tmp_path, msal, change, words):
    w = world_with(tmp_path, msal)
    msal.claims = claims(**change)
    refused = sign_in(w.client())
    assert refused.status_code == 400 and words in unescape(refused.text)
    assert w.accounts.users.by_email(ADMIN).entra_oid is None


def test_a_bad_state_or_a_reused_flow_is_refused(tmp_path, msal):
    w = world_with(tmp_path, msal)
    browser = w.client()
    bad = sign_in(browser, state="forged")
    assert bad.status_code == 400 and "didn't match" in unescape(bad.text)
    again = browser.get("/auth/microsoft/callback?code=abc&state=state-1", follow_redirects=False)
    assert again.status_code == 400 and "already used" in unescape(again.text)


def test_password_failures_never_hold_up_microsoft_sign_in(tmp_path, msal):
    w = world_with(tmp_path, msal)
    browser = w.client()
    for number in range(100):                                 # one office address, many mistyped passwords
        browser.post("/login", data={"email": f"nobody{number}"}, headers=ORIGIN)
    assert browser.post("/login", data={"email": "nobody-else"}, headers=ORIGIN).status_code == 429
    assert browser.get("/auth/microsoft/start", follow_redirects=False).status_code == 303


def test_an_expired_flow_is_refused(tmp_path, msal):
    flows = ms_auth.FlowStore(tmp_path / "f.db")
    token = flows.put("flow", {"flow": {}, "next": "/"}, ttl=timedelta(seconds=-1))
    assert flows.take("flow", token) is None
    token = flows.put("pending", {"email": ADMIN})
    assert flows.take("flow", token) is None                 # the wrong kind is never accepted


def test_microsoft_refusing_the_code_is_explained(tmp_path, msal):
    w = world_with(tmp_path, msal)
    msal.error = "invalid_grant"
    refused = sign_in(w.client())
    assert refused.status_code == 400 and "didn't complete" in unescape(refused.text)
    cancelled = w.client()
    cancelled.get("/auth/microsoft/start", follow_redirects=False)
    answer = cancelled.get("/auth/microsoft/callback?error=access_denied&state=state-2", follow_redirects=False)
    assert answer.status_code == 400 and "didn't complete" in unescape(answer.text)


# ---- who may sign in ------------------------------------------------------------------------------
def test_unknown_people_need_an_invite(tmp_path, msal):
    w = world_with(tmp_path, msal)
    msal.claims = claims(email="stranger@example.test", oid="oid-9")
    refused = sign_in(w.client())
    assert refused.status_code == 400 and "invite-only" in unescape(refused.text)
    assert w.accounts.users.by_email("stranger@example.test") is None


def test_turned_off_people_cant_sign_in(tmp_path, msal):
    w = world_with(tmp_path, msal)
    sam = w.accounts.invite(w.accounts.users.by_email(ADMIN), SAM, "member")
    w.accounts.set_active(w.accounts.users.by_email(ADMIN), sam.id, False)
    msal.claims = claims(email=SAM, oid="oid-2")
    refused = sign_in(w.client())
    assert refused.status_code == 400 and "turned off" in unescape(refused.text)


def test_an_account_stays_bound_to_its_first_microsoft_account(tmp_path, msal):
    w = world_with(tmp_path, msal)
    sign_in(w.client())
    msal.claims = claims(oid="oid-other")                   # the same email, a different person
    refused = sign_in(w.client())
    assert refused.status_code == 400 and "different Microsoft account" in unescape(refused.text)


def test_one_microsoft_account_cant_hold_two_dialo_accounts(tmp_path, msal):
    w = world_with(tmp_path, msal)
    sign_in(w.client())
    w.accounts.invite(w.accounts.users.by_email(ADMIN), SAM, "member")
    msal.claims = claims(email=SAM, oid="oid-1")
    refused = sign_in(w.client())
    assert refused.status_code == 400 and "already linked" in unescape(refused.text)


def test_the_first_admin_signing_in_with_microsoft_needs_the_setup_code(tmp_path, msal):
    w = world_with(tmp_path, msal, admin=False)
    code = w.code()
    browser = w.client()
    asked = sign_in(browser, next_path="/home")
    assert asked.status_code == 200 and "setup code" in asked.text and "admin@example.test" in asked.text
    wrong = browser.post("/auth/microsoft/setup", data={"setup_code": "WRONG-CODE"}, headers=ORIGIN)
    assert wrong.status_code == 400 and w.accounts.needs_setup()
    done = browser.post("/auth/microsoft/setup", data={"setup_code": code}, headers=ORIGIN, follow_redirects=False)
    assert done.status_code == 303 and done.headers["location"] == "/home"
    admin = w.accounts.users.by_email(ADMIN)
    assert admin.role == "admin" and admin.entra_oid == "oid-1"
    stale = browser.post("/auth/microsoft/setup", data={"setup_code": code}, headers=ORIGIN)
    assert stale.status_code == 400


def test_the_sign_in_page_offers_both_ways_and_microsoft_sign_out(tmp_path, msal):
    w = world_with(tmp_path, msal)
    page = w.client().get("/login").text
    assert "Sign in with Microsoft" in page and 'name="password"' in page
    browser = w.client(ADMIN)
    out = browser.post("/logout", headers=ORIGIN)
    assert f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/logout" in out.text
    assert "post_logout_redirect_uri=http%3A%2F%2Fdialo.localhost%3A3220%2Flogin" in out.text


def test_without_microsoft_settings_there_are_no_microsoft_routes(tmp_path):
    w = World(tmp_path)
    assert "Sign in with Microsoft" not in w.client().get("/login").text
    assert w.client().get("/auth/microsoft/start", follow_redirects=False).status_code in (303, 404)


# ---- settings --------------------------------------------------------------------------------------
def test_settings_read_another_apps_names_from_an_env_file_by_its_prefix(tmp_path, monkeypatch):
    env = tmp_path / ".env.local"
    env.write_text(f"# app\nOTHERAPP_TENANT_ID={TENANT}\nOTHERAPP_CLIENT_ID='{CLIENT}'\n"
                   f"OTHERAPP_CLIENT_SECRET=\"{SECRET}\"\nOTHER=1\n", encoding="utf-8")
    for name in ("DIALO_MS_TENANT_ID", "DIALO_MS_CLIENT_ID", "DIALO_MS_CLIENT_SECRET", "DIALO_MS_ENV_PREFIX"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DIALO_MS_ENV_FILE", str(env))
    assert not Settings.from_env().microsoft_configured          # without a prefix, no other app's names are read
    monkeypatch.setenv("DIALO_MS_ENV_PREFIX", "OTHERAPP")
    monkeypatch.setenv("DIALO_PUBLIC_URL", "https://dialo.example.test/")
    monkeypatch.setenv("DIALO_SESSION_COOKIE", "dialo_staging_session")
    settings = Settings.from_env()
    assert settings.microsoft_configured and settings.ms_client_id == CLIENT and settings.ms_client_secret == SECRET
    assert settings.public_url == "https://dialo.example.test" and settings.cookie_secure
    assert settings.public_host == "dialo.example.test" and settings.session_cookie == "dialo_staging_session"
    assert SECRET not in repr(settings)
    monkeypatch.setenv("DIALO_MS_CLIENT_ID", "not-a-guid")
    monkeypatch.setenv("DIALO_SESSION_COOKIE", "bad name;")
    other = Settings.from_env()
    assert not other.microsoft_configured and other.session_cookie == "dialo_session"


def test_the_secret_never_reaches_a_page_or_the_log(tmp_path, msal, caplog):
    w = world_with(tmp_path, msal)
    browser = w.client()
    with caplog.at_level(logging.DEBUG):
        pages = [browser.get("/login").text, sign_in(browser).headers.get("location", ""),
                 browser.get("/home").text]
    assert all(SECRET not in text for text in pages) and SECRET not in caplog.text


def test_a_public_https_address_is_trusted_and_gets_secure_cookies(tmp_path, msal):
    w = world_with(tmp_path, msal, public_url="https://dialo.example.test")
    browser = w.client()
    start = browser.get("/auth/microsoft/start", headers={"host": "dialo.example.test"}, follow_redirects=False)
    assert start.status_code == 303 and "secure" in start.headers["set-cookie"].lower()
    assert "redirect_uri=https://dialo.example.test/auth/microsoft/callback" in start.headers["location"]
    posted = browser.post("/logout", headers={"host": "dialo.example.test", "origin": "https://dialo.example.test"},
                          follow_redirects=False)
    assert posted.status_code == 303
