"""The public home page at "/" for signed-out visitors: honest content, the app's CSP, real assets, and no change
for signed-in people."""
import re

import pytest

from dialo_intel.web_common import HERE, SECURITY_HEADERS
from tests.fakes import World

ADMIN = "admin@example.test"
STATIC = HERE / "static"


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


@pytest.fixture
def visitor(world):
    world.client(ADMIN)             # a first admin exists, as on a running Dialo
    return world.client()


def test_a_signed_out_visitor_gets_the_designed_page_not_a_redirect(visitor):
    response = visitor.get("/", follow_redirects=False)
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/html")
    assert "<title>Dialo by Atlas Systems</title>" in response.text


def test_the_page_has_one_h1_a_skip_link_landmarks_and_a_sign_in_link(visitor):
    html = visitor.get("/").text
    assert len(re.findall(r"<h1[ >]", html)) == 1 and "Turn every customer call into notes, actions" in html
    assert 'class="skip-link" href="#main"' in html and 'id="main"' in html
    assert all(tag in html for tag in ("<header", "<main", "<footer", 'aria-label="Page sections"'))
    assert re.search(r'<a class="ln-btn[^"]*" href="/login">Sign in</a>', html)
    assert 'href="#how"' in html and 'id="how"' in html                      # "See how it works" lands somewhere


def test_the_page_tells_the_true_story_and_never_says_the_old_product_name(visitor):
    html = visitor.get("/").text
    assert "vexa" not in html.lower()
    for words in ("Teams, Google Meet or Zoom", "HubSpot", "Workspace", "Dialo AI", "Self-hosted",
                  "Atlas Systems"):
        assert words in html
    # nothing invented: no prices, testimonials or certifications
    assert not re.search(r"\$\d|testimonial|SOC ?2|ISO ?27001|GDPR|HIPAA|\d+%", html)


def test_the_page_carries_no_personal_data(visitor):
    html = visitor.get("/").text
    assert "@" not in re.sub(r"<[^>]+>", " ", html) and not re.search(r"\+?\d[\d ()-]{8,}\d", re.sub(r"<[^>]+>", " ", html))


def test_the_page_passes_the_apps_content_security_policy(visitor):
    response = visitor.get("/")
    assert response.headers["Content-Security-Policy"] == SECURITY_HEADERS["Content-Security-Policy"]
    html = response.text
    assert not re.search(r"<script(?![^>]*\bsrc=)", html)                     # every script is a file
    assert not re.search(r"\son[a-z]+\s*=", html)                             # no inline handlers
    assert "<style" not in html and "style=" not in html                      # no inline styles
    assert not re.search(r"""(?:src|href)=["']https?://""", html)             # no CDN, font or tracker


def test_the_security_headers_are_the_same_as_everywhere_else(visitor):
    headers = visitor.get("/").headers
    for name, value in SECURITY_HEADERS.items():
        assert headers[name] == value
    assert headers["Cache-Control"] == "no-store"


def test_search_engines_and_link_previews_get_a_description_without_external_images(visitor):
    html = visitor.get("/").text
    assert '<meta name="description"' in html and 'property="og:title" content="Dialo by Atlas Systems"' in html
    assert 'property="og:description"' in html and "og:image" not in html


def test_every_asset_the_page_names_exists_and_is_served(visitor):
    html = visitor.get("/").text
    assets = set(re.findall(r'(?:src|href)="(/(?:static|brand)/[^"?]+)\?v=[0-9a-f]+"', html))
    assert {"/static/landing.css", "/static/theme.js", "/static/landing/meeting-light.webp",
            "/static/landing/workspace-dark.webp", "/brand/dialo-icon-small.svg"} <= assets
    for path in sorted(assets):
        served = visitor.get(path)
        assert served.status_code == 200 and served.content, path


def test_screenshots_are_light_files_with_alt_text_and_a_reserved_size(visitor):
    html = visitor.get("/").text
    images = re.findall(r"<img [^>]+>", html)
    assert len(images) >= 4
    for tag in images:
        assert 'loading="lazy"' in tag and re.search(r'width="\d+"', tag) and re.search(r'height="\d+"', tag), tag
        assert re.search(r'alt="[^"]{20,}"', tag), tag
    for shot in (STATIC / "landing").iterdir():
        assert shot.stat().st_size < 250_000, shot.name


def test_the_hero_wave_is_decorative_and_respects_reduced_motion(visitor):
    html = visitor.get("/").text
    assert 'class="ln-hero-art" aria-hidden="true"' in html
    css = (STATIC / "landing.css").read_text(encoding="utf-8")
    assert "prefers-reduced-motion: reduce" in css and "prefers-reduced-motion: no-preference" in css


def test_the_sign_in_page_still_works(visitor):
    page = visitor.get("/login")
    assert page.status_code == 200 and "Sign in to Dialo" in page.text


def test_signed_in_people_keep_the_meetings_list_at_slash(world):
    admin = world.client(ADMIN)
    page = admin.get("/", follow_redirects=False)
    assert page.status_code == 200 and "<title>Meetings" in page.text
    assert "ln-hero" not in page.text and "Sign in</a>" not in page.text


def test_other_pages_still_send_a_signed_out_visitor_to_sign_in(visitor):
    for path in ("/home", "/meetings/6", "/chat"):
        response = visitor.get(path, follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"].startswith("/login"), path


def test_a_signed_out_post_to_slash_is_not_the_landing_page(visitor):
    response = visitor.post("/", follow_redirects=False)
    assert response.status_code != 200
