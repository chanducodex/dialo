"""The engine-facing contract: what the bot's TranscriptionClient sends and reads."""

import httpx
import pytest
from fastapi.testclient import TestClient

from helpers import (
    PATH, TOKEN, Script, deepgram_json, json_response, make_wav, post_transcription, settings_for, tone_pcm,
)
from stt_adapter.app import create_app
from stt_adapter.errors import AdapterError
from stt_adapter.models import Transcript, Word

WAV = make_wav(tone_pcm(2.0))


class StubProvider:
    name = "stub"
    hosted = False
    model = "stub-1"

    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.calls = []

    async def transcribe(self, wav, *, language, duration_s):
        self.calls.append({"wav": wav, "language": language, "duration_s": duration_s})
        if self.error:
            raise self.error
        return self.result


def words(*items):
    return tuple(Word(t, s, e, 0.9) for t, s, e in items)


TRANSCRIPT = Transcript(
    words=words(("Hello", 0.0, 0.4), ("team.", 0.5, 0.9), ("How", 1.2, 1.4), ("are", 1.5, 1.6), ("you?", 1.7, 1.9)),
    language="en",
    duration=1.95,
)


def client_for(provider, **overrides):
    app = create_app(settings_for("fake", **overrides), provider=provider)
    return TestClient(app, raise_server_exceptions=False)


# ------------------------------------------------------------------ golden request -> response shape


def test_golden_engine_request_gives_the_verbose_json_the_client_reads():
    stub = StubProvider(TRANSCRIPT)
    r = post_transcription(
        client_for(stub), WAV, model="", language="en", prompt="previous confirmed text", max_speech=5.0, min_silence=100
    )
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/json")
    data = r.json()
    assert set(data) >= {"text", "language", "duration", "segments"}
    assert data["language"] == "en"
    assert data["duration"] == pytest.approx(1.95)
    assert data["text"] == "Hello team. How are you?"
    assert [s["text"] for s in data["segments"]] == [" Hello team.", " How are you?"]
    for seg in data["segments"]:
        assert isinstance(seg["start"], float) and isinstance(seg["end"], float)
        assert seg["end"] >= seg["start"]
        for word in seg["words"]:
            assert set(word) >= {"word", "start", "end", "probability"}
    assert data["segments"][0]["words"][0] == {"word": "Hello", "start": 0.0, "end": 0.4, "probability": 0.9}
    assert data["segments"][1]["start"] == 1.2
    # no confidence fields: the engine's own filter must not drop anything
    assert "avg_logprob" not in data["segments"][0]
    assert stub.calls[0]["language"] == "en"
    assert stub.calls[0]["wav"] == WAV


def test_prompt_is_not_given_to_the_provider():
    stub = StubProvider(TRANSCRIPT)
    post_transcription(client_for(stub), WAV, prompt="SECRETPROMPT")
    assert "prompt" not in stub.calls[0]


def test_language_falls_back_to_provider_detection_then_unknown():
    stub = StubProvider(TRANSCRIPT)
    assert post_transcription(client_for(stub), WAV).json()["language"] == "en"
    assert stub.calls[0]["language"] is None
    stub = StubProvider(Transcript(words=TRANSCRIPT.words, language=None))
    assert post_transcription(client_for(stub), WAV).json()["language"] == "unknown"


def test_pinned_language_is_echoed_even_if_provider_detects_another():
    stub = StubProvider(Transcript(words=TRANSCRIPT.words, language="de"))
    assert post_transcription(client_for(stub), WAV, language="EN").json()["language"] == "en"


def test_duration_falls_back_to_the_wav_length():
    stub = StubProvider(Transcript(words=TRANSCRIPT.words, language="en", duration=None))
    assert post_transcription(client_for(stub), WAV).json()["duration"] == pytest.approx(2.0)


def test_empty_transcript_is_a_valid_empty_result():
    stub = StubProvider(Transcript(words=(), language="en"))
    data = post_transcription(client_for(stub), WAV).json()
    assert data["text"] == "" and data["segments"] == []


def test_text_only_provider_result_becomes_one_segment_spanning_the_window():
    stub = StubProvider(Transcript(words=(), language="en", text="only text here", duration=2.0))
    data = post_transcription(client_for(stub), WAV).json()
    assert data["text"] == "only text here"
    assert data["segments"] == [{"id": 0, "start": 0.0, "end": 2.0, "text": " only text here", "words": []}]


def test_probability_is_omitted_when_unknown():
    stub = StubProvider(Transcript(words=(Word("Hi.", 0.0, 0.3, None),), language="en"))
    word = post_transcription(client_for(stub), WAV).json()["segments"][0]["words"][0]
    assert "probability" not in word


# ------------------------------------------------------------------ response formats


def test_default_and_json_format_return_only_text():
    stub = StubProvider(TRANSCRIPT)
    c = client_for(stub)
    for fmt in (None, "json"):
        r = post_transcription(c, WAV, response_format=fmt)
        assert r.status_code == 200
        assert r.json() == {"text": "Hello team. How are you?"}


def test_text_format_is_plain_text():
    r = post_transcription(client_for(StubProvider(TRANSCRIPT)), WAV, response_format="text")
    assert r.headers["content-type"].startswith("text/plain")
    assert r.text == "Hello team. How are you?"


def test_unsupported_format_is_a_400_that_names_the_choices():
    r = post_transcription(client_for(StubProvider(TRANSCRIPT)), WAV, response_format="srt")
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "unsupported_response_format"


def test_the_engine_preflight_probe_is_accepted():
    """meeting-api posts a 1 s tone with model=whisper-1&response_format=json and a Bearer token."""
    c = TestClient(create_app(settings_for("fake")))
    with c:
        r = post_transcription(c, make_wav(tone_pcm(1.0)), response_format="json")
    assert r.status_code == 200
    assert isinstance(r.json()["text"], str)


# ------------------------------------------------------------------ health and routing


def test_health_is_open_and_labels_the_mode_without_secrets():
    c = TestClient(create_app(settings_for("deepgram"), transport=Script().transport))
    with c:
        r = c.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["provider"] == "deepgram"
    assert body["mode"] == "hosted-demo"
    assert "audio leaves this machine" in body["notice"]
    assert TOKEN not in r.text and "dg_test" not in r.text


def test_health_for_the_fake_provider_says_no_audio_leaves():
    with TestClient(create_app(settings_for("fake"))) as c:
        body = c.get("/health").json()
    assert body["mode"] == "local-fake"


def test_unknown_path_and_wrong_method_are_json_errors():
    c = client_for(StubProvider(TRANSCRIPT))
    r = c.get("/nope")
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"
    r = c.get(PATH)
    assert r.status_code == 405 and r.json()["error"]["code"] == "method_not_allowed"


def test_docs_and_openapi_are_not_served():
    c = client_for(StubProvider(TRANSCRIPT))
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert c.get(path).status_code == 404


# ------------------------------------------------------------------ bad requests


def test_missing_file_is_400():
    body = (b'--B\r\nContent-Disposition: form-data; name="model"\r\n\r\nwhisper-1\r\n--B--\r\n')
    r = client_for(StubProvider(TRANSCRIPT)).post(
        PATH, content=body, headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "multipart/form-data; boundary=B"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "missing_file"


def test_non_multipart_is_415():
    r = client_for(StubProvider(TRANSCRIPT)).post(PATH, json={"a": 1}, headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 415 and r.json()["error"]["code"] == "unsupported_media_type"


def test_broken_multipart_is_400():
    r = client_for(StubProvider(TRANSCRIPT)).post(
        PATH, content=b"garbage", headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "multipart/form-data"})
    assert r.status_code == 400


@pytest.mark.parametrize("bad", ["en; drop", "e", "x" * 30, "en&detect_language=true", "../x"])
def test_invalid_language_is_400(bad):
    stub = StubProvider(TRANSCRIPT)
    r = post_transcription(client_for(stub), WAV, language=bad)
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_language"
    assert stub.calls == []


@pytest.mark.parametrize("good", ["en", "zh-CN", "pt-BR", "yue"])
def test_valid_language_codes_pass(good):
    stub = StubProvider(TRANSCRIPT)
    assert post_transcription(client_for(stub), WAV, language=good).status_code == 200
    assert stub.calls[0]["language"] == good


def test_wrong_audio_format_is_415_and_never_reaches_the_provider():
    stub = StubProvider(TRANSCRIPT)
    r = post_transcription(client_for(stub), b"ID3 not a wav " * 20)
    assert r.status_code == 415 and r.json()["error"]["code"] == "unsupported_audio"
    assert stub.calls == []


# ------------------------------------------------------------------ provider errors reach the client intact


@pytest.mark.parametrize(
    "error,status,code",
    [
        (AdapterError(402, "provider_payment_required", "out of credit", error_type="provider_error"), 402, "provider_payment_required"),
        (AdapterError(502, "provider_unavailable", "down", error_type="provider_error"), 502, "provider_unavailable"),
        (AdapterError(504, "provider_timeout", "slow", error_type="provider_error"), 504, "provider_timeout"),
    ],
)
def test_adapter_errors_become_json_with_the_same_status(error, status, code):
    r = post_transcription(client_for(StubProvider(error=error)), WAV)
    assert r.status_code == status
    body = r.json()["error"]
    assert body["code"] == code and body["message"] and body["type"]


def test_429_carries_retry_after():
    err = AdapterError(429, "provider_rate_limited", "slow down", error_type="provider_error", retry_after=3)
    r = post_transcription(client_for(StubProvider(error=err)), WAV)
    assert r.status_code == 429 and r.headers["retry-after"] == "3"


def test_unexpected_exception_is_a_generic_500():
    r = post_transcription(client_for(StubProvider(error=RuntimeError("boom ZEBRA"))), WAV)
    assert r.status_code == 500
    assert r.json()["error"]["code"] == "internal_error"
    assert "ZEBRA" not in r.text


# ------------------------------------------------------------------ with a real provider adapter behind the app


def test_deepgram_end_to_end_with_a_mock_transport():
    script = Script(json_response(deepgram_json([("Hello", 0.0, 0.4), ("team.", 0.5, 0.9)], duration=2.0)))
    app = create_app(settings_for("deepgram"), transport=script.transport)
    with TestClient(app) as c:
        r = post_transcription(c, WAV, language="en", prompt="PROMPTMARK", model="whisper-1")
    assert r.status_code == 200
    assert r.json()["segments"][0]["text"] == " Hello team."
    (req,) = script.requests
    assert dict(req.url.params)["mip_opt_out"] == "true"
    assert b"PROMPTMARK" not in req.content and "PROMPTMARK" not in str(req.url)
    assert "whisper-1" not in str(req.url)


def test_provider_status_mapping_through_the_app():
    script = Script(json_response({"err_code": "INSUFFICIENT_CREDITS"}, 402))
    app = create_app(settings_for("deepgram"), transport=script.transport)
    with TestClient(app) as c:
        r = post_transcription(c, WAV, language="en")
    assert r.status_code == 402
    err = r.json()["error"]
    assert err["code"] == "provider_payment_required"
    assert err["provider"] == "deepgram" and err["provider_status"] == 402


def test_counters_track_requests_and_audio_seconds():
    stub = StubProvider(TRANSCRIPT)
    c = client_for(stub)
    post_transcription(c, WAV)
    post_transcription(c, WAV)
    counters = c.get("/health").json()["counters"]
    assert counters["requests"] == 2
    assert counters["audio_seconds"] == pytest.approx(4.0)
    assert counters["errors"] == 0
