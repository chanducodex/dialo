"""Which Claude back end Dialo runs on, told honestly: the AI models Test uses the same choice as analysis and
Dialo AI, and AI models, Connections and System health name the back end and its data terms."""
from html import unescape
from types import SimpleNamespace

import pytest

from dialo_intel import ai_backend, health_probe, web_ai_settings
from dialo_intel.llm import ClaudeCliBackend, LlmError
from dialo_intel.llm_api import ClaudeApiBackend, build_backends
from dialo_intel.settings_store import SettingsStore
from tests.fakes import ORIGIN, World

ADMIN, SAM = "admin@example.test", "sam@example.test"
KEY = "sk-ant-test-NOT-A-REAL-KEY-4321"
API_TERMS = "Claude API: commercial terms, so Anthropic doesn't train on your meetings."
CLI_TERMS = "Claude subscription: consumer terms. Check them before recording customer calls."


class FakeClient:
    """Stands in for anthropic.Anthropic."""

    def __init__(self, **options):
        self.options, self.requests = options, []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **request):
        self.requests.append(request)
        return SimpleNamespace(stop_reason="end_turn", stop_details=None,
                               content=[SimpleNamespace(type="text", text='{"ok": true}')],
                               usage=SimpleNamespace(input_tokens=3, output_tokens=2))


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "DIALO_ANTHROPIC_KEY_FILE", "DIALO_LLM"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(health_probe, "probe",
                        lambda url, timeout_s=2.0, transport=None: health_probe.Probe(True, 3, 200, {}, ""))


@pytest.mark.parametrize("env", [{}, {"ANTHROPIC_API_KEY": KEY}, {"ANTHROPIC_API_KEY": KEY, "DIALO_LLM": "cli"},
                                 {"DIALO_LLM": "api"}, {"DIALO_LLM": "openai"}, {"DIALO_LLM": "auto", "ANTHROPIC_API_KEY": KEY},
                                 {"DIALO_ANTHROPIC_KEY_FILE": "/no/such/key-file"}])
def test_the_shown_back_end_is_the_one_production_builds(tmp_path, env):
    shown = ai_backend.choose(env)
    try:
        _analysis, _ask, label = build_backends(SettingsStore(tmp_path / "s.db"), cli_model="sonnet",
                                                analysis_timeout_s=600, ask_timeout_s=120, env=env)
    except LlmError as error:
        assert shown.kind == "" and shown.problem == str(error)
        return
    assert shown.kind == ("api" if label == "claude-api" else "cli") and shown.problem == ""


def test_with_a_key_the_test_backend_is_the_api_and_answers_through_it():
    backend = web_ai_settings.make_backend("opus", 60, env={"ANTHROPIC_API_KEY": KEY}, client_factory=FakeClient)
    assert isinstance(backend, ClaudeApiBackend) and backend.model == "claude-opus-5-5"
    assert backend.complete_json(system="s", prompt="p", stdin_text="", schema={}) == {"ok": True}


def test_without_a_key_the_test_backend_is_claude_code():
    backend = web_ai_settings.make_backend("sonnet", 60, env={})
    assert isinstance(backend, ClaudeCliBackend) and backend.model == "sonnet"


def test_settings_the_app_cant_run_on_make_the_test_fail_with_their_reason():
    with pytest.raises(LlmError, match="needs ANTHROPIC_API_KEY"):
        web_ai_settings.make_backend("sonnet", 60, env={"DIALO_LLM": "api"})


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.client(ADMIN)
    return w


def test_the_test_button_reports_the_api_back_end_model_and_time(world, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    real = web_ai_settings.make_backend
    monkeypatch.setattr(web_ai_settings, "make_backend",
                        lambda model, timeout_s: real(model, timeout_s, client_factory=FakeClient))
    page = unescape(world.client(ADMIN).post("/settings/ai/test", data={"purpose": "analysis"}, headers=ORIGIN).text)
    assert "Claude API answered in" in page and "claude-" in page and KEY not in page


def recording_factory(made: list):
    def factory(**options):
        made.append(FakeClient(**options))
        return made[-1]
    return factory


def test_with_no_model_chosen_the_test_uses_the_model_analysis_uses(world, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    made = []
    analysis, _ask, _label = build_backends(SettingsStore(world.settings.data_dir / "dialo.db"),
                                            cli_model=world.settings.claude_model, analysis_timeout_s=600,
                                            ask_timeout_s=120, client_factory=recording_factory(made))
    analysis.complete_json(system="s", prompt="p", stdin_text="", schema={})
    production = made[-1].requests[0]["model"]
    real = web_ai_settings.make_backend
    monkeypatch.setattr(web_ai_settings, "make_backend",
                        lambda model, timeout_s: real(model, timeout_s, client_factory=recording_factory(made)))
    admin = world.client(ADMIN)
    page = unescape(admin.post("/settings/ai/test", data={"purpose": "analysis"}, headers=ORIGIN).text)
    assert made[-1].requests[0]["model"] == production and f"with {production}" in page
    shown = unescape(admin.get("/settings/ai").text)
    assert "Test opus" in shown and "Test sonnet" not in shown       # the model analysis runs on, by its short name


def test_an_api_test_that_fails_says_why_in_dialos_words(world, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)

    class Refused:
        model = "claude-opus-5-5"

        def complete_json(self, **kwargs):
            raise LlmError("The Anthropic API key was refused. Check ANTHROPIC_API_KEY.")
    monkeypatch.setattr(web_ai_settings, "make_backend", lambda model, timeout_s: Refused())
    page = unescape(world.client(ADMIN).post("/settings/ai/test", data={"purpose": "analysis"}, headers=ORIGIN).text)
    assert "The Anthropic API key was refused" in page and KEY not in page


def test_ai_models_names_the_api_and_its_terms(world, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    page = unescape(world.client(ADMIN).get("/settings/ai").text)
    assert API_TERMS in page and "Claude Code wasn't found" not in page and KEY not in page


def test_ai_models_names_the_subscription_and_its_terms(world):
    page = unescape(world.client(ADMIN).get("/settings/ai").text)
    assert "Claude Code subscription" in page and CLI_TERMS in page


def test_ai_models_shows_settings_the_ai_cant_run_on(world, monkeypatch):
    monkeypatch.setenv("DIALO_LLM", "api")
    page = unescape(world.client(ADMIN).get("/settings/ai").text)
    assert "DIALO_LLM=api needs ANTHROPIC_API_KEY" in page


def test_connections_names_the_back_end_and_its_terms(world, monkeypatch):
    world.client(SAM)
    assert CLI_TERMS in unescape(world.client(SAM).get("/connections").text)
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    page = unescape(world.client(SAM).get("/connections").text)
    assert API_TERMS in page and KEY not in page


def test_health_names_the_back_end_and_its_terms(world, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    page = unescape(world.client(ADMIN).get("/admin/health").text)
    assert "Claude API" in page and API_TERMS in page and KEY not in page
