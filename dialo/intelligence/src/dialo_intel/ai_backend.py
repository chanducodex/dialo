"""Which Claude back end Dialo's AI runs on, and its data terms, in plain words.

`choose` follows the same rules as `llm_api.build_backends`, which builds the back ends analysis and Dialo AI use:
DIALO_LLM=api or cli forces one; unset (or auto) means the Claude API when a key is configured, else Claude Code on
this machine. The AI models Test calls the same back end through `backend_for_test`. Nothing here returns or
shows a key.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping

from dialo_intel.llm import ClaudeCliBackend, LlmError
from dialo_intel.llm_api import ALIASES, DEFAULT_MODEL, ClaudeApiBackend, ClientFactory, read_api_key

API, CLI = "api", "cli"
LABELS = {API: "Claude API", CLI: "Claude Code subscription"}
TERMS = {API: "Claude API: commercial terms, so Anthropic doesn't train on your meetings.",
         CLI: "Claude subscription: consumer terms. Check them before recording customer calls."}
MODES = ("", "auto", API, CLI)


@dataclass(frozen=True)
class AiBackend:
    kind: str                    # API, CLI, or "" when the settings leave the AI unable to run
    problem: str = ""            # why it can't run (names settings, never a value)

    @property
    def label(self) -> str:
        return LABELS.get(self.kind, "Not usable")

    @property
    def terms(self) -> str:
        return TERMS.get(self.kind, "")


def _mode(env: Mapping[str, str]) -> str:
    return (env.get("DIALO_LLM") or "").strip().lower()


def _key(env: Mapping[str, str]) -> str | None:
    """The API key production would use (None: none, or DIALO_LLM=cli). LlmError when it can't be read."""
    return None if _mode(env) == CLI else read_api_key(env)


def choose(env: Mapping[str, str] | None = None) -> AiBackend:
    env = os.environ if env is None else env
    if _mode(env) not in MODES:
        return AiBackend("", "DIALO_LLM must be 'api' or 'cli' (or 'auto').")
    try:
        key = _key(env)
    except LlmError as error:
        return AiBackend("", str(error))
    if _mode(env) == API and not key:
        return AiBackend("", "DIALO_LLM=api needs ANTHROPIC_API_KEY or DIALO_ANTHROPIC_KEY_FILE.")
    return AiBackend(API if key else CLI)


def default_model(kind: str, cli_model: str) -> str:
    """The model analysis and Dialo AI use while an admin hasn't chosen one: on the Claude API its own default (by its
    short name when it has one, as AI models lists it), on Claude Code DIALO_CLAUDE_MODEL."""
    if kind != API:
        return cli_model
    return next((short for short, full in ALIASES.items() if full == DEFAULT_MODEL), DEFAULT_MODEL)


def backend_for_test(model: str, timeout_s: int, env: Mapping[str, str] | None = None,
                     client_factory: ClientFactory | None = None):
    """The back end Dialo's AI runs on, for one model, with no retries (a test should report what happened)."""
    env = os.environ if env is None else env
    chosen = choose(env)
    if chosen.problem:
        raise LlmError(chosen.problem)
    if chosen.kind == API:
        return ClaudeApiBackend(_key(env) or "", model=model, timeout_s=timeout_s, client_factory=client_factory,
                                max_retries=0)
    return ClaudeCliBackend(model=model, timeout_s=timeout_s)
