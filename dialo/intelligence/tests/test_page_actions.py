"""One clear action per screen, the rarely used ones behind "⋯" or folded, and every one of them still there."""
import re
from html import unescape

import pytest

from tests.fakes import World

ADMIN, SAM = "admin@example.test", "sam@example.test"


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def header_of(html: str) -> str:
    return re.search(r'<div class="row page-actions">(.*?)</details>\s*</div>', html, re.S).group(1)


def menu_of(html: str, cls: str = "actions-menu") -> str:
    return re.search(rf'<details class="drop {cls}">(.*?)</details>', html, re.S).group(1)


def test_a_meeting_with_notes_has_share_first_and_the_rest_behind_more(world):
    world.service.analyze(world.operator_engine, 6)
    html = world.client(ADMIN).get("/meetings/6").text
    head = header_of(html)
    assert re.search(r'<a class="btn" href="/meetings/6/share"><svg[^>]*>.*?</svg>Share</a>', head)   # the one primary action
    menu = menu_of(html)
    assert 'aria-label="More actions"' in menu
    for needle in ('href="/meetings/6/transcript.txt"', 'action="/meetings/6/analyze"', "Re-analyse",
                   'action="/meetings/6/private"', "Make private", 'href="#manage"'):
        assert needle in menu, needle
    before_menu = head.split('<details class="drop actions-menu">')[0]
    assert "Re-analyse" not in before_menu and "Make private" not in before_menu and "Download" not in before_menu
    assert '<details id="manage">' in html and 'action="/meetings/6/rename"' in html and 'action="/meetings/6/delete"' in html


def test_a_meeting_without_notes_offers_analyse_first(world):
    head = header_of(world.client(ADMIN).get("/meetings/6").text)
    assert "Analyse with Dialo AI" in head.split('<details class="drop actions-menu">')[0]
    assert re.search(r'<a class="btn ghost" href="/meetings/6/share"><svg[^>]*>.*?</svg>Share</a>', head)


def test_the_meeting_chat_tab_is_not_confused_with_ask_ai(world):
    world.operator_engine.chat = [{"sender": "Ana", "text": "Link to the deck?", "timestamp": "2026-12-07T10:30:00Z"}]
    html = world.client(ADMIN).get("/meetings/6").text
    tab = re.search(r'<button type="button" role="tab" data-tab="chat"[^>]*>([^<]+)<', html).group(1)
    assert tab.strip() == "Meeting chat"


def test_chat_and_quick_ask_are_one_entry_with_a_switch(world):
    admin = world.client(ADMIN)
    for path, on in (("/chat", "Chat"), ("/ask", "Quick ask")):
        html = admin.get(path).text
        switch = re.search(r'<nav class="ai-switch" aria-label="Dialo AI">(.*?)</nav>', html, re.S).group(1)
        assert 'href="/chat"' in switch and 'href="/ask"' in switch
        assert re.search(rf'class="on" aria-current="page">{on}</a>', switch), path
    chat = admin.get("/chat").text                    # files sit in the Context panel, not in the conversation's way
    assert '<aside class="chat-context" id="chat-context"' in chat and 'action="/chat/attach"' in chat


def test_developer_sections_are_folded_but_present(world):
    admin = world.client(ADMIN)
    profile = admin.get("/profile").text
    assert '<details class="card fold" id="webhook">' in profile and 'action="/profile/webhook"' in profile
    assert '<details class="card fold" id="api-keys">' in profile and 'action="/profile/keys"' in profile
    assert 'href="/account/password"' in profile and 'href="/emails#preferences"' in profile
    connections = admin.get("/connections").text
    assert '<details class="card fold" id="dialo-settings">' in connections and "Notetaker name" in connections
    emails = admin.get("/emails").text
    for fold in ("style", "automatic", "sent"):
        assert f'<details class="card fold" id="{fold}">' in emails, fold
    assert '<div class="card" id="preferences">' in emails                     # what you receive stays open


def test_folded_sections_keep_a_heading_for_screen_readers(world):
    profile = world.client(ADMIN).get("/profile").text
    for title, fold in (("Webhook", "webhook"), ("API keys", "api-keys")):
        assert re.search(rf'<h2 class="sr-only">{title}</h2>\s*<details class="card fold" id="{fold}"', profile), title
    assert "<summary><h2>" not in profile


def test_the_workspace_tools_are_behind_more(world):
    html = world.client(ADMIN).get("/workspace").text
    menu = menu_of(html)
    for path in ('href="/workspace/manage"', 'href="/workspace/about', 'href="/workspace/join"'):
        assert path in menu, path


def test_the_frame_never_replaces_a_pages_own_variables(world, monkeypatch):
    """base.html keeps its working names to itself: the commit view passes `here` (the link that closes the
    commit) and must get its own value back, not the frame's."""
    from dialo_intel import web_workspace
    from tests.test_workspace import FakeWorkspace
    monkeypatch.setattr(web_workspace, "client_for", lambda settings, user: FakeWorkspace())
    html = world.client(ADMIN).get("/workspace?commit=fef859a").text
    close = re.search(r'<a class="x" href="([^"]*)" aria-label="Close the commit">', html).group(1)
    assert close.startswith("/workspace"), close
    from dialo_intel.web_common import HERE
    base = (HERE / "templates" / "base.html").read_text(encoding="utf-8")
    assert not re.search(r"{%-?\s*set\s", base)                    # names in the frame live in {% with %} only


def test_a_missing_page_offers_a_way_on(world):
    page = world.client(ADMIN).get("/no-such-page")
    assert page.status_code == 404
    assert "That page doesn't exist." in unescape(page.text) and 'href="/home">Go home</a>' in page.text
