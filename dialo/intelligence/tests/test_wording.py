"""One voice in what reps read: "Dialo AI" and "notetaker" (never the model's maker or "bot"), one name for the
Dashboard, one colour scale for every score, labels instead of protocol values, no empty chat tab, and a
Connections page that reports what is really set up."""
import json
import re
from html import unescape

import pytest

from dialo_intel.web_common import HERE, score_tone
from tests.fakes import ROW, World

ADMIN, SAM = "admin@example.test", "sam@example.test"
TEMPLATES = HERE / "templates"
ADMIN_ONLY = {"ai_settings.html", "_ai_backend.html", "_health_ops.html"}    # the AI models page names the models
MCP_CLIENTS = "Claude, Cursor"                     # the desktop apps that connect over MCP, named as products


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def shown_text(path) -> str:
    """A template without its {# comments #}: what can reach a page."""
    return re.sub(r"\{#.*?#\}", "", path.read_text(encoding="utf-8"), flags=re.S)


# ---- names -----------------------------------------------------------------------------------------------------------
def test_rep_facing_templates_say_dialo_ai_and_notetaker():
    for path in sorted(TEMPLATES.glob("*.html")):
        if path.name in ADMIN_ONLY:
            continue
        text = shown_text(path).replace(MCP_CLIENTS, "")
        assert "Claude" not in text, path.name
        assert " bot " not in text.lower() and "bot limit" not in text.lower(), path.name


def test_the_settings_hub_describes_connections_without_the_model_maker(world):
    world.client(ADMIN)
    page = unescape(world.client(SAM).get("/settings").text).replace(MCP_CLIENTS, "")
    assert "Claude" not in page and "Dialo AI" in page


def test_the_dashboard_has_one_name(world):
    page = unescape(world.client(ADMIN).get("/analytics").text)
    assert re.search(r"<h1[^>]*>Dashboard</h1>", page) and "Sales leadership" not in page
    for name in ("analytics_meetings.html", "analytics_rep.html"):
        text = shown_text(TEMPLATES / name)
        assert "← Dashboard" in text and "← Analytics" not in text and "← Sales leadership" not in text, name


def test_users_page_says_notetaker_limit(world):
    page = world.client(ADMIN).get("/admin/users").text
    assert "Notetaker limit" in page and "Bot limit" not in page


# ---- scores ----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("score, tone", [(100, "hot"), (70, "hot"), (69, "warn"), (40, "warn"), (39, "bad"), (0, "bad")])
def test_one_colour_scale_for_every_score(score, tone):
    assert score_tone(score) == tone


def test_no_template_colours_a_score_by_itself():
    for path in sorted(TEMPLATES.glob("*.html")):
        text = shown_text(path)
        assert not re.search(r"(score|lead)\s*>=\s*70", text), path.name
        assert "item.weight >= 4" not in text, path.name


def test_the_meetings_list_colours_the_score_with_score_tone(world):
    admin = world.client(ADMIN)
    world.service.analyze(world.operator_engine, 6)
    score = world.service.store.get(6).analysis.lead_score.score
    assert f'<span class="pill {score_tone(score)}">{score}</span>' in admin.get("/").text


# ---- the meeting page ------------------------------------------------------------------------------------------------
def test_invite_answers_and_the_timeline_read_as_words(world):
    world.operator_engine.rows = [{**ROW, "data": {
        "attendees": [{"name": "Ana", "email": "ana@acme.test", "partstat": "ACCEPTED"},
                      {"name": "Raj", "email": "raj@acme.test", "partstat": "NEEDS-ACTION"},
                      {"name": "Lee", "email": "lee@acme.test", "partstat": "TENTATIVE"}],
        "completion_reason": "stopped",
        "status_transition": [{"to": "awaiting_admission", "timestamp": "2026-12-07T10:25:40Z"},
                              {"to": "active", "timestamp": "2026-12-07T10:26:01Z"},
                              {"to": "completed", "timestamp": "2026-12-07T10:38:10Z"}]}}]
    page = unescape(world.client(ADMIN).get("/meetings/6").text)
    people = re.search(r"Who was there(.*?)<!--/live:people-->", page, re.S).group(1)
    assert ">Accepted<" in people and ">No reply<" in people and ">Maybe<" in people and "needs-action" not in people
    timeline = re.search(r"Notetaker timeline(.*?)<!--/live:timeline-->", page, re.S).group(1)
    assert "In the lobby" in timeline and "Live" in timeline and "Done: Stopped from Dialo" in timeline
    assert "awaiting admission" not in timeline and "awaiting_admission" not in timeline


def test_the_chat_tab_shows_only_when_there_is_chat_or_the_call_is_live(world):
    admin = world.client(ADMIN)
    assert 'data-tab="chat"' not in admin.get("/meetings/6").text
    world.operator_engine.chat = [{"sender": "Ana", "text": "Link to the deck?", "timestamp": "2026-12-07T10:30:00Z"}]
    assert 'data-tab="chat"' in admin.get("/meetings/6").text
    world.operator_engine.chat = []
    world.operator_engine.rows = [{**ROW, "status": "active"}]
    live = admin.get("/meetings/6").text
    assert 'data-tab="chat"' in live and "No chat messages yet." in live
    assert "engine" not in shown_text(TEMPLATES / "_meeting_chat.html").lower()


def test_the_notes_footer_names_the_dialo_transcript_not_a_model(world):
    admin = world.client(ADMIN)
    world.service.analyze(world.operator_engine, 6)
    page = unescape(admin.get("/meetings/6").text)
    assert "from the Dialo transcript" in page and "by fake" not in page and "whisper" not in page


def test_analyse_says_dialo_ai(world):
    admin = world.client(ADMIN)
    assert "Analyse with Dialo AI" in admin.get("/meetings/6").text
    done = admin.post("/meetings/6/analyze", headers={"origin": "http://127.0.0.1:3220"}, follow_redirects=False)
    assert "Claude" not in done.headers["location"]


# ---- Live notetakers ---------------------------------------------------------------------------------------------------
def test_live_notetakers_names_the_meeting_and_its_platform(world):
    admin = world.client(ADMIN)
    world.operator_engine.rows = [{**ROW, "status": "active", "platform": "google_meet",
                                   "data": {"title": "Acme renewal"}}]
    world.operator_engine.running_bots = lambda timeout=None: [dict(world.operator_engine.rows[0])]
    page = unescape(admin.get("/admin/live").text)
    assert "Acme renewal" in page and "Google Meet" in page and "google_meet" not in page and "Live" in page
    assert 'href="/meetings/6"' in page and "2908" not in page


# ---- Connections -------------------------------------------------------------------------------------------------------
@pytest.fixture
def clean_env(monkeypatch):
    for name in ("DIALO_MAIL_TRANSPORT", "DIALO_GRAPH_TENANT_ID", "DIALO_GRAPH_CLIENT_ID", "DIALO_GRAPH_CLIENT_SECRET",
                 "DIALO_MAIL_SENDER", "DIALO_GRAPH_ENV_FILE", "DIALO_GMAIL_TOKEN_FILE", "DIALO_GMAIL_TOKEN_JSON",
                 "ANTHROPIC_API_KEY", "DIALO_ANTHROPIC_KEY_FILE", "DIALO_LLM", "DIALO_STT_URL", "DIALO_ENGINE_ENV_FILE"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def connection(page: str, name: str) -> str:
    found = re.search(rf'<div class="conn">\s*<div><strong>{re.escape(name)}</strong>(.*?)</div>\s*</div>', page, re.S)
    assert found, name
    return found.group(1)


def test_connections_shows_gmail_when_the_gmail_transport_is_set_up(world, clean_env):
    clean_env.setenv("DIALO_MAIL_TRANSPORT", "gmail")
    clean_env.setenv("DIALO_GMAIL_TOKEN_JSON", json.dumps({"refresh_token": "r", "client_id": "c",
                                                           "client_secret": "not-a-real-secret"}))
    page = unescape(world.client(ADMIN).get("/connections").text)
    email = connection(page, "Email")
    assert "Connected" in email and "Gmail" in email and "not-a-real-secret" not in page


def test_connections_reports_what_isnt_set_up(world, clean_env):
    world.client(ADMIN)
    admin_page = unescape(world.client(ADMIN).get("/connections").text)
    assert "Not connected" in connection(admin_page, "Email") and "DIALO_" in connection(admin_page, "Email")
    assert "Preview only" in connection(admin_page, "HubSpot")
    assert "Not connected" in connection(admin_page, "Dictation")
    assert "Claude Code subscription" in connection(admin_page, "Dialo AI")
    sam_page = unescape(world.client(SAM).get("/connections").text)
    assert "DIALO_" not in sam_page and "Ask an admin" in connection(sam_page, "Email")


def test_connections_shows_the_ai_backend_and_dictation_when_set_up(world, clean_env):
    clean_env.setenv("ANTHROPIC_API_KEY", "sk-ant-test-NOT-A-REAL-KEY")
    clean_env.setenv("DIALO_STT_URL", "http://stt.example.test")
    page = unescape(world.client(ADMIN).get("/connections").text)
    assert "Claude API" in connection(page, "Dialo AI") and "NOT-A-REAL-KEY" not in page
    assert "Connected" in connection(page, "Dictation")


def test_connections_names_every_platform_the_notetaker_joins(world, clean_env):
    line = connection(unescape(world.client(ADMIN).get("/connections").text), "Meeting notetaker")
    assert all(name in line for name in ("Teams", "Google Meet", "Zoom", "Jitsi"))


def test_a_failed_live_notes_update_says_dialo_ai(tmp_path):
    from dialo_intel.live_notes import LiveNotesRunner, LiveNotesStore

    class FailingLlm:
        def complete_json(self, **kwargs):
            raise RuntimeError("Claude CLI failed (exit 1)")

    world = World(tmp_path, rows=[{**ROW, "status": "active"}])
    world.client(ADMIN)
    world.service.ask_llm = FailingLlm()
    runner = LiveNotesRunner(world.service, world.accounts, LiveNotesStore(tmp_path / "live.db"), every_s=0)
    runner.start = lambda meeting_id, owner_id: None
    runner.store.turn_on(6, 1, 1)
    runner.tick(6, 1)
    error = runner.store.state(6).error
    assert "Dialo AI couldn't update the notes" in error and "Claude" not in error


def test_every_lead_score_pill_has_a_tone():
    for path in sorted(TEMPLATES.glob("*.html")):
        text = shown_text(path)
        assert not re.search(r'<span class="pill">\{\{[^}]*(lead_score\.score|\.lead)\s*\}\}', text), path.name


def test_connections_says_an_outage_plainly(world, clean_env):
    admin = world.client(ADMIN)
    world.operator_engine.down = True
    page = unescape(admin.get("/connections").text)
    assert "Not reachable" in page and "stack" not in page.lower()
