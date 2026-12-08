"""Every signed-in page shares one content width: the screen's, up to a cap, with comfortable gutters that shrink
with the screen. Long prose keeps a readable line length inside its card. Chat fills the window."""
import re

import pytest

from dialo_intel.web_common import HERE
from tests.fakes import World

ADMIN = "admin@example.test"


def css(name: str) -> str:
    return (HERE / "static" / name).read_text(encoding="utf-8")


def main_classes(html: str) -> list[str]:
    return re.search(r'<main class="([^"]+)"', html).group(1).split()


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


@pytest.mark.parametrize("path", ["/home", "/", "/meetings/6", "/accounts", "/analytics", "/digest", "/calendar",
                                  "/settings", "/profile", "/connections", "/admin/users", "/admin/live", "/emails",
                                  "/routines", "/ask", "/no-such-page"])
def test_every_page_shares_the_one_content_width(world, path):
    assert main_classes(world.client(ADMIN).get(path).text) == ["content"], path


def test_no_template_asks_for_a_width_of_its_own():
    for template in (HERE / "templates").glob("*.html"):
        text = template.read_text(encoding="utf-8")
        if "{% block content_class %}" in text:
            assert template.name in ("base.html", "chat.html"), template.name    # base.html declares the block


def test_chat_fills_the_window(world):
    assert main_classes(world.client(ADMIN).get("/chat").text) == ["content", "chat-page"]


def test_the_content_width_has_a_cap_and_gutters_that_shrink_with_the_screen():
    rule = re.search(r"\n\.content \{([^}]*)\}", css("dialo.css")).group(1)
    assert 1680 <= int(re.search(r"max-width:(\d+)px", rule).group(1)) <= 1800
    assert 24 <= int(re.search(r"padding:0 (\d+)px", rule).group(1)) <= 32
    responsive = css("responsive.css")
    for gutter in (24, 16, 12):
        assert re.search(rf"\.content \{{ padding:0 {gutter}px", responsive), gutter


def test_long_prose_keeps_a_readable_line_length():
    dialo = css("dialo.css")
    width = re.search(r"--measure:(\d+)ch", dialo)
    assert width and 60 <= int(width.group(1)) <= 80
    rule = re.search(r":is\(([^)]*)\) \{ max-width:var\(--measure\); \}", dialo)
    for prose in (".md", ".acct-answer", ".reply", ".card > p", "blockquote", ".seg p"):
        assert prose in rule.group(1), prose
