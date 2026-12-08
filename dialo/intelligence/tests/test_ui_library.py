"""The component library: Basecoat UI's recipes (compiled by Tailwind) give every control one look, Lucide draws every
icon, and ui.js adds the shared behaviour (busy buttons, closable messages, inline validation, tooltips, menu keys).
All of it vendored, licensed and pinned; none of it loosens the CSP."""
import json
import re

import pytest

from dialo_intel.web_common import HERE, MENU, SETTINGS, go, make_templates
from tests.fakes import World

ADMIN = "admin@example.test"
UI = HERE.parents[1] / "ui"                                   # dialo/intelligence/ui: the build of the vendored files
VENDOR = HERE / "static" / "vendor"
SHEET = VENDOR / "basecoat" / "basecoat-dialo.css"


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def css() -> str:
    return SHEET.read_text(encoding="utf-8")


# ---- vendored, licensed, pinned ---------------------------------------------------------------------------------
def test_the_libraries_are_vendored_with_their_licences_and_versions():
    assert "MIT License" in (VENDOR / "basecoat" / "LICENSE.md").read_text(encoding="utf-8")
    assert "Basecoat UI 1.4.3 (MIT)" in (VENDOR / "basecoat" / "README.md").read_text(encoding="utf-8")
    assert "ISC License" in (VENDOR / "lucide" / "LICENSE").read_text(encoding="utf-8")
    assert "Lucide 1.88.0 (ISC)" in (VENDOR / "lucide" / "README.md").read_text(encoding="utf-8")
    assert "tailwindcss v4.3.5 | MIT License" in css()


def test_the_build_pins_exact_versions():
    package = json.loads((UI / "package.json").read_text(encoding="utf-8"))
    assert package["devDependencies"] == {"@tailwindcss/cli": "4.3.5", "basecoat-css": "1.4.3",
                                          "lucide-static": "1.88.0", "tailwindcss": "4.3.5"}
    lock = json.loads((UI / "package-lock.json").read_text(encoding="utf-8"))
    for name in ("basecoat-css", "lucide-static", "tailwindcss", "@tailwindcss/cli"):
        entry = lock["packages"][f"node_modules/{name}"]
        assert entry["version"] == package["devDependencies"][name] and entry["integrity"].startswith("sha512-"), name
    assert "basecoat-dialo.css" in package["scripts"]["build:css"] and "--optimize" in package["scripts"]["build:css"]


# ---- the stylesheet ---------------------------------------------------------------------------------------------
def test_the_controls_sit_in_layers_under_dialos_own_styles(world):
    sheet = css()
    order = [name for name in re.findall(r"^@layer ([a-z]+)", sheet, re.M)]
    assert order[:order.index("utilities") + 1] == ["properties", "theme", "base", "components", "utilities"]
    html = world.client(ADMIN).get("/home").text
    head = html.split("</head>", 1)[0]
    vendor = head.index("/static/vendor/basecoat/basecoat-dialo.css?v=")
    assert vendor < head.index("/static/dialo.css?v=") < head.index("/static/responsive.css?v=")   # first, so it loses
    signed_out = world.client().get("/login").text
    assert "/static/vendor/basecoat/basecoat-dialo.css?v=" in signed_out
    public = make_templates().get_template("public_meeting.html").render(mode="gone", message="This link has expired.")
    assert public.index("/static/vendor/basecoat/basecoat-dialo.css?v=") < public.index("/static/dialo.css?v=")


def test_no_preflight_reset_reaches_dialos_pages():
    sheet = css()
    assert "margin: 0;\n    padding: 0" not in sheet and "list-style: none;\n  }\n\n  img" not in sheet
    assert not re.search(r"^\s*(h1|ul|ol|p|img)\s*[,{]", sheet, re.M)              # no element resets
    assert "html.dark" not in sheet                                                   # Dialo's theme attribute instead
    assert '[data-theme="dark"]' in sheet or "[data-theme=dark]" in sheet


def test_the_colours_come_from_dialos_tokens_with_the_brand_as_primary():
    sheet = css()
    assert "--ui-primary: var(--maroon)" in sheet and "--ui-ring: var(--accent)" in sheet
    assert "--ui-border: var(--line)" in sheet and "--ui-foreground: var(--ink)" in sheet
    # shadcn's own token names stay out of the global namespace: Dialo's --accent is the brand, not a hover grey
    assert not re.search(r"^\s*--(accent|primary|border|ring|muted):", sheet, re.M)


def test_dialos_class_names_have_the_library_look():
    sheet = css()
    for selector in (".btn", ".ghost", ".danger", ".small", ".iconbtn", ".pill", ".banner", ".card", ".tabs",
                     ".drop > .panel", "input[type=\"checkbox\"]", "select", "textarea", "[data-tooltip]", ".skeleton",
                     ".empty-state", ".input-group", ".seg-switch", "[aria-busy=\"true\"]", ":user-invalid"):
        assert selector in sheet, selector
    dialo = (HERE / "static" / "dialo.css").read_text(encoding="utf-8")
    assert "\n.btn {" not in dialo and "\n.pill {" not in dialo                       # one definition, in the library
    assert "@layer base { a { color:var(--accent); } }" in dialo                     # so a link-button keeps its colours


def test_motion_is_short_and_can_be_turned_off():
    sheet = css()
    assert "prefers-reduced-motion: reduce" in sheet and "--ui-fast: .15s" in sheet.replace("150ms", ".15s")


# ---- icons --------------------------------------------------------------------------------------------------------
def test_every_icon_the_frame_asks_for_is_a_lucide_icon():
    icons = (HERE / "templates" / "_icons.html").read_text(encoding="utf-8")
    assert "lucide-static 1.88.0" in icons and "{% macro icon(name) -%}" in icons
    assert 'aria-hidden="true"' in icons and 'stroke="currentColor"' in icons
    names = set(re.findall(r'name == "([a-z-]+)"', icons))
    wanted = {row[2] for row in MENU} | {row[2] for row in SETTINGS}
    wanted |= {"search", "bell", "theme", "plus", "more", "menu", "close", "chev", "lock", "download", "share",
               "copy", "edit", "trash", "sparkles", "file", "send", "mic", "rail", "panel", "down", "quote", "pin"}
    assert wanted <= names, wanted - names


def test_the_icon_macro_keeps_its_name_and_draws_lucide(world):
    base = (HERE / "templates" / "base.html").read_text(encoding="utf-8")
    assert '{% from "_icons.html" import icon %}' in base
    html = world.client(ADMIN).get("/settings").text
    assert 'class="lucide"' in html and "<svg" in html
    theme = re.search(r'<button class="iconbtn" type="button" data-theme-toggle[^>]*>(.*?)</button>', html, re.S).group(1)
    assert 'class="theme-moon"' in theme and 'class="theme-sun"' in theme             # one shows per theme


# ---- behaviour ------------------------------------------------------------------------------------------------------
def test_the_shared_script_is_a_file_and_never_builds_html():
    script = (HERE / "static" / "ui.js").read_text(encoding="utf-8")
    for needle in ('addEventListener("submit"', "data-no-busy", "aria-busy", '"invalid"', "validationMessage",
                   "banner-close", "data-tooltip", "ArrowDown", "Escape", "pageshow"):
        assert needle in script, needle
    assert "eval(" not in script and "innerHTML" not in script and "outerHTML" not in script


def test_every_page_loads_the_shared_script_and_keeps_the_strict_csp(world):
    page = world.client(ADMIN).get("/meetings/6")
    assert re.search(r'<script src="/static/ui\.js\?v=[0-9a-f]{10}" defer></script>', page.text)
    csp = page.headers["content-security-policy"]
    assert "script-src 'self';" in csp and "unsafe-eval" not in csp


def test_a_success_message_is_a_toast_and_an_error_stays_put(world):
    admin = world.client(ADMIN)
    saved = admin.get(go("/", message="Saved.").headers["location"]).text
    assert '<div class="banner ok flash" role="status">Saved.</div>' in saved
    failed = admin.get(go("/", error="That didn't work.").headers["location"]).text
    assert re.search(r'<div class="banner err" role="alert">That didn(&#39;|\')t work\.</div>', failed)


def test_copy_buttons_say_copied_for_a_moment():
    script = (HERE / "static" / "dialo.js").read_text(encoding="utf-8")
    assert "data-copy" in script and '"Copied"' in script and "data-copied" in script and "replaceChildren" in script


def test_the_palette_shows_the_dialo_loader_while_results_load(world):
    script = (HERE / "static" / "palette.js").read_text(encoding="utf-8")
    assert 'DialoLoader.node("md", "Loading meetings and accounts…", true)' in script and "palette-icons" in script
    html = world.client(ADMIN).get("/home").text
    assert '<template id="palette-icons">' in html


# ---- packaged Select, Dropdown Menu and Popover -----------------------------------------------------------------------
def test_basecoats_select_menu_and_popover_scripts_are_vendored_and_loaded(world):
    for name in ("basecoat", "select", "dropdown-menu", "popover"):
        script = (VENDOR / "basecoat" / "js" / f"{name}.min.js").read_text(encoding="utf-8")
        assert "eval(" not in script and "new Function" not in script, name
    html = world.client(ADMIN).get("/meetings/6").text
    head = html.split("</head>", 1)[0]
    order = [head.index(f"/static/vendor/basecoat/js/{n}.min.js?v=") for n in ("basecoat", "select", "dropdown-menu", "popover")]
    assert order == sorted(order) and order[-1] < head.index("/static/components.js?v=")          # runtime first
    assert re.search(r'<script src="/static/components\.js\?v=[0-9a-f]{10}" defer></script>', head)


def test_the_server_still_sends_plain_selects_and_details_menus(world):
    html = world.client(ADMIN).get("/meetings/6").text
    assert '<details class="drop actions-menu">' in html and '<details class="drop profile">' in html   # works without JS
    script = (HERE / "static" / "components.js").read_text(encoding="utf-8")
    for needle in ('"select"', "data-native", "native.hidden = true", 'new Event("change", { bubbles: true })',
                   'setAttribute("role", "menuitem")', '"aria-haspopup", "menu"', "data-popover", ".chat-page"):
        assert needle in script, needle
    assert "eval(" not in script and "innerHTML" not in script


def test_buttons_are_compact_and_never_wrap():
    sheet = css()
    rule = re.search(r"\n  \.btn \{([^}]*)\}", sheet).group(1)                           # 32 px, 13 px text
    assert "height: calc(var(--spacing) * 8)" in rule and "white-space: nowrap" in rule and "font-size: 13px" in rule
    small = re.search(r'\n  \.btn:is\(\.small, \[data-size="sm"\]\) \{([^}]*)\}', sheet).group(1)   # 28 px
    assert "height: calc(var(--spacing) * 7)" in small
    icon = re.search(r"\n  \.iconbtn \{([^}]*)\}", sheet).group(1)                         # 32 px square
    assert "width: calc(var(--spacing) * 8)" in icon and "height: calc(var(--spacing) * 8)" in icon
