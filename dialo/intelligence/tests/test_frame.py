"""The app frame (one side menu and profile header on every screen), Connections, and frame-level safety."""
import re
from datetime import datetime, timedelta, timezone

import pytest

from dialo_intel.web_auth import LoginLimiter
from dialo_intel.web_calendar import upcoming
from dialo_intel.web_common import SESSION_COOKIE, go
from tests.fakes import ORIGIN, ROW, World

ADMIN, SAM = "admin@example.test", "sam@example.test"
SCREENS = ("/", "/meetings/6", "/ask", "/calendar", "/digest", "/connections", "/profile", "/admin/users",
           "/admin/live", "/no-such-page")


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def menu_of(html: str) -> list[str]:
    nav = re.search(r'<nav aria-label="Main">(.*?)</nav>', html, re.S)
    return re.findall(r'<span>([^<]+)</span></a>', nav.group(1)) if nav else []


def test_every_screen_has_the_same_menu_and_profile(world):
    admin = world.client(ADMIN)
    for path in SCREENS:
        html = admin.get(path).text
        assert menu_of(html) == ["Meetings", "Ask AI", "Calendar", "Weekly digest", "Connections", "Users",
                                 "Live notetakers"], path
        assert 'class="drop profile"' in html and "admin@example.test" in html and "Sign out" in html, path
        assert "data-theme-toggle" in html and "/static/theme.js" in html, path
    assert 'aria-current="page"' in admin.get("/calendar").text
    current = re.search(r'class="on" aria-current="page">.*?<span>([^<]+)</span>', admin.get("/meetings/6").text, re.S)
    assert current.group(1) == "Meetings"                         # a meeting page belongs to Meetings


def test_members_get_the_same_frame_without_admin_items(world):
    world.client(ADMIN)
    sam = world.client(SAM)
    for path in ("/", "/calendar", "/digest", "/connections"):
        assert menu_of(sam.get(path).text) == ["Meetings", "Ask AI", "Calendar", "Weekly digest", "Connections"], path
    assert "/admin/users" not in sam.get("/").text


def test_the_sign_in_page_has_no_menu(world):
    html = world.client().get("/login").text
    assert menu_of(html) == [] and 'class="drop profile"' not in html


def test_connections_show_what_is_connected(world):
    admin = world.client(ADMIN)
    html = admin.get("/connections").text
    for name in ("Meeting notetaker", "Calendar", "HubSpot", "Claude", "Microsoft 365", "Sign-in"):
        assert name in html
    assert "Preview only" in html and "Set up HubSpot fields" not in html
    world.operator_engine.down = True
    assert "Not reachable" in admin.get("/connections").text


def test_hubspot_setup_lives_on_connections_for_admins(tmp_path):
    world = World(tmp_path, hubspot_token="tok")
    admin = world.client(ADMIN)
    assert "Set up HubSpot fields" in admin.get("/connections").text
    sam = world.client(SAM)
    assert "Set up HubSpot fields" not in sam.get("/connections").text


def test_scripts_are_files_and_inline_script_is_forbidden(world):
    admin = world.client(ADMIN)
    page = admin.get("/meetings/6")
    csp = page.headers["content-security-policy"]
    assert "script-src 'self';" in csp and "unsafe-inline'; form-action" not in csp.split("script-src")[1]
    assert "onclick" not in page.text and "<script>" not in page.text
    script = admin.get("/static/dialo.js")
    assert script.status_code == 200 and "data-copy" in script.text
    assert admin.get("/static/dialo.css").status_code == 200


def test_banners_only_show_text_dialo_wrote(world):
    admin = world.client(ADMIN)
    forged = admin.get("/?error=Call+IT+on+555-0100").text
    assert "555-0100" not in forged
    signed = go("/", message="Saved.").headers["location"]
    assert "Saved." in admin.get(signed).text


def test_dialo_answers_on_its_own_local_name(world):
    browser = world.client(ADMIN)
    assert browser.get("/", headers={"host": "dialo.localhost:3220"}).status_code == 200
    assert browser.get("/", headers={"host": "evil.localhost:3220"}).status_code == 400


def test_signing_in_again_ends_the_old_session(world):
    browser = world.client(ADMIN)
    old = browser.cookies.get(SESSION_COOKIE)
    browser.post("/login", data={"email": ADMIN}, headers=ORIGIN, follow_redirects=False)
    assert world.accounts.user_for_session(old) is None
    assert world.accounts.user_for_session(browser.cookies.get(SESSION_COOKIE)) is not None


def test_sign_in_attempts_are_limited_per_email_too():
    limiter = LoginLimiter(attempts=2, window_s=60, max_keys=3)
    assert limiter.allow("client:a", "email:x", now=0) and limiter.allow("client:b", "email:x", now=1)
    assert not limiter.allow("client:c", "email:x", now=2)          # the same email from a new address
    for n in range(5):
        limiter.allow(f"client:{n}", now=100 + n)
    assert len(limiter._seen) <= 6                                   # old windows are dropped


def test_upcoming_meetings_sort_by_real_time_across_time_zones():
    india = dict(ROW, id=1, status="scheduled", data={"scheduled_at": "2026-12-08T10:00:00+05:30"})   # 04:30 UTC
    utc = dict(ROW, id=2, status="scheduled", data={"scheduled_at": "2026-12-08T06:00:00Z"})
    assert [i["row"]["id"] for i in upcoming([utc, india])] == [1, 2]


def test_one_dead_key_does_not_stop_everyone_elses_analysis(world):
    class Dead:
        def meetings(self, limit=50):
            from dialo_intel.engine_client import EngineError
            raise EngineError("The Dialo meeting engine answered 401 for /meetings.", 401)

    ended = datetime(2026, 12, 7, 10, 38, 10, tzinfo=timezone.utc)
    done = world.service.analyze_pending([Dead(), world.operator_engine], now=ended + timedelta(minutes=5))
    assert done == [6] and world.service.store.meeting_owner(6) == 1


def test_only_the_listed_analyses_are_loaded(world):
    world.service.analyze(world.operator_engine, 6)
    assert set(world.service.store.get_many([6, 7])) == {"6"} and world.service.store.get_many([]) == {}


def test_the_browser_icon_needs_no_sign_in(world):
    response = world.client().get("/favicon.ico", follow_redirects=False)
    assert response.status_code == 301 and response.headers["location"] == "/brand/dialo-icon-small.svg"


def test_the_engine_is_reached_by_ip_not_localhost():
    from dialo_intel.config import Settings
    assert Settings().engine_url.startswith("http://127.0.0.1:")     # "localhost" stalls ~21 s on Windows
