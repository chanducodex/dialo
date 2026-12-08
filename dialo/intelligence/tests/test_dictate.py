"""Dictation in Chat: the browser records, Dialo forwards the audio to the transcription service and returns text."""
import logging

import httpx
import pytest

from dialo_intel.stt_client import (DictationError, DictationLimiter, SttClient, SttConfig, config_from_env,
                                    media_type, stt_endpoint)
from dialo_intel.web_dictate import dictate_router
from tests.fakes import ORIGIN, World

ADMIN = "admin@example.test"
AUDIO = b"\x1aE\xdf\xa3" + b"\x00" * 400          # starts like a WebM file; content doesn't matter to Dialo
SAID = "Send Dana the ROI model by Friday"


# ---- configuration ---------------------------------------------------------------------------------
@pytest.mark.parametrize("configured, endpoint", [
    ("http://127.0.0.1:8083", "http://127.0.0.1:8083/v1/audio/transcriptions"),
    ("http://127.0.0.1:8083/", "http://127.0.0.1:8083/v1/audio/transcriptions"),
    ("https://api.groq.com/openai/v1/audio/transcriptions", "https://api.groq.com/openai/v1/audio/transcriptions"),
    ("", ""),
])
def test_the_endpoint_accepts_a_base_or_the_full_path(configured, endpoint):
    assert stt_endpoint(configured) == endpoint


def test_settings_come_from_dialo_variables_first(tmp_path):
    token_file = tmp_path / "stt-token"
    token_file.write_text(" secret-token \n", encoding="utf-8")
    config = config_from_env({"DIALO_STT_URL": "http://127.0.0.1:8083", "DIALO_STT_TOKEN_FILE": str(token_file),
                              "DIALO_STT_MODEL": "whisper-large-v3-turbo"})
    assert config == SttConfig("http://127.0.0.1:8083/v1/audio/transcriptions", "secret-token", "whisper-large-v3-turbo")
    assert "secret-token" not in repr(config)


def test_the_engines_own_settings_are_used_when_dialo_has_none(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("# engine\nTRANSCRIPTION_SERVICE_URL=http://host.docker.internal:8083\n"
                        "TRANSCRIPTION_SERVICE_TOKEN='engine-token'\nTRANSCRIPTION_MODEL=\nOTHER=1\n", encoding="utf-8")
    config = config_from_env({"DIALO_ENGINE_ENV_FILE": str(env_file)})
    # the engine's containers reach the host as host.docker.internal; Dialo runs on the host itself
    assert config == SttConfig("http://127.0.0.1:8083/v1/audio/transcriptions", "engine-token", "")


def test_no_settings_means_no_dictation(tmp_path):
    assert config_from_env({}) is None
    assert config_from_env({"DIALO_ENGINE_ENV_FILE": str(tmp_path / "missing.env")}) is None


@pytest.mark.parametrize("header, expected", [("audio/webm;codecs=opus", "audio/webm"), ("AUDIO/OGG", "audio/ogg"),
                                              ("audio/mp4", "audio/mp4"), ("audio/wav", "audio/wav"),
                                              ("video/webm", None), ("text/plain", None), ("", None)])
def test_only_audio_types_are_accepted(header, expected):
    assert media_type(header) == expected


# ---- the service call ------------------------------------------------------------------------------
def client_answering(status=200, payload=None, error=None, seen=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if error:
            raise error
        if seen is not None:
            seen.append(request)
        return httpx.Response(status, json=payload if payload is not None else {"text": f"  {SAID} "})
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_the_audio_goes_to_the_service_with_the_model_and_token():
    seen = []
    config = SttConfig("http://stt.test/v1/audio/transcriptions", "tok", "whisper-large-v3-turbo")
    text = SttClient(config, client_answering(seen=seen)).transcribe(AUDIO, "audio/webm")
    assert text == SAID
    request = seen[0]
    body = request.read()
    assert request.headers["authorization"] == "Bearer tok"
    assert b'name="model"' in body and b"whisper-large-v3-turbo" in body
    assert b'filename="dictation.webm"' in body and AUDIO in body


def test_a_missing_model_falls_back_to_the_openai_default():
    seen = []
    SttClient(SttConfig("http://stt.test/v1/audio/transcriptions", "", ""), client_answering(seen=seen)).transcribe(
        AUDIO, "audio/ogg")
    body = seen[0].read()
    assert b"whisper-1" in body and "authorization" not in seen[0].headers


@pytest.mark.parametrize("status, words", [(401, "refused"), (403, "refused"), (500, "failed"), (413, "too long")])
def test_service_errors_become_plain_messages(status, words):
    client = SttClient(SttConfig("http://stt.test/x", "t", ""), client_answering(status=status, payload={"e": 1}))
    with pytest.raises(DictationError) as caught:
        client.transcribe(AUDIO, "audio/webm")
    assert words in str(caught.value)


def test_an_unreachable_service_is_reported():
    client = SttClient(SttConfig("http://stt.test/x", "t", ""),
                       client_answering(error=httpx.ConnectError("refused")))
    with pytest.raises(DictationError, match="can't be reached"):
        client.transcribe(AUDIO, "audio/webm")


def test_the_limiter_allows_a_burst_then_waits():
    clock = [0.0]
    limiter = DictationLimiter(per_minute=3, per_hour=5, clock=lambda: clock[0])
    assert all(limiter.allow(7) for _ in range(3)) and not limiter.allow(7)
    assert limiter.allow(8)                                   # per person
    clock[0] = 61
    assert limiter.allow(7) and limiter.allow(7) and not limiter.allow(7)   # the hourly cap (5) is reached


# ---- the route -------------------------------------------------------------------------------------
class FakeStt:
    def __init__(self, answer=SAID, error=None):
        self.answer, self.error, self.calls = answer, error, []

    def transcribe(self, audio: bytes, content_type: str) -> str:
        self.calls.append((len(audio), content_type))
        if self.error:
            raise self.error
        return self.answer


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.stt = FakeStt()
    w.use_router(dictate_router(w.service, w.accounts, w.settings, None, None,
                                config=SttConfig("http://stt.test/x", "t", ""), stt=w.stt, max_bytes=2048,
                                limiter=DictationLimiter(per_minute=2, per_hour=10)))
    return w


def post(browser, body=AUDIO, content_type="audio/webm;codecs=opus", headers=ORIGIN):
    return browser.post("/chat/dictate", content=body, headers={**headers, "content-type": content_type},
                        follow_redirects=False)


def test_a_signed_in_person_gets_the_text_back(world, caplog):
    browser = world.client(ADMIN)
    with caplog.at_level(logging.DEBUG):
        answer = post(browser)
    assert answer.status_code == 200 and answer.json() == {"text": SAID}
    assert world.stt.calls == [(len(AUDIO), "audio/webm")]
    assert SAID not in caplog.text                       # what people say is never logged


@pytest.mark.parametrize("body, content_type, status, words", [
    (AUDIO, "text/plain", 415, "recording"),
    (b"x" * 3000, "audio/webm", 413, "too long"),
    (b"x" * 10, "audio/webm", 400, "empty"),
])
def test_bad_recordings_are_refused(world, body, content_type, status, words):
    answer = post(world.client(ADMIN), body=body, content_type=content_type)
    assert answer.status_code == status and words in answer.json()["error"] and world.stt.calls == []


def test_dictating_too_often_is_slowed_down(world):
    browser = world.client(ADMIN)
    assert [post(browser).status_code for _ in range(3)] == [200, 200, 429]


def test_service_problems_reach_the_person_as_a_message(world):
    world.stt.error = DictationError("The transcription service refused Dialo's credentials.", 502)
    answer = post(world.client(ADMIN))
    assert answer.status_code == 502 and "refused" in answer.json()["error"]


def test_without_settings_dictation_says_so(tmp_path):
    w = World(tmp_path)
    w.use_router(dictate_router(w.service, w.accounts, w.settings, None, None, config=None, stt=None))
    answer = post(w.client(ADMIN))
    assert answer.status_code == 503 and "isn't set up" in answer.json()["error"]


def test_other_sites_and_signed_out_browsers_are_refused(world):
    assert post(world.client(ADMIN), headers={"origin": "https://evil.example"}).status_code == 403
    signed_out = post(world.client(), headers=ORIGIN)
    assert signed_out.status_code in (303, 401, 403) and world.stt.calls == []
