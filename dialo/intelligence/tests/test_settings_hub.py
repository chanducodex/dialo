"""The Settings hub (/settings): one card per settings page, your own first, the admin tools only for admins (the
same permission each page checks), and the ⌘K palette still finds every one of them."""
import re

import pytest

from dialo_intel.web_common import SETTINGS, settings_groups, settings_items
from tests.fakes import World

ADMIN, SAM = "admin@example.test", "sam@example.test"
PERSONAL = ["/profile", "/connections", "/calendar", "/emails#preferences", "/settings/mcp"]
ADMIN_ONLY = ["/admin/users", "/admin/live", "/settings/context", "/settings/fields", "/settings/trackers",
              "/settings/ai", "/admin/health",
              "/admin/audit", "/settings/alerts", "/settings/recording-policy", "/settings/retention"]


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def cards(html: str) -> list[str]:
    return re.findall(r'<a class="hub-card" href="([^"]+)">', html)


def groups(html: str) -> list[str]:
    return re.findall(r'<h2 id="hub-[a-z]+">([^<]+)</h2>', html)


def palette_pages(html: str) -> list[str]:
    template = re.search(r'<template id="palette-pages">(.*?)</template>', html, re.S).group(1)
    return re.findall(r'<a href="([^"]+)" data-group="Settings">', template)


def test_admins_see_their_own_settings_then_the_admin_tools(world):
    page = world.client(ADMIN).get("/settings")
    assert page.status_code == 200
    assert groups(page.text) == ["Your settings", "Admin"]
    assert cards(page.text) == PERSONAL + ADMIN_ONLY
    assert "Profile and API keys" in page.text                     # API keys live on Profile, for admins


def test_members_see_only_their_own_settings(world):
    world.client(ADMIN)
    page = world.client(SAM).get("/settings").text
    assert groups(page) == ["Your settings"] and cards(page) == PERSONAL
    assert "Profile and API keys" not in page and ">Admin<" not in page
    for path in ADMIN_ONLY:
        assert path not in page, path


def test_every_admin_card_is_a_page_members_are_refused(world):
    """The hub hides a card exactly when its page would refuse the person."""
    world.client(ADMIN)
    sam = world.client(SAM)
    for path in ADMIN_ONLY:
        assert sam.get(path, follow_redirects=False).status_code == 403, path
    for path in PERSONAL:
        assert sam.get(path.split("#")[0], follow_redirects=False).status_code == 200, path


def test_the_hub_needs_a_session(world):
    response = world.client().get("/settings", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"].startswith("/login")


def test_every_page_that_left_the_side_menu_is_on_the_hub(world):
    """Connections, AI fields, Users, Live notetakers, AI models, System health and MCP were menu lines; each is
    still one click from Settings."""
    hub = cards(world.client(ADMIN).get("/settings").text)
    for path in ("/connections", "/settings/fields", "/admin/users", "/admin/live", "/settings/ai", "/admin/health",
                 "/settings/mcp", "/profile"):
        assert path in hub, path


def test_the_palette_finds_every_settings_page_the_person_may_open(world):
    admin = palette_pages(world.client(ADMIN).get("/home").text)
    assert admin[:len(PERSONAL + ADMIN_ONLY)] == PERSONAL + ADMIN_ONLY and "/account/password" in admin
    sam = palette_pages(world.client(SAM).get("/home").text)
    assert not set(ADMIN_ONLY) & set(sam) and set(PERSONAL) <= set(sam)


def test_the_palette_script_reads_the_settings_pages():
    from dialo_intel.web_common import HERE
    script = (HERE / "static" / "palette.js").read_text(encoding="utf-8")
    assert 'getElementById("palette-pages")' in script and ".content.querySelectorAll" in script
    assert "innerHTML" not in script                                # labels are set with textContent only


class Person:
    """Just enough of a user for the hub: what it may do."""

    def __init__(self, *permissions):
        self.permissions = set(permissions)

    def can(self, permission):
        return permission in self.permissions


def test_a_card_needs_the_permission_its_page_checks():
    nobody = settings_items(Person())
    assert [i["path"] for i in nobody] == [p for p, _l, _i, need, _g, _a in SETTINGS if need is None]
    assert "/calendar" not in [i["path"] for i in nobody]           # calendar.own
    calendar = [i["path"] for i in settings_items(Person("calendar.own"))]
    assert "/calendar" in calendar and "/admin/users" not in calendar
    assert [g["key"] for g in settings_groups(Person("calendar.own", "users.manage"))] == ["personal", "admin"]
    assert [g["key"] for g in settings_groups(Person())] == ["personal"]
