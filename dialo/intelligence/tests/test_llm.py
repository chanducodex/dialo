import json
import subprocess

import pytest

from dialo_intel.llm import ClaudeCliBackend, LlmError


class FakeRun:
    def __init__(self, stdout="", returncode=0, stderr=""):
        self.stdout, self.returncode, self.stderr = stdout, returncode, stderr
        self.calls = []

    def __call__(self, args, **kwargs):
        self.calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, self.returncode, self.stdout, self.stderr)


def test_structured_output_is_returned_and_input_goes_through_stdin():
    fake = FakeRun(json.dumps({"is_error": False, "structured_output": {"ok": 1}, "total_cost_usd": 0.01}))
    backend = ClaudeCliBackend(model="sonnet", runner=fake)
    out = backend.complete_json(system="sys", prompt="do it", stdin_text="TRANSCRIPT", schema={"type": "object"})
    assert out == {"ok": 1}
    args, kwargs = fake.calls[0]
    assert "--json-schema" in args and "--model" in args and "sonnet" in args
    assert kwargs["input"] == "TRANSCRIPT"
    assert "TRANSCRIPT" not in " ".join(args)  # meeting text never lands on the command line


def test_cli_failure_raises_a_clear_error():
    with pytest.raises(LlmError, match="exit 1"):
        ClaudeCliBackend(runner=FakeRun(returncode=1, stderr="boom")).complete_json(
            system="s", prompt="p", stdin_text="t", schema={})


def test_error_result_raises():
    fake = FakeRun(json.dumps({"is_error": True, "result": "rate limited"}))
    with pytest.raises(LlmError, match="rate limited"):
        ClaudeCliBackend(runner=fake).complete_json(system="s", prompt="p", stdin_text="t", schema={})


def test_windows_cmd_launcher_is_bypassed_for_the_real_exe(tmp_path, monkeypatch):
    from dialo_intel import llm

    exe = tmp_path / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    monkeypatch.delenv("DIALO_CLAUDE_BIN", raising=False)
    monkeypatch.setattr(llm.shutil, "which", lambda name: str(tmp_path / "claude.CMD"))
    assert llm.resolve_claude_executable() == str(exe)
    monkeypatch.setenv("DIALO_CLAUDE_BIN", "C:/custom/claude.exe")
    assert llm.resolve_claude_executable() == "C:/custom/claude.exe"


def test_missing_structured_output_falls_back_to_json_in_result_text():
    fake = FakeRun(json.dumps({"is_error": False, "result": 'Here it is: {"ok": 2}'}))
    assert ClaudeCliBackend(runner=fake).complete_json(system="s", prompt="p", stdin_text="t", schema={}) == {"ok": 2}
