"""Admin settings: AI models (with a test call), System health, and the MCP connection page."""
import subprocess
from html import unescape
from types import SimpleNamespace

import httpx
import pytest

from dialo_intel import health_probe, web_ai_settings, web_health
from dialo_intel.llm import LlmError
from dialo_intel.settings_store import SettingsStore, StoredModelBackend, clean_model, clean_timeout
from dialo_intel.web_ai_settings import ai_settings_router
from dialo_intel.web_common import Pages, make_templates
from dialo_intel.web_health import health_router
from dialo_intel.web_mcp import MCP_TOOLS, mcp_router
from dialo_intel.web_meetings import MeetingAccess
from tests.fakes import ORIGIN, World

ADMIN, SAM = "admin@example.test", "sam@example.test"


# ---- the settings store and the model it hands out -------------------------------------------------------
@pytest.mark.parametrize("value, expected", [("sonnet", "sonnet"), ("Opus", "opus"), ("claude-sonnet-4-5", "claude-sonnet-4-5"),
                                             ("gpt-4", None), ("sonnet; rm -rf", None), ("", None)])
def test_models_are_claude_names_only(value, expected):
    assert clean_model(value) == expected


def test_timeouts_stay_in_range():
    assert clean_timeout("analysis", "900") == 900 and clean_timeout("analysis", "5") is None
    assert clean_timeout("ask", "120") == 120 and clean_timeout("ask", "abc") is None and clean_timeout("nope", "60") is None


def test_the_store_keeps_choices_and_the_backend_reads_them_on_every_call(tmp_path):
    store = SettingsStore(tmp_path / "s.db")
    assert store.model("analysis", "sonnet") == "sonnet" and store.timeout("analysis", 600) == 600
    calls = []

    def runner(args, **kwargs):
        calls.append((args[args.index("--model") + 1], kwargs["timeout"]))
        return subprocess.CompletedProcess(args, 0, '{"structured_output": {"ok": true}}', "")

    backend = StoredModelBackend(store, "analysis", "sonnet", 600, runner=runner, executable="claude.exe")
    backend.complete_json(system="s", prompt="p", stdin_text="t", schema={})
    store.save_ai("analysis", "opus", 900)
    backend.complete_json(system="s", prompt="p", stdin_text="t", schema={})
    assert calls == [("sonnet", 600), ("opus", 900)] and backend.model == "opus"
    with pytest.raises(ValueError):
        store.save_ai("analysis", "gpt-4", 900)


# ---- the pages ---------------------------------------------------------------------------------------------
class FakePlanner:
    last_run = None


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path)
    page, access = Pages(make_templates()), MeetingAccess(w.service, w.accounts)
    taken = {getattr(r, "path", "") for r in w.app.routes}
    for router in (ai_settings_router(w.service, w.accounts, w.settings, page, access),
                   health_router(w.service, w.accounts, w.settings, page, access, planner=FakePlanner()),
                   mcp_router(w.service, w.accounts, w.settings, page, access)):
        if not any(getattr(r, "path", "") in taken for r in router.routes):
            w.app.include_router(router)
    meeting_api = {"status": "ok", "service": "meeting-api",
                   "capabilities": {"stt": {"state": "configured", "probe": {"ok": True, "status": 200}},
                                    "object_storage": {"state": "configured"}}}

    def fake_probe(url, timeout_s=2.0):
        body = meeting_api if ":18080" in url else {"status": "ok"}
        return health_probe.Probe(ok=True, ms=12, status=200, body=body, error="")
    monkeypatch.setattr(health_probe, "probe", fake_probe)
    return w


def test_only_admins_reach_ai_models_and_health(world):
    world.client(ADMIN)
    sam = world.client(SAM)
    assert sam.get("/settings/ai").status_code == 403 and sam.get("/admin/health").status_code == 403
    assert sam.get("/settings/mcp").status_code == 200


def test_ai_models_page_saves_choices_and_shows_transcription_state(world):
    admin = world.client(ADMIN)
    page = unescape(admin.get("/settings/ai").text)
    assert "Meeting analysis" in page and "Dialo AI (chat and quick ask)" in page and "configured" in page
    saved = admin.post("/settings/ai", data={"purpose": "ask", "model": "haiku", "custom": "", "timeout_s": "90"},
                       headers=ORIGIN)
    assert "Saved" in saved.text
    store = SettingsStore(world.settings.data_dir / "dialo.db")
    assert store.model("ask", "sonnet") == "haiku" and store.timeout("ask", 120) == 90
    custom = admin.post("/settings/ai", data={"purpose": "analysis", "model": "custom", "custom": "claude-opus-4-1",
                                              "timeout_s": "600"}, headers=ORIGIN)
    assert "Saved" in custom.text and store.model("analysis", "sonnet") == "claude-opus-4-1"
    bad = admin.post("/settings/ai", data={"purpose": "analysis", "model": "custom", "custom": "gpt-4",
                                           "timeout_s": "600"}, headers=ORIGIN)
    assert "Claude model" in unescape(bad.text)


def test_the_model_test_shows_time_or_the_error_class_only(world, monkeypatch):
    admin = world.client(ADMIN)

    class Works:
        def __init__(self, model, timeout_s):
            self.model = model

        def complete_json(self, **kwargs):
            return {"ok": True}

    monkeypatch.setattr(web_ai_settings, "make_backend", Works)
    assert "answered" in admin.post("/settings/ai/test", data={"purpose": "analysis"}, headers=ORIGIN).text

    class Breaks(Works):
        def complete_json(self, **kwargs):
            raise LlmError("secret detail from stderr")

    monkeypatch.setattr(web_ai_settings, "make_backend", Breaks)
    failed = admin.post("/settings/ai/test", data={"purpose": "analysis"}, headers=ORIGIN).text
    assert "LlmError" in failed and "secret detail" not in failed


def test_health_shows_services_capabilities_disk_and_redacted_calendar_errors(world, monkeypatch, tmp_path):
    admin = world.client(ADMIN)
    world.operator_engine.calendar_config = {**world.operator_engine.calendar_config, "ics_url_set": True}
    world.operator_engine.sync_result = {"last_sync": "2026-12-08T09:00:00+00:00",
                                         "last_error": "fetch https://outlook.office365.com/owa/calendar/SECRET/c.ics: 404"}
    env = tmp_path / "engine.env"
    env.write_text("ADMIN_TOKEN=do-not-show\nBROWSER_IMAGE=vexaai/vexa-bot:v0.12.29-dialo-video\n"
                   "VEXA_VIDEO_RECORDING=1\n", encoding="utf-8")
    monkeypatch.setenv("DIALO_ENGINE_ENV_FILE", str(env))
    page = unescape(admin.get("/admin/health").text)
    assert "Meeting engine" in page and "12 ms" in page and "stt" in page and "object_storage" in page
    assert "v0.12.29-dialo-video" in page and "do-not-show" not in page and "ADMIN_TOKEN" not in page
    assert "vexa" not in page.split("</head>", 1)[1].lower()           # the version, not the engine's image name
    assert "SECRET" not in page and "[link]" in page and "free" in page


def test_health_reports_a_service_that_is_down(world, monkeypatch):
    admin = world.client(ADMIN)
    monkeypatch.setattr(health_probe, "probe",
                        lambda url, timeout_s=2.0: health_probe.Probe(False, 2000, None, {}, "ConnectError"))
    page = admin.get("/admin/health").text
    assert "ConnectError" in page and "pill bad" in page


def test_probe_handles_errors_and_bad_json():
    ok = health_probe.probe("http://x/health", transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"a": 1})))
    assert ok.ok and ok.body == {"a": 1}
    not_json = health_probe.probe("http://x/health", transport=httpx.MockTransport(lambda r: httpx.Response(200, text="hi")))
    assert not_json.ok and not_json.body == {}

    def refuse(request):
        raise httpx.ConnectError("no")
    down = health_probe.probe("http://x/health", transport=httpx.MockTransport(refuse))
    assert not down.ok and down.error == "ConnectError"
    failing = health_probe.probe("http://x/health", transport=httpx.MockTransport(lambda r: httpx.Response(503, json={})))
    assert not failing.ok and failing.status == 503


def test_engine_env_reads_only_the_two_safe_keys(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# c\nADMIN_TOKEN=x\nBROWSER_IMAGE='img:tag'\nVEXA_VIDEO_RECORDING=0\n", encoding="utf-8")
    assert health_probe.engine_env(env) == {"BROWSER_IMAGE": "img:tag", "VEXA_VIDEO_RECORDING": "0"}
    assert health_probe.engine_env(tmp_path / "missing") == {}


def test_mcp_page_lists_tools_with_a_placeholder_key(world):
    admin = world.client(ADMIN)
    page = unescape(admin.get("/settings/mcp").text)
    assert all(tool in page for tool, _about in MCP_TOOLS) and len(MCP_TOOLS) == 14
    assert "<your Dialo API key>" in page and "http://127.0.0.1:18056/mcp" in page
    assert "key-1-" not in page                                    # never a real key


@pytest.mark.parametrize("public, shown, hidden", [
    ("", "Ask your admin for the MCP address", "http://gateway:8000"),
    ("https://mcp.example.test/mcp", "https://mcp.example.test/mcp", "http://gateway:8000"),
])
def test_behind_the_proxy_the_mcp_page_never_shows_the_engines_own_address(tmp_path, public, shown, hidden):
    world = World(tmp_path, behind_proxy=True, engine_url="http://gateway:8000", public_mcp_url=public)
    page = unescape(world.client(ADMIN).get("/settings/mcp").text)
    assert shown in page and hidden not in page and "this computer only" not in page
