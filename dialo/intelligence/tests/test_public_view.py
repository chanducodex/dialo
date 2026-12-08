"""Sharing through the app: grants to colleagues, the link manager, and the public /s/<token> page."""
import logging
import re
from html import unescape

import pytest

from dialo_intel import web, web_share
from dialo_intel.web_common import Pages, make_templates
from dialo_intel.web_meetings import MeetingAccess
from dialo_intel.web_share import RedactShareTokens, share_router
from tests.fakes import ORIGIN, World

ADMIN, SAM, OUTSIDER = "admin@example.test", "sam@example.test", "pat@other.test"


class _Public(set):
    """PUBLIC_PATHS plus the /s/ prefix, as web.py does once share links are wired in."""

    def __contains__(self, path):
        return set.__contains__(self, path) or str(path).startswith("/s/")


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path)
    if not any(getattr(route, "path", "") == "/s/{token}" for route in w.app.routes):
        monkeypatch.setattr(web, "PUBLIC_PATHS", _Public(web.PUBLIC_PATHS))
        w.app.include_router(share_router(w.service, w.accounts, w.settings, Pages(make_templates()),
                                          MeetingAccess(w.service, w.accounts)))
    return w


def make_link(browser, **form):
    data = {"days": "7", "show_recording": "on", **form}
    done = browser.post("/meetings/6/share/link", data=data, headers=ORIGIN, follow_redirects=False)
    assert done.status_code == 303, done.text
    assert "/s/" not in done.headers["location"]                     # the token never travels in a URL
    page = browser.get(done.headers["location"]).text
    return re.search(r"/s/([A-Za-z0-9_-]{40,})", page).group(1)


# ---- colleagues --------------------------------------------------------------------------------------
def test_sharing_with_a_colleague_grants_and_revokes_read_access(world):
    admin = world.client(ADMIN)
    admin.get("/")                                                    # Dialo remembers the meeting
    sam = world.client(SAM)
    assert sam.get("/meetings/6").status_code == 404
    sam_id = world.accounts.users.by_email(SAM).id
    admin.post("/meetings/6/share/grant", data={"user_id": str(sam_id)}, headers=ORIGIN)
    assert sam.get("/meetings/6").status_code == 200 and "/meetings/6" in sam.get("/").text
    assert SAM in unescape(admin.get("/meetings/6/share").text)
    admin.post(f"/meetings/6/share/grant/{sam_id}/revoke", headers=ORIGIN)
    assert sam.get("/meetings/6").status_code == 404


def test_only_the_owner_or_an_admin_manages_sharing(world):
    world.client(ADMIN).get("/")
    sam = world.client(SAM)
    assert sam.get("/meetings/6/share").status_code == 404
    refused = sam.post("/meetings/6/share/link", data={"days": "7"}, headers=ORIGIN)
    assert refused.status_code == 404 and world.client(ADMIN).get("/meetings/6/share").status_code == 200


# ---- links -------------------------------------------------------------------------------------------
def test_a_new_link_is_shown_once_and_opens_without_signing_in(world):
    admin = world.client(ADMIN)
    token = make_link(admin)
    assert f"/s/{token}" not in admin.get("/meetings/6/share").text      # shown once
    public = world.client()
    page = public.get(f"/s/{token}")
    assert page.status_code == 200 and "Our CAQH backlog is hurting us" in page.text
    assert 'name="robots"' in page.text and "noindex" in page.headers["x-robots-tag"]
    assert "Lead score" not in page.text and "Sign out" not in page.text and "@" not in re.sub(r"<[^>]+>", "", page.text)
    assert f'src="/s/{token}/recording"' in page.text
    media = public.get(f"/s/{token}/recording")
    assert media.status_code == 200 and media.content == b"OGG!" and media.headers["content-type"].startswith("audio/")
    assert "content-disposition" not in media.headers
    assert public.get(f"/s/{token}/recording?download=1").status_code == 403
    assert "1 open" in admin.get("/meetings/6/share").text                # the open was counted


def test_transcript_only_links_hide_the_recording(world):
    token = make_link(world.client(ADMIN), show_recording="")
    public = world.client()
    assert "/recording" not in public.get(f"/s/{token}").text
    assert public.get(f"/s/{token}/recording").status_code == 404


def test_downloads_only_when_allowed(world):
    token = make_link(world.client(ADMIN), allow_download="on")
    public = world.client()
    got = public.get(f"/s/{token}/recording?download=1")
    assert got.status_code == 200 and "attachment" in got.headers["content-disposition"]
    text = public.get(f"/s/{token}/transcript.txt")
    assert text.status_code == 200 and "CAQH" in text.text


def test_password_links_ask_first(world):
    token = make_link(world.client(ADMIN), password="blue harbour 42")
    public = world.client()
    asked = public.get(f"/s/{token}")
    assert "Password" in asked.text and "CAQH" not in asked.text
    assert public.get(f"/s/{token}/recording").status_code == 403
    wrong = public.post(f"/s/{token}", data={"password": "nope"}, headers=ORIGIN)
    assert "incorrect" in wrong.text and "CAQH" not in wrong.text
    public.post(f"/s/{token}", data={"password": "blue harbour 42"}, headers=ORIGIN)
    assert "CAQH" in public.get(f"/s/{token}").text


def test_restricted_links_need_a_listed_signed_in_person(world):
    token = make_link(world.client(ADMIN), restrict="example.test")
    anonymous = world.client().get(f"/s/{token}", follow_redirects=False)
    assert anonymous.status_code == 303 and anonymous.headers["location"].startswith("/login")
    assert "CAQH" in world.client(SAM).get(f"/s/{token}").text
    outsider = world.client(OUTSIDER).get(f"/s/{token}")
    assert outsider.status_code == 403 and "CAQH" not in outsider.text


def test_revoked_and_unknown_links_are_gone(world):
    admin = world.client(ADMIN)
    token = make_link(admin)
    page = admin.get("/meetings/6/share").text
    link_id = re.search(r'/share/link/(\d+)/revoke', page).group(1)
    admin.post(f"/meetings/6/share/link/{link_id}/revoke", headers=ORIGIN)
    public = world.client()
    assert public.get(f"/s/{token}").status_code == 404
    assert public.get("/s/not-a-real-token").status_code == 404


def test_a_deleted_meeting_ends_its_links(world):
    token = make_link(world.client(ADMIN))
    world.operator_engine.rows = []                                   # the meeting is gone from the engine
    assert world.client().get(f"/s/{token}").status_code == 404


def test_clips_show_only_their_part(world):
    """The transcript side of a clip. Its recording (cut on the server) is covered in test_share_clips.py."""
    inside = make_link(world.client(ADMIN), clip_start="0.5", clip_end="5", show_recording="")
    page = world.client().get(f"/s/{inside}")
    assert "CAQH" in page.text and "/recording" not in page.text and "#t=" not in page.text
    outside = make_link(world.client(ADMIN), clip_start="10", clip_end="20", show_recording="")
    assert "CAQH" not in world.client().get(f"/s/{outside}").text


def test_bad_link_options_are_explained(world):
    admin = world.client(ADMIN)
    bad = admin.post("/meetings/6/share/link", data={"days": "3"}, headers=ORIGIN)
    assert "1, 7, 30 or 90 days" in unescape(bad.text)
    bad = admin.post("/meetings/6/share/link", data={"days": "7", "restrict": "not an address"}, headers=ORIGIN)
    assert "email addresses or domains" in unescape(bad.text)


def test_public_pages_are_rate_limited(world, monkeypatch):
    monkeypatch.setattr(web_share, "VIEWS", web_share.LoginLimiter(attempts=3, window_s=60))
    public = world.client()
    codes = [public.get("/s/whatever").status_code for _ in range(5)]
    assert codes[-1] == 429


def test_access_logs_never_show_link_tokens():
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                               ("1.2.3.4:5", "GET", "/s/abcDEF_123-xyz/recording?download=1", "1.1", 200), None)
    assert RedactShareTokens().filter(record) and "abcDEF" not in record.getMessage() and "/s/…" in record.getMessage()


def test_the_meeting_page_offers_share_and_clips_to_its_owner_only(world):
    admin = world.client(ADMIN)
    page = admin.get("/meetings/6").text
    assert 'href="/meetings/6/share"' in page and 'data-clip-mark="start"' in page
    sam = world.client(SAM)
    admin.post("/meetings/6/share/grant", data={"user_id": str(world.accounts.users.by_email(SAM).id)}, headers=ORIGIN)
    read_only = sam.get("/meetings/6").text
    assert "Our CAQH backlog" in read_only
    assert 'href="/meetings/6/share"' not in read_only and "data-clip-mark" not in read_only
