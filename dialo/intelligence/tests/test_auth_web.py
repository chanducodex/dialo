from html import unescape
from urllib.parse import parse_qs, urlparse

import pytest

from dialo_intel.web_auth import LoginLimiter
from dialo_intel.web_common import safe_next
from tests.fakes import ORIGIN, ROW, World

ADMIN, SAM, MAX = "admin@example.test", "sam@example.test", "max@example.test"


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_pages_need_a_session(world):
    browser = world.client()
    home = browser.get("/meetings/6?x=1", follow_redirects=False)
    assert home.status_code == 303
    assert parse_qs(urlparse(home.headers["location"]).query)["next"] == ["/meetings/6?x=1"]
    post = browser.post("/join", data={"meeting_url": "https://teams.microsoft.com/meet/1"}, headers=ORIGIN,
                        follow_redirects=False)
    assert post.status_code == 303 and post.headers["location"].startswith("/login")
    assert world.operator_engine.sent == []
    assert browser.get("/healthz").json() == {"ok": True}
    assert "Sign in to Dialo" in browser.get("/login").text


def test_sign_in_sets_a_safe_cookie_and_returns_to_the_page(world):
    browser = world.client()
    response = browser.post("/login", data={"email": ADMIN, "password": world.PASSWORD, "next": "/digest",
                                            "setup_code": world.code()}, headers=ORIGIN, follow_redirects=False)
    cookie = response.headers["set-cookie"].lower()
    assert response.headers["location"] == "/digest"
    assert "httponly" in cookie and "samesite=lax" in cookie and "max-age=604800" in cookie
    assert "Admin" in browser.get("/").text
    assert browser.get("/login", follow_redirects=False).headers["location"] == "/home"


@pytest.mark.parametrize("target", ["//evil.example/x", "https://evil.example", "/\\evil.example", "/a b", ""])
def test_sign_in_never_redirects_off_site(target):
    assert safe_next(target) == "/home"


def test_sign_in_errors_show_on_the_form(world):
    browser = world.client()
    bad = browser.post("/login", data={"email": "nope", "password": world.PASSWORD}, headers=ORIGIN)
    assert bad.status_code == 400 and "valid work email" in bad.text
    first = browser.post("/login", data={"email": ADMIN, "password": world.PASSWORD}, headers=ORIGIN)
    assert first.status_code == 400 and "setup code" in first.text and "Setup code" in first.text
    world.admin.fail = True
    down = browser.post("/login", data={"email": ADMIN, "password": world.PASSWORD, "setup_code": world.code()},
                        headers=ORIGIN)
    assert down.status_code == 503 and "account service" in down.text


def test_sign_in_is_rate_limited():
    limiter = LoginLimiter(attempts=2, window_s=60)
    assert limiter.allow("a", now=0) and limiter.allow("a", now=1) and not limiter.allow("a", now=2)
    assert limiter.allow("b", now=2) and limiter.allow("a", now=62)


def test_only_failures_count_against_a_bucket():
    limiter = LoginLimiter(attempts=2, window_s=60)
    assert not limiter.blocked("a", now=0)
    limiter.failed("a", now=0)
    limiter.failed("a", now=1)
    assert limiter.blocked("a", now=2) and not limiter.blocked("b", now=2) and not limiter.blocked("a", now=62)


def test_too_many_sign_ins_are_refused(world):
    browser = world.client()
    codes = [browser.post("/login", data={"email": "x"}, headers=ORIGIN).status_code for _ in range(11)]
    assert codes[-1] == 429 and set(codes[:-1]) == {400}


def test_a_whole_office_behind_one_address_signs_in(world):
    world.client(ADMIN)
    for number in range(15):                                  # successes never use up the address's allowance
        world.client(f"rep{number}@example.test")


def test_wrong_passwords_lock_that_email_not_the_office(world):
    world.client(ADMIN)
    world.add_person(SAM)
    browser = world.client()
    codes = [browser.post("/login", data={"email": SAM, "password": "not-the-password-1"}, headers=ORIGIN).status_code
             for _ in range(11)]
    assert codes[-1] == 429 and set(codes[:-1]) == {400}
    colleague = browser.post("/login", data={"email": ADMIN, "password": world.PASSWORD}, headers=ORIGIN,
                             follow_redirects=False)
    assert colleague.status_code == 303


def test_an_address_is_refused_after_a_hundred_failures(world):
    world.client(ADMIN)
    browser = world.client()
    codes = [browser.post("/login", data={"email": f"x{number}"}, headers=ORIGIN).status_code for number in range(101)]
    assert set(codes[:100]) == {400} and codes[100] == 429


def test_sign_out_ends_the_session(world):
    browser = world.client(ADMIN)
    out = browser.post("/logout", headers=ORIGIN, follow_redirects=False)
    assert out.headers["location"].startswith("/login")
    assert browser.get("/home", follow_redirects=False).status_code == 303      # app pages need a session again
    landing = browser.get("/", follow_redirects=False)                          # "/" is the public home page now
    assert landing.status_code == 200 and "Turn every customer call" in landing.text


def test_people_see_only_their_own_meetings(world):
    world.client(ADMIN)
    sam = world.client(SAM)
    assert "2908" not in sam.get("/").text
    page = sam.get("/meetings/6")
    assert page.status_code == 404 and "isn't yours" in unescape(page.text)
    assert sam.get("/meetings/6/recording").status_code == 404
    sam.post("/join", data={"meeting_url": "https://teams.microsoft.com/meet/9"}, headers=ORIGIN)
    sams_engine = world.engine_of(SAM)
    assert sams_engine.sent and not world.operator_engine.sent


def test_members_cannot_reach_admin_pages(world):
    world.client(ADMIN)
    sam = world.client(SAM)
    assert sam.get("/admin/users").status_code == 403
    assert sam.post("/admin/users/invite", data={"email": MAX}, headers=ORIGIN).status_code == 403
    assert sam.post("/hubspot/setup", headers=ORIGIN).status_code == 403
    assert "Users</a>" not in sam.get("/").text
    assert sam.get("/no-such-page").status_code == 404


def test_admins_manage_people_from_the_users_page(world):
    admin = world.client(ADMIN)
    added = admin.post("/admin/users/invite", data={"email": SAM, "role": "manager"}, headers=ORIGIN)
    assert "Added sam@example.test" in added.text
    sam = world.accounts.users.by_email(SAM)
    assert admin.post(f"/admin/users/{sam.id}/role", data={"role": "member"}, headers=ORIGIN).status_code == 200
    assert world.accounts.users.by_email(SAM).role == "member"
    admin.post(f"/admin/users/{sam.id}/bot-limit", data={"limit": "2"}, headers=ORIGIN)
    assert world.admin.accounts[sam.engine_user_id]["max_concurrent_bots"] == 2
    off = admin.post(f"/admin/users/{sam.id}/active", data={"active": ""}, headers=ORIGIN)
    assert "turned off" in off.text and not world.accounts.users.by_email(SAM).active
    page = admin.get("/admin/users").text
    assert "Recent activity" in page and "changed role" in page
    refused = admin.post(f"/admin/users/{world.accounts.users.by_email(ADMIN).id}/role", data={"role": "member"},
                         headers=ORIGIN)
    assert "at least one admin" in refused.text


def test_managers_read_the_team_but_only_admins_act_on_it(world):
    admin = world.client(ADMIN)
    world.service.analyze(world.operator_engine, 6)              # the admin's meeting, analysed
    world.accounts.invite(world.accounts.users.by_email(ADMIN), MAX, "manager")
    manager = world.client(MAX)
    assert manager.get("/digest").text.count("/meetings/6") == 0     # their own digest is empty
    team = manager.get("/digest?scope=team").text
    assert "whole team" in team and "/meetings/6" in team
    page = manager.get("/meetings/6").text
    assert "read only" in page and "/meetings/6/stop" not in page
    stop = manager.post("/meetings/6/stop", headers=ORIGIN, follow_redirects=False)
    assert "error=" in stop.headers["location"] and world.operator_engine.stopped is None
    sam = world.client(SAM)
    assert sam.get("/digest?scope=team").text.count("/meetings/6") == 0   # members can't widen it
    assert admin.post("/meetings/6/stop", headers=ORIGIN, follow_redirects=False).status_code == 303
    assert world.operator_engine.stopped == ("teams", "2908")


def test_an_admin_can_act_on_a_team_members_meeting(world):
    admin = world.client(ADMIN)
    sam = world.client(SAM)
    sams = world.engine_of(SAM)
    sams.rows = [dict(ROW, id=9, user_id=world.accounts.users.by_email(SAM).engine_user_id, native_meeting_id="77")]
    world.service.analyze(sams, 9)
    assert sam.get("/meetings/9").status_code == 200
    page = admin.get("/meetings/9").text
    assert "read only" not in page and "/meetings/9/analyze" in page and "/meetings/9/hubspot" in page
    admin.post("/meetings/9/stop", headers=ORIGIN)
    assert sams.stopped == ("teams", "77")


def test_the_background_analysis_runs_for_every_person(tmp_path):
    import threading

    from dialo_intel.web import create_app
    from fastapi.testclient import TestClient

    world = World(tmp_path)
    world.sign_in(ADMIN)
    passes = threading.Event()
    world.service.analyze_pending = lambda engines: passes.set() or []
    settings = world.settings.__class__(**{**world.settings.__dict__, "auto_analyze": True, "auto_analyze_every_s": 0})
    with TestClient(create_app(world.service, world.accounts, settings), base_url="http://127.0.0.1:3220"):
        assert passes.wait(5)                                   # the loop started and ran a pass
        loop = next(t for t in threading.enumerate() if t.name == "dialo-auto-analyze")
    loop.join(timeout=5)
    assert not loop.is_alive()                                  # and it stops with the app


def _sams_row(world, **changes):
    sam = world.accounts.users.by_email(SAM)
    row = {**ROW, "id": 40, "user_id": sam.engine_user_id, "status": "scheduled",
           "data": {"scheduled_at": "2026-12-07T10:30:00Z", "title": "Acme discovery", "calendar_managed": True}}
    return {**row, **changes}


ADMITTED = {"status": "completed", "start_time": "2026-12-07T10:26:00",
            "data": {"status_transition": [{"to": "awaiting_admission"}, {"to": "active"}]}}


def test_everyone_in_a_meeting_can_open_its_recording(world):
    world.client(ADMIN)
    world.service.analyze(world.operator_engine, 6)                   # the admin recorded and analysed it
    world.service.store.remember_meetings(world.operator_engine.rows)
    sam = world.client(SAM)
    world.engine_of(SAM).rows = [_sams_row(world, **ADMITTED)]        # Sam's own notetaker was let in too
    listing = sam.get("/").text
    assert "/meetings/6" in listing and "Recorded by admin" in listing
    page = sam.get("/meetings/6")
    assert page.status_code == 200 and "read only" in page.text and "Recorded by admin" in page.text
    assert sam.get("/meetings/6/recording").content == b"OGG!"
    stop = sam.post("/meetings/6/stop", headers=ORIGIN, follow_redirects=False)
    assert "error=" in stop.headers["location"] and world.operator_engine.stopped is None


def test_another_occurrence_of_a_recurring_meeting_stays_private(world):
    world.client(ADMIN)
    world.service.store.remember_meetings(world.operator_engine.rows)
    sam = world.client(SAM)
    world.engine_of(SAM).rows = [_sams_row(world, data={"scheduled_at": "2026-12-14T10:30:00Z", "calendar_managed": True})]
    assert "/meetings/6" not in sam.get("/").text
    assert sam.get("/meetings/6").status_code == 404
    world.engine_of(SAM).rows = [_sams_row(world, native_meeting_id="other")]                        # another call
    assert sam.get("/meetings/6").status_code == 404


def test_an_engine_outage_is_not_reported_as_a_missing_meeting(world):
    admin = world.client(ADMIN)
    world.operator_engine.down = True
    page = admin.get("/meetings/6")
    assert page.status_code == 502 and "Cannot reach" in page.text


def test_a_hand_made_meeting_row_is_no_proof_of_being_there(world):
    world.client(ADMIN)
    world.service.store.remember_meetings(world.operator_engine.rows)
    sam = world.client(SAM)
    planted = _sams_row(world, data={"scheduled_at": "2026-12-07T10:30:00Z"})     # same link and time, typed in
    world.engine_of(SAM).rows = [planted]
    assert sam.get("/meetings/6").status_code == 404
    world.engine_of(SAM).rows = [_sams_row(world, status="completed", start_time="2026-12-07T10:26:00", data={})]
    assert sam.get("/meetings/6").status_code == 404                                   # no sign it was ever let in
    world.engine_of(SAM).rows = [_sams_row(world, **ADMITTED)]
    assert sam.get("/meetings/6").status_code == 200                                   # his own notetaker was there
