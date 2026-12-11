"""Claude through the Anthropic API: the production back end (a server can't use a personal Claude Code sign-in).

Same contract as `llm.ClaudeCliBackend.complete_json`: a system prompt, an instruction, the meeting
material, and a JSON schema the answer must match (structured outputs). The SDK retries 429, 5xx and
connection errors with backoff. The API key comes only from ANTHROPIC_API_KEY or the file named by
DIALO_ANTHROPIC_KEY_FILE; it is never logged and never shown by repr().

`build_backends` picks the back end: DIALO_LLM=api or cli; unset or auto means the API when a key is
configured, else the Claude Code CLI. Either way the model and time limit come from the admins' AI
settings (`settings_store`) on every call.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping

import anthropic

from dialo_intel.llm import LlmError
from dialo_intel.settings_store import SettingsStore, StoredModelBackend

log = logging.getLogger("dialo.claude")

DEFAULT_MODEL = "claude-opus-5-5"
ALIASES = {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5", "haiku": "claude-haiku-5-5"}
MODEL_ID = re.compile(r"claude-[a-z0-9][a-z0-9.\-]{2,60}")
MAX_TOKENS = 16000             # room for the full meeting report; non-streaming stays well inside SDK timeouts
MAX_RETRIES = 3
ANALYSIS_RETRIES = 1           # a meeting's analysis is bounded at two tries; its queue retries outages itself, later
FALLBACK_BETA = "server-side-fallback-2026-07-01"   # a policy decline is retried on Anthropic's default fallback

ClientFactory = Callable[..., Any]


def api_model(name: str | None) -> str:
    """A Claude API model id: CLI aliases (opus, sonnet, haiku) map to the current models; junk -> default."""
    raw = (name or "").strip().lower()
    if raw in ALIASES:
        return ALIASES[raw]
    return raw if MODEL_ID.fullmatch(raw) else DEFAULT_MODEL


def read_api_key(env: Mapping[str, str] | None = None) -> str | None:
    """The Anthropic API key from ANTHROPIC_API_KEY, else the file DIALO_ANTHROPIC_KEY_FILE names; None if neither."""
    env = os.environ if env is None else env
    key = (env.get("ANTHROPIC_API_KEY") or "").strip()
    if key:
        return key
    path = (env.get("DIALO_ANTHROPIC_KEY_FILE") or "").strip()
    if not path:
        return None
    try:
        text = Path(path).read_text(encoding="utf-8").strip()
    except OSError as error:
        raise LlmError("The Anthropic API key file can't be read (DIALO_ANTHROPIC_KEY_FILE).") from error
    return text or None


def _material(prompt: str, stdin_text: str) -> str:
    # The meeting material first, the instruction last: long context before the question reads best.
    return f"<material>\n{stdin_text}\n</material>\n\n{prompt}"


def _parse(response: Any) -> dict:
    if response.stop_reason == "refusal":
        details = getattr(response, "stop_details", None)
        category = getattr(details, "category", None) if details else None
        raise LlmError(f"Claude declined this request{f' ({category})' if category else ''}.")
    if response.stop_reason == "max_tokens":
        raise LlmError("Claude's answer was cut off before it finished (max_tokens).")
    text = next((block.text for block in response.content if getattr(block, "type", "") == "text"), "")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as error:
        raise LlmError("Claude's answer was not valid JSON.") from error
    if not isinstance(parsed, dict):
        raise LlmError("Claude's answer was not a JSON object.")
    return parsed


def _explain(error: Exception, model: str) -> LlmError:
    """A clean message for an SDK error, most specific first. Never includes the key or the material."""
    if isinstance(error, anthropic.AuthenticationError):
        return LlmError("The Anthropic API key was refused. Check ANTHROPIC_API_KEY.")
    if isinstance(error, anthropic.PermissionDeniedError):
        return LlmError("This Anthropic API key isn't allowed to use Claude here.")
    if isinstance(error, anthropic.NotFoundError):
        return LlmError(f"The Claude model {model} isn't available to this API key.")
    if isinstance(error, anthropic.RateLimitError):
        return LlmError("The Anthropic API is rate limiting Dialo, even after retries. Try again in a minute.")
    if isinstance(error, anthropic.BadRequestError):
        return LlmError(f"The Anthropic API refused the request (400): {str(error.message)[:200]}")
    if isinstance(error, anthropic.APITimeoutError):
        return LlmError("Claude took too long to answer.")
    if isinstance(error, anthropic.APIConnectionError):
        return LlmError("Dialo can't reach the Anthropic API.")
    if isinstance(error, anthropic.APIStatusError):
        return LlmError(f"The Anthropic API failed ({error.status_code}). Try again later.")
    return LlmError(f"The Anthropic API call failed ({error.__class__.__name__}).")


class ClaudeApiBackend:
    """One Claude model behind the Anthropic API. Holds one SDK client (connection pooling)."""

    def __init__(self, api_key: str, model: str = DEFAULT_MODEL, timeout_s: int = 600,
                 client_factory: ClientFactory | None = None, max_retries: int = MAX_RETRIES) -> None:
        if not api_key:
            raise LlmError("No Anthropic API key configured.")
        self.model, self.timeout_s = api_model(model), int(timeout_s)
        self._client = (client_factory or anthropic.Anthropic)(api_key=api_key, timeout=float(self.timeout_s),
                                                               max_retries=max_retries)

    def __repr__(self) -> str:
        return f"ClaudeApiBackend(model={self.model!r}, timeout_s={self.timeout_s})"

    def complete_json(self, *, system: str, prompt: str, stdin_text: str, schema: dict) -> dict:
        started = time.monotonic()
        try:
            response = self._client.beta.messages.create(
                model=self.model, max_tokens=MAX_TOKENS, system=system,
                messages=[{"role": "user", "content": _material(prompt, stdin_text)}],
                output_config={"format": {"type": "json_schema", "schema": schema}},
                betas=[FALLBACK_BETA], fallbacks="default")
        except anthropic.AnthropicError as error:
            log.warning("claude api %s failed: %s", self.model, error.__class__.__name__)
            raise _explain(error, self.model) from error
        usage = getattr(response, "usage", None)
        log.info("claude api %s answered in %.1fs (%s in, %s out tokens)", self.model, time.monotonic() - started,
                 getattr(usage, "input_tokens", "?"), getattr(usage, "output_tokens", "?"))
        return _parse(response)


class StoredApiBackend:
    """The API back end with the model and time limit an admin chose on the AI settings page (read per call)."""

    def __init__(self, store: SettingsStore, purpose: str, api_key: str, default_model: str = DEFAULT_MODEL,
                 default_timeout_s: int = 600, client_factory: ClientFactory | None = None,
                 timeout_cap: int | None = None, max_retries: int = MAX_RETRIES) -> None:
        self.store, self.purpose = store, purpose
        self.default_model, self.default_timeout_s = default_model, default_timeout_s
        self._key, self._factory = api_key, client_factory
        self.timeout_cap, self.max_retries = timeout_cap, max_retries
        self._backends: dict[tuple[str, int], ClaudeApiBackend] = {}
        self._capped: dict[int, StoredApiBackend] = {}
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return f"StoredApiBackend(purpose={self.purpose!r})"

    def _backend(self) -> ClaudeApiBackend:
        seconds = self.store.timeout(self.purpose, self.default_timeout_s)
        choice = (api_model(self.store.model(self.purpose, self.default_model)),
                  min(seconds, self.timeout_cap) if self.timeout_cap else seconds)
        with self._lock:
            found = self._backends.get(choice)
            if found is None:
                found = ClaudeApiBackend(self._key, model=choice[0], timeout_s=choice[1], client_factory=self._factory,
                                         max_retries=self.max_retries)
                self._backends = {**self._backends, choice: found}
            return found

    def capped(self, seconds: int) -> "StoredApiBackend":
        """The same model with each call over within `seconds`, and no retries: a retry could only finish after the
        person was told it took too long. Kept per limit, so its SDK clients and their connections are reused."""
        with self._lock:
            found = self._capped.get(int(seconds))
            if found is None:
                found = StoredApiBackend(self.store, self.purpose, self._key, self.default_model, self.default_timeout_s,
                                         self._factory, timeout_cap=int(seconds), max_retries=0)
                self._capped = {**self._capped, int(seconds): found}
            return found

    def complete_json(self, *, system: str, prompt: str, stdin_text: str, schema: dict) -> dict:
        return self._backend().complete_json(system=system, prompt=prompt, stdin_text=stdin_text, schema=schema)


def build_backends(store: SettingsStore, *, cli_model: str, analysis_timeout_s: int, ask_timeout_s: int,
                   env: Mapping[str, str] | None = None, client_factory: ClientFactory | None = None):
    """(analysis back end, Dialo AI back end, label for stored reports) from DIALO_LLM and the key settings."""
    env = os.environ if env is None else env
    mode = (env.get("DIALO_LLM") or "").strip().lower()
    if mode not in ("", "auto", "api", "cli"):
        raise LlmError("DIALO_LLM must be 'api' or 'cli' (or 'auto').")
    key = read_api_key(env) if mode != "cli" else None
    if mode == "api" and not key:
        raise LlmError("DIALO_LLM=api needs ANTHROPIC_API_KEY or DIALO_ANTHROPIC_KEY_FILE.")
    if key:
        return (StoredApiBackend(store, "analysis", key, DEFAULT_MODEL, analysis_timeout_s, client_factory,
                                 max_retries=ANALYSIS_RETRIES),
                StoredApiBackend(store, "ask", key, DEFAULT_MODEL, ask_timeout_s, client_factory),
                "claude-api")
    return (StoredModelBackend(store, "analysis", cli_model, analysis_timeout_s),
            StoredModelBackend(store, "ask", cli_model, ask_timeout_s),
            f"claude-cli:{cli_model}")
