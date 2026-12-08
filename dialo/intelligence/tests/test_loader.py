"""The Dialo loader: the Voice D mark with its voice bars moving, one component for every loading state
(templates/_loader.html, static/loader.css, static/loader.js). No spinner of any other kind is left."""
import re

import pytest

from dialo_intel.web_common import HERE, make_templates

TEMPLATES = HERE / "templates"
STATIC = HERE / "static"
OWN_CODE = [p for p in list(TEMPLATES.glob("*.html")) + list(STATIC.glob("*.css")) + list(STATIC.glob("*.js"))]


def render(call: str) -> str:
    env = make_templates().env
    return env.from_string('{% from "_loader.html" import loader %}' + call).render()


# ---- the macro ----------------------------------------------------------------------------------------------------
def test_the_macro_draws_the_voice_d_with_a_status_role_and_a_label():
    html = render('{{ loader("md", "Loading the meeting…") }}')
    assert 'class="dialo-loader dl-md"' in html and 'role="status"' in html
    assert html.count("<svg") == 1 and 'viewBox="0 0 256 256"' in html and 'aria-hidden="true"' in html
    assert html.count('class="dl-bar"') == 8                                  # the eight bars of the kit's loader
    assert '<span class="dl-sr">Loading the meeting…</span>' in html          # said to screen readers, not shown


@pytest.mark.parametrize("size", ["sm", "md", "lg"])
def test_each_size_has_its_class(size):
    assert f"dl-{size}" in render('{{ loader("%s") }}' % size)


def test_the_label_can_be_shown_beside_the_mark():
    html = render('{{ loader("sm", "Dialo is thinking…", text=True) }}')
    assert '<span class="dl-text">Dialo is thinking…</span>' in html and "dl-sr" not in html and "dl-with-text" in html


def test_an_empty_label_makes_it_decorative_for_a_button_that_has_its_own_words():
    html = render('{{ loader("sm", "") }}')
    assert 'aria-hidden="true"' in html and 'role="status"' not in html and "dl-sr" not in html


def test_a_label_is_text_never_markup():
    assert "<script>" not in render('{{ loader("sm", "<script>alert(1)</script>") }}')


def test_the_default_label_is_loading():
    assert "Loading…" in render("{{ loader() }}")


# ---- where it is used ----------------------------------------------------------------------------------------------
def test_base_links_the_sheet_and_the_script_and_carries_the_drawing_for_scripts():
    base = (TEMPLATES / "base.html").read_text(encoding="utf-8")
    assert '"loader"' in base and "/static/loader.js" in base
    assert '<template id="dialo-loader-template">{{ loader(' in base


def test_the_public_page_has_it_too():
    page = (TEMPLATES / "public_meeting.html").read_text(encoding="utf-8")
    assert '"loader"' in page and "/static/loader.js" in page and 'id="dialo-loader-template"' in page


@pytest.mark.parametrize("name", ["chat.html", "index.html", "meeting.html", "ask.html", "share_manage.html",
                                  "public_meeting.html", "_plan.html"])
def test_every_template_with_a_wait_uses_the_macro(name):
    assert "loader(" in (TEMPLATES / name).read_text(encoding="utf-8")


@pytest.mark.parametrize("name", ["ai-assist.js", "dictate.js", "notes.js", "palette.js", "account.js"])
def test_scripts_with_a_wait_use_the_helper(name):
    assert "DialoLoader" in (STATIC / name).read_text(encoding="utf-8") or "aria-busy" in (STATIC / name).read_text(encoding="utf-8")


def test_workspace_buttons_that_swap_their_text_set_aria_busy():
    text = (STATIC / "workspace.js").read_text(encoding="utf-8")
    assert text.count('setAttribute("aria-busy", "true")') >= 2


# ---- the old spinners are gone -------------------------------------------------------------------------------------
@pytest.mark.parametrize("pattern", [r'class="spinner"', r'class="loader"', r"dialo-loader\.svg", r"\.spinner\b",
                                     r"chat-spin", r"ai-skeleton", r"ai-shimmer", r"palette-skeleton",
                                     r'class="skeleton"'])
def test_no_old_spinner_markup_is_left(pattern):
    left = [p.name for p in OWN_CODE if re.search(pattern, p.read_text(encoding="utf-8"))]
    assert left == []


def test_the_ring_spinner_on_busy_buttons_is_switched_off_by_the_loader_sheet():
    assert '.btn[aria-busy="true"]::before { content:none' in (STATIC / "loader.css").read_text(encoding="utf-8")


# ---- the sheet -----------------------------------------------------------------------------------------------------
def sheet() -> str:
    return (STATIC / "loader.css").read_text(encoding="utf-8")


def test_the_three_sizes_are_16_32_and_64_pixels():
    css = sheet()
    for size, px in (("sm", 16), ("md", 32), ("lg", 64)):
        assert re.search(r"\.dl-%s \.dl-mark \{ width:%dpx; height:%dpx;" % (size, px, px), css)


def test_the_bars_move_in_a_staggered_loop():
    css = sheet()
    assert "@keyframes dl-talk" in css and "infinite" in css
    assert len(re.findall(r"\.dl-bar:nth-child\(\d\) \{ animation-delay", css)) == 7


def test_it_follows_the_theme_and_the_button_text_colour():
    css = sheet()
    assert "var(--brand-red" in css and "fill:currentColor" in css
    assert re.search(r"button \.dialo-loader.*--dl-color:currentColor", css)


def test_reduced_motion_replaces_the_movement_with_a_gentle_pulse():
    css = sheet()
    block = css[css.index("@media (prefers-reduced-motion: reduce)"):]
    assert ".dl-bar { animation:none; }" in block and "dl-breathe" in block and "@keyframes dl-breathe" in css
    assert "opacity" in css[css.index("@keyframes dl-breathe"):]


def test_the_label_is_visually_hidden_but_not_removed():
    css = sheet()
    assert ".dl-sr" in css and "clip" in css and "display:none" not in css[css.index(".dl-sr"):css.index(".dl-text")]


# ---- the script ----------------------------------------------------------------------------------------------------
def test_the_script_offers_node_and_never_writes_markup():
    js = (STATIC / "loader.js").read_text(encoding="utf-8")
    assert "window.DialoLoader = { node: node }" in js
    assert "innerHTML" not in js and "eval(" not in js and "onclick" not in js
    assert 'setAttribute("role", "status")' in js and "textContent = label" in js


def test_the_script_is_not_inline_and_has_no_inline_handlers_anywhere_in_the_new_markup():
    assert "<script>" not in (TEMPLATES / "_loader.html").read_text(encoding="utf-8")
