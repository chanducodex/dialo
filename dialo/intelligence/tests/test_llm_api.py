"""The Claude API back end: same contract as the CLI, structured outputs, clean errors, the key kept secret."""
from types import SimpleNamespace

import anthropic
import httpx2
import pytest

from dialo_intel.llm import LlmError
from dialo_intel.llm_api import (DEFAULT_MODEL, FALLBACK_BETA, ClaudeApiBackend, StoredApiBackend, api_model,
                                 build_backends, read_api_key)
from dialo_intel.settings_store import SettingsStore, StoredModelBackend

KEY = "sk-ant-test-NOT-A-REAL-KEY-1234"
SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"],
          "additionalProperties": False}
URL = "https://api.anthropic.com/v1/messages"


def reply(text='{"answer": "yes"}', stop="end_turn", details=None):
    return SimpleNamespace(stop_reason=stop, stop_details=details,
                           content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)],
                           usage=SimpleNamespace(input_tokens=10, output_tokens=5))


class FakeClient:
    """Stands in for anthropic.Anthropic: records how it was built and every request."""

    made: list = []

    def __init__(self, **options):
        self.options, self.requests, self.answer = options, [], reply()
        FakeClient.made.append(self)
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **request):
        self.requests.append(request)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture(autouse=True)
def fresh():
    FakeClient.made = []


def backend(**kw):
    return ClaudeApiBackend(KEY, client_factory=FakeClient, **kw)


def status_error(cls, code, message="nope"):
    return cls(message, response=httpx2.Response(code, request=httpx2.Request("POST", URL)), body=None)


# ---- models and keys -------------------------------------------------------------------------------
@pytest.mark.parametrize("name, model", [("opus", "claude-opus-5-5"), ("Sonnet", "claude-sonnet-5-5"),
                                         ("haiku", "claude-haiku-5-5"), ("claude-haiku-5-5", "claude-haiku-5-5"),
                                         ("", DEFAULT_MODEL), ("gpt-9; rm -rf /", DEFAULT_MODEL)])
def test_models_are_aliases_or_claude_ids(name, model):
    assert api_model(name) == model


def test_the_key_comes_from_the_environment_or_a_key_file(tmp_path):
    key_file = tmp_path / "anthropic.key"
    key_file.write_text(f"  {KEY}\n", encoding="utf-8")
    assert read_api_key({"ANTHROPIC_API_KEY": KEY}) == KEY
    assert read_api_key({"DIALO_ANTHROPIC_KEY_FILE": str(key_file)}) == KEY
    assert read_api_key({}) is None
    (tmp_path / "empty.key").write_text("", encoding="utf-8")
    assert read_api_key({"DIALO_ANTHROPIC_KEY_FILE": str(tmp_path / "empty.key")}) is None
    with pytest.raises(LlmError, match="can't be read"):
        read_api_key({"DIALO_ANTHROPIC_KEY_FILE": str(tmp_path / "missing.key")})


def test_the_key_never_shows_in_repr(tmp_path):
    store = SettingsStore(tmp_path / "s.db")
    for thing in (backend(), StoredApiBackend(store, "ask", KEY, client_factory=FakeClient)):
        assert KEY not in repr(thing)


def test_no_key_is_refused():
    with pytest.raises(LlmError, match="No Anthropic API key"):
        ClaudeApiBackend("", client_factory=FakeClient)


# ---- the request -----------------------------------------------------------------------------------
def test_one_request_with_the_schema_the_material_and_a_fallback():
    api = backend(model="sonnet", timeout_s=120)
    assert api.complete_json(system="SYS", prompt="Answer it.", stdin_text="Sam: hello", schema=SCHEMA) == {"answer": "yes"}
    client = FakeClient.made[0]
    assert client.options == {"api_key": KEY, "timeout": 120.0, "max_retries": 3}
    request = client.requests[0]
    assert request["model"] == "claude-sonnet-5-5" and request["system"] == "SYS"
    assert request["output_config"] == {"format": {"type": "json_schema", "schema": SCHEMA}}
    assert request["betas"] == [FALLBACK_BETA] and request["fallbacks"] == "default"
    content = request["messages"][0]["content"]
    assert content.index("Sam: hello") < content.index("Answer it.")    # material first, instruction last
    assert "temperature" not in request and "thinking" not in request


@pytest.mark.parametrize("answer, words", [
    (reply(stop="refusal", details=SimpleNamespace(category="cyber")), "declined this request (cyber)"),
    (reply(stop="max_tokens"), "cut off"),
    (reply(text="not json"), "not valid JSON"),
    (reply(text="[1, 2]"), "not a JSON object"),
])
def test_unusable_answers_become_clear_errors(answer, words):
    api = backend()
    FakeClient.made[0].answer = answer
    with pytest.raises(LlmError, match=words.replace("(", r"\(").replace(")", r"\)")):
        api.complete_json(system="S", prompt="P", stdin_text="T", schema=SCHEMA)


@pytest.mark.parametrize("error, words", [
    (lambda: status_error(anthropic.AuthenticationError, 401), "key was refused"),
    (lambda: status_error(anthropic.PermissionDeniedError, 403), "isn't allowed"),
    (lambda: status_error(anthropic.NotFoundError, 404), "isn't available"),
    (lambda: status_error(anthropic.RateLimitError, 429), "rate limiting"),
    (lambda: status_error(anthropic.BadRequestError, 400, "schema too deep"), "refused the request \\(400\\): schema too deep"),
    (lambda: status_error(anthropic.InternalServerError, 529), "failed \\(529\\)"),
    (lambda: anthropic.APITimeoutError(request=httpx2.Request("POST", URL)), "too long"),
    (lambda: anthropic.APIConnectionError(request=httpx2.Request("POST", URL)), "can't reach"),
])
def test_api_errors_become_clean_messages_without_the_key(error, words):
    api = backend()
    FakeClient.made[0].answer = error()
    with pytest.raises(LlmError, match=words) as raised:
        api.complete_json(system="S", prompt="P", stdin_text="secret meeting text", schema=SCHEMA)
    assert KEY not in str(raised.value) and "secret meeting text" not in str(raised.value)


# ---- admins' AI settings and choosing the back end --------------------------------------------------
def test_the_stored_model_and_time_limit_apply_to_the_next_call(tmp_path):
    store = SettingsStore(tmp_path / "s.db")
    api = StoredApiBackend(store, "analysis", KEY, default_timeout_s=600, client_factory=FakeClient)
    api.complete_json(system="S", prompt="P", stdin_text="T", schema=SCHEMA)
    store.save_ai("analysis", "haiku", 300)
    api.complete_json(system="S", prompt="P", stdin_text="T", schema=SCHEMA)
    api.complete_json(system="S", prompt="P", stdin_text="T", schema=SCHEMA)
    assert [c.requests[0]["model"] for c in FakeClient.made] == [DEFAULT_MODEL, "claude-haiku-5-5"]
    assert FakeClient.made[1].options["timeout"] == 300.0 and len(FakeClient.made[1].requests) == 2   # client reused


def test_backends_follow_dialo_llm_and_the_key(tmp_path):
    store = SettingsStore(tmp_path / "s.db")
    choose = lambda env: build_backends(store, cli_model="sonnet", analysis_timeout_s=600, ask_timeout_s=120,  # noqa: E731
                                        env=env, client_factory=FakeClient)
    analysis, ask, label = choose({"ANTHROPIC_API_KEY": KEY})
    assert isinstance(analysis, StoredApiBackend) and isinstance(ask, StoredApiBackend) and label == "claude-api"
    assert ask.default_timeout_s == 120
    analysis, _ask, label = choose({})
    assert isinstance(analysis, StoredModelBackend) and label == "claude-cli:sonnet"
    analysis, _ask, _label = choose({"ANTHROPIC_API_KEY": KEY, "DIALO_LLM": "cli"})
    assert isinstance(analysis, StoredModelBackend)
    with pytest.raises(LlmError, match="needs ANTHROPIC_API_KEY"):
        choose({"DIALO_LLM": "api"})
    with pytest.raises(LlmError, match="must be 'api' or 'cli'"):
        choose({"DIALO_LLM": "openai"})
