"""The responsive frame and the brand: versioned asset links, the side-menu drawer, and the Dialo lockup with the
woven badge (the wide first bar and the two shortest in front of the band, the other five behind it)."""
import importlib.util
import re

import pytest

from dialo_intel.web_common import BRAND_DIR, HERE, asset_version, make_templates
from tests.fakes import World


def load_kit():
    """dialo/brand/build_kit.py, which draws every logo file and the app chrome's lockup."""
    spec = importlib.util.spec_from_file_location("build_kit", BRAND_DIR.parent / "build_kit.py")
    kit = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(kit)
    return kit

ADMIN = "admin@example.test"
ASSET_LINK = re.compile(r'(?:href|src)="(/(?:static|brand)/[^"]+)"')
VERSIONED = re.compile(r"\?v=[0-9a-f]{10}$")


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


# ---- asset versions -------------------------------------------------------------------------------------
def test_asset_version_changes_when_a_file_changes(tmp_path):
    (tmp_path / "a.css").write_text("body{}", encoding="utf-8")
    first = asset_version((tmp_path,))
    assert first == asset_version((tmp_path,)) and re.fullmatch(r"[0-9a-f]{10}", first)
    (tmp_path / "a.css").write_text("body{color:red}", encoding="utf-8")
    assert asset_version((tmp_path,)) != first                        # edited
    second = asset_version((tmp_path,))
    (tmp_path / "b.js").write_text("", encoding="utf-8")
    assert asset_version((tmp_path,)) != second                       # added


def test_asset_version_skips_a_missing_folder(tmp_path):
    assert asset_version((tmp_path / "gone",)) == asset_version(())


def test_every_asset_link_carries_the_version(world):
    admin = world.client(ADMIN)
    for path in ("/home", "/", "/meetings/6", "/chat", "/no-such-page"):
        links = ASSET_LINK.findall(admin.get(path).text)
        assert links, path
        assert [link for link in links if not VERSIONED.search(link)] == [], path
    signed_out = ASSET_LINK.findall(world.client().get("/login").text)
    assert signed_out and [link for link in signed_out if not VERSIONED.search(link)] == []


def test_the_public_share_page_links_versioned_assets_and_the_lockup():
    html = make_templates().get_template("public_meeting.html").render(mode="gone", message="This link has expired.")
    links = ASSET_LINK.findall(html)
    assert links and [link for link in links if not VERSIONED.search(link)] == []
    assert 'role="img" aria-label="Dialo by Atlas Systems"' in html and 'class="tag"' in html
    assert "/static/responsive.css?v=" in html


# ---- the drawer --------------------------------------------------------------------------------------------
def test_the_side_menu_is_a_drawer_behind_the_menu_button(world):
    html = world.client(ADMIN).get("/home").text
    assert '<aside class="side" id="side-menu" aria-label="Side menu">' in html
    button = re.search(r'<button[^>]*data-menu-open[^>]*>', html).group(0)
    assert 'aria-controls="side-menu"' in button and 'aria-expanded="false"' in button and 'aria-label="Open the menu"' in button
    assert re.search(r'<button[^>]*data-menu-close[^>]*aria-label="Close the menu"', html)
    assert re.search(r'<div class="side-backdrop" data-menu-close hidden></div>', html)
    assert re.search(r'<script src="/static/frame\.js\?v=[0-9a-f]{10}" defer></script>', html)
    sheets = re.findall(r'href="/static/([a-z]+)\.css', html)
    assert sheets[0] == "dialo" and sheets[-1] == "responsive"        # loaded last, so it wins
    assert "data-side-toggle" in html                                  # Ctrl+B's button is still there


def test_the_drawer_script_has_no_inline_code_and_handles_escape_and_focus():
    script = (HERE / "static" / "frame.js").read_text(encoding="utf-8")
    for needle in ("data-menu-open", "data-menu-close", "Escape", "aria-expanded", "menu-open", ".focus()"):
        assert needle in script, needle
    assert "eval(" not in script and "innerHTML" not in script
    css = (HERE / "static" / "responsive.css").read_text(encoding="utf-8")
    assert "@media (max-width: 860px)" in css and "body.menu-open .side" in css and ".menu-btn" in css


def test_the_open_drawer_is_modal_and_lets_a_dialog_over_it_take_esc():
    script = (HERE / "static" / "frame.js").read_text(encoding="utf-8")
    assert 'document.querySelector("dialog[open]")' in script          # Esc goes to the palette first
    assert "main.inert = on" in script and '"aria-modal", "true"' in script and '"role", "dialog"' in script
    assert 'removeAttribute("aria-modal")' in script                    # and all of it goes when it closes


def test_the_saved_menu_shape_is_applied_before_the_first_paint(world):
    theme = (HERE / "static" / "theme.js").read_text(encoding="utf-8")
    assert '"dialo-side"' in theme and 'classList.add("side-collapsed")' in theme and 'classList.add("more-open")' in theme
    html = world.client(ADMIN).get("/home").text
    head = html.split("</head>", 1)[0]
    assert re.search(r'<script src="/static/theme\.js\?v=[0-9a-f]{10}"></script>', head)   # in <head>, not deferred
    for sheet in ("palette", "brand", "responsive"):
        assert "body.side-collapsed" not in (HERE / "static" / f"{sheet}.css").read_text(encoding="utf-8"), sheet
    palette = (HERE / "static" / "palette.js").read_text(encoding="utf-8")
    assert 'document.body.classList.add("side-collapsed")' not in palette


def test_breakpoints_are_not_repeated():
    dialo = (HERE / "static" / "dialo.css").read_text(encoding="utf-8")
    responsive = (HERE / "static" / "responsive.css").read_text(encoding="utf-8")
    assert "max-width: 1080px" not in dialo and "max-width: 1100px" in responsive      # one place for the split
    assert responsive.count(".side { position:fixed; }") == 0                            # dialo.css has it


def test_the_sign_in_page_has_no_drawer(world):
    html = world.client().get("/login").text
    assert "data-menu-open" not in html and "side-menu" not in html


# ---- the lockup and the badge ------------------------------------------------------------------------------
def test_the_side_menu_shows_the_lockup_with_its_tagline(world):
    html = world.client(ADMIN).get("/home").text
    side = re.search(r'<aside class="side".*?</aside>', html, re.S).group(0)
    assert 'aria-label="Dialo by Atlas Systems, home"' in side and 'href="/home"' in side
    assert 'class="brand-badge"' in side and 'class="brand-word"' in side
    word = re.search(r'<svg class="brand-word"[^>]*>.*?</svg>', side, re.S).group(0)
    assert 'aria-hidden="true"' in word and '<g class="red">' in word and '<g class="tag">' in word
    assert "<img" not in side and "<text" not in side                  # outlined inline, crisp at any size


def test_the_sign_in_page_shows_the_3d_logo_for_each_theme(world):
    html = world.client().get("/login").text
    for theme in ("light", "dark"):
        img = re.search(rf'<img class="logo-{theme}" [^>]*>', html).group(0)
        assert f'src="/brand/dialo-logo-3d-{theme}.webp?v=' in img
        assert 'width="2400" height="1100"' in img and 'alt="Dialo by Atlas Systems"' in img
        assert (BRAND_DIR / f"dialo-logo-3d-{theme}.webp").is_file()
    assert 'class="brand"' in re.search(r"<header>.*?</header>", html, re.S).group(0)


def red_shapes_after_the_band(svg: str) -> str:
    return svg.split('class="band"', 1)[1]


def test_the_chrome_badge_weaves_bars_1_7_and_8_in_front_of_the_band():
    template = (HERE / "templates" / "_brand.html").read_text(encoding="utf-8")
    badge = re.search(r"{% macro badge.*?{%- endmacro %}", template, re.S).group(0)
    front = red_shapes_after_the_band(badge)
    assert re.findall(r'<path d="M(\d+) ', front) == ["66", "178", "195"]   # bars 1, 7 and 8, whole
    behind = re.search(r'<g class="red">(.*?)</g>', badge).group(1)      # the first red group: drawn under the band
    for x in (87, 104, 121, 138, 155):                                 # split at the band: a top and a bottom piece
        assert len(re.findall(rf'<path d="M{x}\b|<path d="M{x + 6}\b', behind)) == 2, x
    assert "radialGradient" in badge and 'stop-opacity="0"' in badge   # the white centre fades out


@pytest.mark.parametrize("name", ["dialo-mark.svg", "dialo-mark-on-dark.svg", "dialo-lockup-horizontal.svg",
                                  "dialo-lockup-horizontal-on-dark.svg", "dialo-lockup-stacked.svg",
                                  "dialo-lockup-stacked-on-dark.svg"])
def test_the_brand_files_draw_the_new_weave_and_the_white_centre(name):
    svg = (BRAND_DIR / name).read_text(encoding="utf-8")
    assert 'id="dialo-centre"' in svg and 'fill="url(#dialo-centre)"' in svg
    red = re.search(r'<path fill="#(?:821719|C8383C)" d="([^"]+)"', svg).group(1)
    assert "M66 50 H76 A6 6 0 0 1 82 56 V200" in red                   # bar 1 whole
    assert "M178 74 H178 A6 6 0 0 1 184 80 V177" in red                # bar 7 whole
    assert "M195 101 H195 A6 6 0 0 1 201 107 V150" in red              # bar 8 whole
    assert "M93 50 H93 A6 6 0 0 1 99 56 V106 H87" in red               # bar 2 stops at the band


def test_one_colour_marks_stay_one_colour():
    for name in ("dialo-mark-black.svg", "dialo-mark-white.svg"):
        svg = (BRAND_DIR / name).read_text(encoding="utf-8")
        assert "dialo-centre" not in svg and len(set(re.findall(r'fill="(#[0-9A-Fa-f]{6})"', svg))) == 1, name


# ---- BY ATLAS SYSTEMS is exactly as wide as DIALO ----------------------------------------------------------
@pytest.mark.parametrize("stroke", ["TAG_STROKE", "UI_TAG_STROKE"])
def test_the_tagline_ink_runs_from_the_d_to_the_o(stroke):
    kit = load_kit()
    name_left, name_right = kit.ink_span(kit.NAME, kit.NAME_CAP, kit.NAME_STROKE, kit.NAME_TRACKING, 300)
    w = 100 * getattr(kit, stroke)
    tag = kit.fitted_word(kit.TAG, kit.TAG_CAP, getattr(kit, stroke), name_left, name_right, 0)
    first = re.search(r'translate\(([-\d.]+) ', tag).group(1)
    assert float(first) + kit.TAG_CAP / 100 * kit.side_bearings("B", w)[0] == pytest.approx(name_left, abs=0.01)
    spacing = ((name_right - name_left) / (kit.TAG_CAP / 100) + kit.side_bearings("S", w)[1]
               - sum(kit.glyph(ch, w)[1] for ch in kit.TAG)) / (len(kit.TAG) - 1)
    assert kit.ink_span(kit.TAG, kit.TAG_CAP, getattr(kit, stroke), spacing, name_left) == pytest.approx(
        (name_left, name_right), abs=0.01)


def test_the_s_is_the_only_letter_with_side_bearings():
    kit = load_kit()
    assert kit.side_bearings("S", 13) == pytest.approx((0.75, 0.75)) and kit.side_bearings("B", 13) == (0.0, 0.0)


def test_the_app_lockup_is_the_kit_drawing():
    """templates/_brand.html is generated from build_kit.py: the same paths as dialo-lockup-ui.svg."""
    kit = load_kit()
    template = (HERE / "templates" / "_brand.html").read_text(encoding="utf-8")
    name, tag, width = kit.ui_word_block()
    assert f'<g class="red">{name}</g><g class="tag">{tag}</g>' in template
    assert f'viewBox="0 0 {kit.f(width)} {kit.f(kit.UI_BLOCK_H)}"' in template
    for d in kit.ui_badge_shapes("x")["red_front"]:
        assert f'<path d="{d}"/>' in template
    ui_file = (BRAND_DIR / "dialo-lockup-ui.svg").read_text(encoding="utf-8")
    assert tag in ui_file and name in ui_file
