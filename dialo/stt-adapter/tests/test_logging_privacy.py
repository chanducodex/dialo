"""Nothing sensitive may reach a log: not audio, transcript text, prompts, keys or tokens."""

import logging

import httpx
import pytest
from fastapi.testclient import TestClient

from helpers import (
    DG_KEY, EL_KEY, TOKEN, Script, deepgram_json, elevenlabs_json, json_response, make_wav, post_transcription,
    settings_for,
)
from stt_adapter.app import create_app
from stt_adapter.logsafe import log_event

TRANSCRIPT_WORD = "ZEBRAQUARTZ"
PROMPT = "PROMPTMARKER99 previous confirmed sentence"
WRONG_TOKEN = "WRONGTOKENMARK-0123456789abcdef"
# 16 distinctive PCM bytes at the start of the audio (little-endian int16 samples)
AUDIO_MARK = bytes.fromhex("0123456789abcdef0fedcba987654321")
WAV = make_wav(AUDIO_MARK + b"\x10\x00" * 16000)

SECRETS = [TRANSCRIPT_WORD, "PROMPTMARKER99", WRONG_TOKEN, TOKEN, DG_KEY, EL_KEY, AUDIO_MARK.hex(), repr(AUDIO_MARK), "ZEBRASECRET"]


def words():
    return [(TRANSCRIPT_WORD, 0.0, 0.4), ("second.", 0.5, 0.9)]


def everything_logged(caplog, capsys) -> str:
    out = capsys.readouterr()
    return "\n".join([r.getMessage() + " " + str(r.args) + " " + (r.exc_text or "") for r in caplog.records] + [out.out, out.err])


def assert_clean(text: str):
    for secret in SECRETS:
        assert secret not in text, f"{secret!r} leaked into logs"


@pytest.fixture(autouse=True)
def capture_all(caplog):
    caplog.set_level(logging.DEBUG)


def run_deepgram(script, caplog, capsys, **kw):
    app = create_app(settings_for("deepgram"), transport=script.transport)
    with TestClient(app, raise_server_exceptions=False) as c:
        r = post_transcription(c, WAV, language="en", prompt=PROMPT, **kw)
    return r, everything_logged(caplog, capsys)


def test_success_logs_sizes_and_status_but_no_content(caplog, capsys):
    r, logs = run_deepgram(Script(json_response(deepgram_json(words()))), caplog, capsys)
    assert r.status_code == 200 and TRANSCRIPT_WORD in r.text  # the text is in the response, as it must be
    assert "provider=deepgram" in logs
    assert "status=200" in logs
    assert "audio_bytes=" in logs and "audio_s=" in logs
    assert_clean(logs)


@pytest.mark.parametrize("status", [400, 401, 402, 429, 500, 503])
def test_provider_errors_do_not_log_provider_text(caplog, capsys, status):
    body = {"err_code": "SOME_CODE", "err_msg": f"ZEBRASECRET {TRANSCRIPT_WORD}"}
    r, logs = run_deepgram(Script(json_response(body, status)), caplog, capsys)
    assert r.status_code != 200
    assert f"provider_status={status}" in logs
    assert_clean(logs)


@pytest.mark.parametrize("exc", [httpx.ReadTimeout("ZEBRASECRET"), httpx.ConnectError("ZEBRASECRET " + DG_KEY)])
def test_transport_errors_log_only_the_class(caplog, capsys, exc):
    r, logs = run_deepgram(Script(exc), caplog, capsys)
    assert r.status_code in (502, 504)
    assert type(exc).__name__ in logs
    assert_clean(logs)


def test_unexpected_exception_logs_only_its_type(caplog, capsys):
    class Boom:
        name = "boom"
        hosted = False
        model = "x"

        async def transcribe(self, wav, *, language, duration_s):
            raise RuntimeError(f"ZEBRASECRET {TRANSCRIPT_WORD} {PROMPT}")

    app = create_app(settings_for("fake"), provider=Boom())
    with TestClient(app, raise_server_exceptions=False) as c:
        r = post_transcription(c, WAV, prompt=PROMPT)
    logs = everything_logged(caplog, capsys)
    assert r.status_code == 500
    assert "RuntimeError" in logs
    assert_clean(logs)


def test_bad_token_attempts_are_logged_without_the_token(caplog, capsys):
    app = create_app(settings_for("fake"))
    with TestClient(app) as c:
        r = post_transcription(c, WAV, token=WRONG_TOKEN)
    logs = everything_logged(caplog, capsys)
    assert r.status_code == 401
    assert "status=401" in logs
    assert_clean(logs)


def test_rejected_uploads_do_not_log_content(caplog, capsys):
    app = create_app(settings_for("fake", max_audio_bytes=1000))
    with TestClient(app) as c:
        r = post_transcription(c, WAV, prompt=PROMPT)
    logs = everything_logged(caplog, capsys)
    assert r.status_code == 413
    assert_clean(logs)


def test_elevenlabs_flow_is_clean_too(caplog, capsys):
    script = Script(json_response({}, 500), json_response(elevenlabs_json(words())))
    app = create_app(settings_for("elevenlabs"), transport=script.transport)
    with TestClient(app) as c:
        r = post_transcription(c, WAV, language="en", prompt=PROMPT)
    logs = everything_logged(caplog, capsys)
    assert r.status_code == 200
    assert "provider=elevenlabs" in logs
    assert "retry" in logs
    assert_clean(logs)


def test_http_client_libraries_are_kept_quiet(caplog, capsys):
    run_deepgram(Script(json_response(deepgram_json(words()))), caplog, capsys)
    for name in ("httpx", "httpcore"):
        assert logging.getLogger(name).getEffectiveLevel() >= logging.WARNING


# ------------------------------------------------------------------ startup line


def test_hosted_provider_announces_that_audio_leaves_the_machine(caplog):
    app = create_app(settings_for("deepgram"), transport=Script().transport)
    with TestClient(app):
        pass
    lines = [r for r in caplog.records if "hosted transcription (demo): audio leaves this machine" in r.getMessage()]
    assert len(lines) == 1
    assert lines[0].levelno >= logging.WARNING
    assert "provider=deepgram" in lines[0].getMessage()
    assert DG_KEY not in lines[0].getMessage()


def test_fake_provider_does_not_make_that_claim(caplog):
    with TestClient(create_app(settings_for("fake"))):
        pass
    assert not any("audio leaves this machine" in r.getMessage() and "hosted transcription (demo)" in r.getMessage()
                   for r in caplog.records)
    assert any("no audio leaves this machine" in r.getMessage() for r in caplog.records)


def test_fake_provider_builds_no_http_client(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("network used by the fake provider")

    monkeypatch.setattr(httpx.AsyncClient, "send", refuse)
    app = create_app(settings_for("fake"))
    with TestClient(app) as c:
        assert app.state.http_client is None
        assert post_transcription(c, WAV).status_code == 200


# ------------------------------------------------------------------ the logging helper is safe by construction


def test_log_event_only_lets_safe_values_through(caplog):
    logger = logging.getLogger("stt_adapter.test")
    caplog.set_level(logging.INFO, logger="stt_adapter.test")
    log_event(logger, logging.INFO, "evt", provider="deepgram", status=200, audio_s=1.5, ok=True,
              text="hello world this is a transcript", prompt="has spaces", key="sk-live-abcdef0123456789",
              blob=b"\x01\x02", nested={"a": 1})
    msg = caplog.records[-1].getMessage()
    assert msg.startswith("evt ")
    assert "provider=deepgram" in msg and "status=200" in msg and "audio_s=1.5" in msg and "ok=true" in msg
    for leaked in ("hello", "transcript", "spaces", "sk-live", "\\x01"):
        assert leaked not in msg
    assert "text=?" in msg and "prompt=?" in msg and "blob=?" in msg and "nested=?" in msg
