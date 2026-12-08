"""Model backends. Phase 1 uses the Claude Code CLI already signed in on this machine.

A Claude subscription is a personal licence: once other people use Dialo, switch to an Atlas
Anthropic API key (a backend with the same `complete_json` signature).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Callable, Protocol

# The only variables the CLI gets: what a program needs to run (on Windows and Linux), a proxy, and the CLI's
# own sign-in (its config folder, or a CLAUDE_CODE_OAUTH_TOKEN). Everything else stays out, so no Dialo secret
# or API key (ANTHROPIC_API_KEY would also switch the CLI off the signed-in subscription) reaches it.
CLI_ENV = frozenset({
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "HOME", "USERPROFILE", "HOMEDRIVE",
    "HOMEPATH", "APPDATA", "LOCALAPPDATA", "USER", "USERNAME", "LOGNAME", "TEMP", "TMP", "TMPDIR", "LANG",
    "LC_ALL", "LC_CTYPE", "XDG_CONFIG_HOME", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "NODE_EXTRA_CA_CERTS",
    "SSL_CERT_FILE", "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_GIT_BASH_PATH",
})


class LlmError(RuntimeError):
    pass


class JsonModel(Protocol):
    def complete_json(self, *, system: str, prompt: str, stdin_text: str, schema: dict) -> dict: ...


Runner = Callable[..., subprocess.CompletedProcess]


def resolve_claude_executable() -> str:
    """Path to the real Claude Code program.

    On Windows, npm installs `claude.cmd`, a batch launcher. Running a .cmd file goes through
    cmd.exe, which re-parses arguments (the '|' characters inside the JSON schema become pipes),
    so the claude.exe it points at is used instead, and a bare .cmd is refused.
    DIALO_CLAUDE_BIN overrides the lookup.
    """
    override = os.environ.get("DIALO_CLAUDE_BIN", "").strip()
    if override:
        if override.lower().endswith((".cmd", ".bat")):
            raise LlmError("DIALO_CLAUDE_BIN must point at claude.exe, not a .cmd or .bat launcher.")
        return override
    found = shutil.which("claude") or "claude"
    if found.lower().endswith((".cmd", ".bat")):
        exe = Path(found).parent / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
        if exe.exists():
            return str(exe)
        raise LlmError("Only a claude.cmd launcher was found; set DIALO_CLAUDE_BIN to claude.exe.")
    return found


def _clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k.upper() in CLI_ENV}


class ClaudeCliBackend:
    """Calls `claude -p` with a JSON schema; the meeting text goes through stdin, never argv.

    The CLI runs with no tools, no MCP servers, no settings files, an empty working directory
    and no Dialo secrets in its environment, so a transcript can only influence the text it returns.
    """

    def __init__(self, model: str = "sonnet", timeout_s: int = 600, runner: Runner = subprocess.run,
                 executable: str | None = None) -> None:
        self.model = model
        self.timeout_s = timeout_s
        self.runner = runner
        self._executable = executable

    @property
    def executable(self) -> str:
        return self._executable or resolve_claude_executable()

    def complete_json(self, *, system: str, prompt: str, stdin_text: str, schema: dict) -> dict:
        args = [self.executable, "-p", prompt,
                "--output-format", "json",
                "--json-schema", json.dumps(schema),
                "--model", self.model,
                "--system-prompt", system,
                "--tools", "",
                "--strict-mcp-config",
                "--setting-sources", "",
                "--no-session-persistence"]
        try:
            with tempfile.TemporaryDirectory(prefix="dialo-claude-") as workdir:
                proc = self.runner(args, input=stdin_text, capture_output=True, text=True, encoding="utf-8",
                                   timeout=self.timeout_s, cwd=workdir, env=_clean_env())
        except subprocess.TimeoutExpired as error:
            raise LlmError(f"Claude CLI timed out after {self.timeout_s}s") from error
        except FileNotFoundError as error:
            raise LlmError("Claude CLI not found. Is Claude Code installed and on PATH?") from error
        if proc.returncode != 0:
            raise LlmError(f"Claude CLI failed (exit {proc.returncode}): {(proc.stderr or '').strip()[:300]}")
        return _parse_cli_output(proc.stdout)


def _parse_cli_output(stdout: str) -> dict:
    try:
        envelope = json.loads(stdout)
    except json.JSONDecodeError as error:
        raise LlmError(f"Claude CLI returned non-JSON output: {stdout[:200]!r}") from error
    if not isinstance(envelope, dict):
        raise LlmError("Claude CLI returned an unexpected payload")
    if envelope.get("is_error"):
        raise LlmError(f"Claude reported an error: {str(envelope.get('result'))[:300]}")
    if isinstance(envelope.get("structured_output"), dict):
        return envelope["structured_output"]
    match = re.search(r"\{.*\}", str(envelope.get("result") or ""), flags=re.S)
    if not match:
        raise LlmError("Claude returned no structured output")
    try:
        parsed = json.loads(match.group(0))
    except json.JSONDecodeError as error:
        raise LlmError("Claude's answer was not valid JSON") from error
    if not isinstance(parsed, dict):
        raise LlmError("Claude's answer was not a JSON object")
    return parsed
