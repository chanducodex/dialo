"""Phones and accessibility: tables that read on a 390 px screen, 40 px tap targets, filters behind one button, tabs that
scroll and use the keyboard, one H1 per page, named fields, readable muted text and a way past the side menu."""
import re
import shutil
import subprocess

import pytest

from dialo_intel import web_workspace
from dialo_intel.web_common import HERE
from tests.fakes import World
from tests.test_workspace_manage import FakeManaged

ADMIN = "admin@example.test"
STATIC = HERE / "static"
TEMPLATES = HERE / "templates"


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A Dialo whose workspace pages read a fake workspace, so no page depends on a meeting engine being up."""
    workspace = FakeManaged()
    monkeypatch.setattr(web_workspace, "client_for", lambda settings, user: workspace)
    return World(tmp_path)


def text(*parts) -> str:
    return (HERE.joinpath(*parts)).read_text(encoding="utf-8")


def rule(css: str, selector: str) -> str:
    """The declarations of the first rule whose selector list is exactly `selector`."""
    match = re.search(r"(?:^|[}\n])\s*" + re.escape(selector) + r"\s*\{([^}]*)\}", css)
    assert match, selector
    return match.group(1)


# ---- contrast ---------------------------------------------------------------------------------------------------
def luminance(hex_color: str) -> float:
    r, g, b = (int(hex_color.lstrip("#")[i:i + 2], 16) / 255 for i in (0, 2, 4))
    f = lambda v: v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4  # noqa: E731
    return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b)


def contrast(a: str, b: str) -> float:
    hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def tokens(block: str) -> dict[str, str]:
    return dict(re.findall(r"--([a-z-]+):\s*(#[0-9A-Fa-f]{6})", block))


def themes() -> dict[str, dict[str, str]]:
    css = text("static", "dialo.css")
    light = tokens(re.search(r"^:root \{([^}]*)\}", css, re.M).group(1))
    dark = {**light, **tokens(re.search(r':root\[data-theme="dark"\] \{([^}]*)\}', css).group(1))}
    return {"light": light, "dark": dark}


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_muted_and_tone_text_reaches_4_5_on_every_surface_it_sits_on(theme):
    t = themes()[theme]
    for surface in ("card", "paper", "hover", "pill", "code"):
        assert contrast(t["grey"], t[surface]) >= 4.5, (theme, "grey on", surface)
    for tone in ("ok", "warn", "bad"):
        for surface in (tone + "-soft", "card", "pill"):
            assert contrast(t[tone], t[surface]) >= 4.5, (theme, tone, "on", surface)
    assert contrast(t["accent"], t["accent-soft"]) >= 4.5 and contrast(t["accent"], t["card"]) >= 4.5


def test_the_darkest_heat_cell_has_readable_text_in_dark_mode():
    css = text("static", "dialo.css")
    dark = rule(css, ':root[data-theme="dark"] .heat4')
    fill = themes()["dark"]["ok"]
    ink = re.search(r"color:\s*(#[0-9A-Fa-f]{6})", dark).group(1)
    assert contrast(ink, fill) >= 4.5
    for level, tone in (("heat0", "bad"), ("heat1", "warn"), ("heat3", "ok")):             # the pale cells keep their tone
        assert contrast(themes()["dark"][tone], themes()["dark"][tone + "-soft"]) >= 4.5, level


# ---- one way past the side menu -------------------------------------------------------------------------------------
def test_every_page_starts_with_a_skip_link_to_the_main_content(world):
    html = world.client(ADMIN).get("/home").text
    body = html.split("<body", 1)[1]
    link = re.search(r'<a class="skip-link" href="#main">Skip to content</a>', body)
    assert link and link.start() < body.index('<aside class="side"')                       # first thing a Tab reaches
    assert re.search(r'<main class="content[^"]*" id="main" tabindex="-1">', body)           # where it lands
    signed_out = world.client().get("/login").text
    assert 'class="skip-link" href="#main"' in signed_out and '<main id="main"' in signed_out
    css = text("static", "dialo.css")
    assert ".skip-link:focus" in css and "position:absolute" in rule(css, ".skip-link")


# ---- one H1 per page ----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("path", ["/home", "/", "/meetings/6", "/accounts", "/analytics", "/emails", "/emails/weekly/manager",
                                  "/workspace", "/workspace/about", "/admin/users", "/digest", "/calendar", "/routines",
                                  "/skills", "/search", "/chat", "/settings", "/profile"])
def test_every_page_has_exactly_one_h1(world, path):
    page = world.client(ADMIN).get(path)
    assert page.status_code == 200 and len(re.findall(r"<h1[ >]", page.text)) == 1, path


def test_markdown_in_a_workspace_file_never_adds_an_h1():
    from dialo_intel.workspace_view import render_markdown
    html = str(render_markdown("# Acme Corp\n## Contacts\n### Jane", []))
    assert "<h1" not in html and '<h2 class="md-h1">Acme Corp</h2>' in html and '<h3 class="md-h2">Contacts</h3>' in html
    css = text("static", "dialo.css")
    assert ".md .md-h1" in css and ".md .md-h2" in css and ".md .md-h3" in css


# ---- named fields -------------------------------------------------------------------------------------------------
def test_the_users_invite_fields_have_names(world):
    html = world.client(ADMIN).get("/admin/users").text
    invite = re.search(r'<form method="post" action="/admin/users/invite".*?</form>', html, re.S).group(0)
    assert re.search(r'<input type="email" name="email"[^>]*aria-label="Email address"', invite)
    assert re.search(r'<select name="role"[^>]*aria-label="Role"', invite)


def test_the_profile_fields_have_names(world):
    html = world.client(ADMIN).get("/profile").text
    assert re.search(r'<input type="text" name="secret"[^>]*aria-label="Signing secret"', html)
    assert re.search(r'<input type="text" name="label"[^>]*aria-label="What the key is for"', html)


def test_fields_named_only_by_their_placeholder_get_that_as_their_name():
    script = text("static", "frame.js")
    assert "placeholder" in script and 'setAttribute("aria-label"' in script and "dialo:live-updated" in script


# ---- tabs ---------------------------------------------------------------------------------------------------------
def test_tabs_are_a_real_tablist_with_the_keyboard():
    script = text("static", "dialo.js")
    for needle in ('"aria-controls"', '"aria-labelledby"', '"tabindex"', "ArrowRight", "ArrowLeft", "Home", "End",
                   '"tablist"', '"tabpanel"'):
        assert needle in script, needle
    assert "scrollTo" in script                                                              # the active tab stays in view


def test_the_meeting_tabs_scroll_with_an_edge_fade():
    css = text("static", "responsive.css")
    assert re.search(r"\.tabs\[data-more-right\][^{]*\{[^}]*mask-image", css)
    assert re.search(r"\.tabs\[data-more-left\][^{]*\{[^}]*mask-image", css)
    assert "overflow-x:auto" in rule(css, ".tabs") or "overflow-x:auto" in css.split(".tabs {", 1)[1].split("}", 1)[0]
    script = text("static", "dialo.js")
    assert "data-more-right" in script and "data-more-left" in script


# ---- tables on a phone --------------------------------------------------------------------------------------------
def test_the_frame_script_turns_wide_tables_into_cards_and_labels_every_cell():
    script = text("static", "frame.js")
    for needle in ("stackTables", '"stack"', "data-label", "stack-head", '"cell"', '"columnheader"', '"rowgroup"',
                   "data-no-stack", "scroll-hint"):
        assert needle in script, needle


def test_each_cards_value_sits_in_one_box_beside_its_name():
    script = text("static", "frame.js")
    assert '"cell-v"' in script and "data-empty" in script
    css = text("static", "responsive.css")
    assert re.search(r"^\.cell-v \{ display:contents; \}", css, re.M)                          # no box on a wide screen
    assert "table.stack td > .cell-v { display:block" in css


def test_cards_show_each_cell_with_its_column_name():
    css = text("static", "responsive.css")
    phone = css.split("@media (max-width: 600px) {", 1)[1]
    assert "table.stack tr" in phone and "attr(data-label)" in phone and "table.stack tr.stack-head" in phone
    assert "white-space:normal" in phone                                                  # the tables' nowrap goes
    assert ":not(.stack)" in phone                                                         # the first-column minimum is for scrolling tables


def test_tables_that_still_scroll_keep_the_name_column_and_say_so():
    css = text("static", "responsive.css")
    assert re.search(r"\.table-scroll:not\(\[data-fits\]\) > table:not\(\.stack\) :is\(th, td\):first-child \{[^}]*position:sticky; left:0", css)
    assert ".scroll-hint" in css and re.search(r"\.table-scroll\[data-more-right\][^{]*\{[^}]*mask-image", css)


# ---- filters ------------------------------------------------------------------------------------------------------
def test_filter_stacks_fold_behind_one_filters_button_on_a_phone():
    script = text("static", "frame.js")
    for needle in ("foldFilters", "filters-fold", '"Filters"', "(max-width: 600px)", "form.filters"):
        assert needle in script, needle
    css = text("static", "responsive.css")
    assert "details.filters-fold" in css and "display:contents" in css
    assert "filters-fold > summary" in css


# ---- tap targets --------------------------------------------------------------------------------------------------
def touch_block() -> str:
    css = text("static", "responsive.css")
    return css.split("@media (max-width: 860px), (pointer: coarse) {", 1)[1].split("\n}\n", 1)[0]


def test_small_links_and_switches_are_40_px_on_touch_screens():
    touch = touch_block()
    for selector in (".seg-switch", ".notes-index a", ".profile > :is(summary, button)", "table.stack td a"):
        assert selector in touch, selector
    assert touch.count("min-height:40px") >= 6


def test_links_that_stand_alone_are_marked_for_the_touch_size_and_prose_links_are_not():
    script = text("static", "frame.js")
    for needle in ("markTargets", "data-tap", "onItsOwnLine", "dialo:live-updated"):
        assert needle in script, needle
    touch = touch_block()
    assert re.search(r"a\[data-tap\][^{]*\{[^}]*min-height:40px", touch)
    assert re.search(r"input\[type=checkbox\]:not\(label \*\)::after[^{]*\{[^}]*width:40px; height:40px", touch)   # a 20 px box, 40 px to hit
    assert "a.pill::after" in touch


# ---- focus ----------------------------------------------------------------------------------------------------------
def test_every_control_shows_a_focus_ring_unless_its_container_does():
    css = text("static", "dialo.css")
    assert ":focus-visible { outline:2px solid var(--accent)" in css
    chat = text("static", "chat.css")
    assert ".composer-box:focus-within { border-color:var(--accent); box-shadow:0 0 0 3px var(--accent-soft)" in chat
    # controls whose own stylesheet swaps the ring for a tint get it back in the last stylesheet
    last = text("static", "responsive.css")
    assert re.search(r"\.ws-menu button:focus-visible[^{]*\{[^}]*outline:2px solid var\(--accent\)", last)
    assert re.search(r"\.ai-menu-item:focus-visible[^{]*\{[^}]*outline:2px solid var\(--accent\)", last)


# ---- syntax -------------------------------------------------------------------------------------------------------------
@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize("name", ["frame.js", "dialo.js"])
def test_the_scripts_pass_node_check(name):
    done = subprocess.run(["node", "--check", str(STATIC / name)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_the_scripts_stay_free_of_inline_code():
    for name in ("frame.js", "dialo.js"):
        script = text("static", name)
        assert "eval(" not in script and "innerHTML" not in script and "outerHTML" not in script, name
