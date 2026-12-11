import math

import httpx
import pytest

from helpers import EL_KEY, Script, Sleeper, elevenlabs_json, json_response, make_wav, settings_for, tone_pcm
from stt_adapter.errors import AdapterError
from stt_adapter.providers.elevenlabs import ElevenLabsProvider

WAV = make_wav(tone_pcm(2.0))
WORDS = [("Hello", 0.0, 0.4), ("team.", 0.5, 0.9), ("How", 1.2, 1.4), ("are", 1.5, 1.6), ("you?", 1.7, 1.9)]


def provider(script: Script, sleeper: Sleeper | None = None, **overrides):
    client = httpx.AsyncClient(transport=script.transport)
    return ElevenLabsProvider(client, settings_for("elevenlabs", **overrides), sleep=sleeper or Sleeper())


def form_fields(req: httpx.Request) -> dict[str, bytes]:
    """Crude multipart reader: {field name: value bytes} for non-file parts."""
    boundary = req.headers["Content-Type"].split("boundary=")[1].encode()
    out = {}
    for part in req.content.split(b"--" + boundary):
        if b'name="' not in part or b"filename=" in part:
            continue
        head, _, value = part.partition(b"\r\n\r\n")
        name = head.split(b'name="')[1].split(b'"')[0].decode()
        out[name] = value.rstrip(b"\r\n")
    return out


@pytest.mark.anyio
async def test_request_shape_and_privacy_flag():
    script = Script(json_response(elevenlabs_json(WORDS)))
    await provider(script).transcribe(WAV, language="en", duration_s=2.0)
    (req,) = script.requests
    assert req.method == "POST"
    assert (req.url.host, req.url.path) == ("api.elevenlabs.io", "/v1/speech-to-text")
    assert dict(req.url.params) == {"enable_logging": "false"}
    assert req.headers["xi-api-key"] == EL_KEY
    assert req.headers["Content-Type"].startswith("multipart/form-data")
    fields = form_fields(req)
    assert fields["model_id"] == b"scribe_v2"
    assert fields["timestamps_granularity"] == b"word"
    assert fields["diarize"] == b"false"
    assert fields["tag_audio_events"] == b"false"
    assert fields["language_code"] == b"en"
    assert WAV in req.content
    assert EL_KEY.encode() not in req.content and EL_KEY not in str(req.url)


@pytest.mark.anyio
async def test_no_language_code_when_detecting():
    script = Script(json_response(elevenlabs_json(WORDS)))
    await provider(script).transcribe(WAV, language=None, duration_s=2.0)
    assert "language_code" not in form_fields(script.requests[0])


@pytest.mark.anyio
async def test_detect_mode_ignores_request_language():
    script = Script(json_response(elevenlabs_json(WORDS)))
    await provider(script, language_mode="detect").transcribe(WAV, language="en", duration_s=2.0)
    assert "language_code" not in form_fields(script.requests[0])


@pytest.mark.anyio
async def test_logging_is_never_enabled_even_after_a_rejection():
    script = Script(json_response({"detail": {"status": "forbidden"}}, 403))
    with pytest.raises(AdapterError):
        await provider(script).transcribe(WAV, language="en", duration_s=2.0)
    assert len(script.requests) == 1
    assert all(dict(r.url.params) == {"enable_logging": "false"} for r in script.requests)


@pytest.mark.anyio
async def test_maps_words_dropping_spacing_and_audio_events():
    t = await provider(Script(json_response(elevenlabs_json(WORDS)))).transcribe(WAV, language=None, duration_s=2.0)
    assert [w.word for w in t.words] == ["Hello", "team.", "How", "are", "you?"]
    assert t.words[0].probability == pytest.approx(math.exp(-0.02))
    assert t.language == "en"  # ISO 639-3 "eng" from the provider is normalised
    assert t.language_probability == pytest.approx(0.99)
    assert t.duration == pytest.approx(2.0)  # the API returns none: the WAV's own length is used


@pytest.mark.anyio
async def test_unknown_three_letter_code_is_kept_as_is():
    t = await provider(Script(json_response(elevenlabs_json(WORDS, language_code="xyz")))).transcribe(
        WAV, language=None, duration_s=2.0)
    assert t.language == "xyz"


@pytest.mark.anyio
async def test_word_without_logprob_has_no_probability():
    payload = elevenlabs_json(WORDS)
    for item in payload["words"]:
        item.pop("logprob", None)
    t = await provider(Script(json_response(payload))).transcribe(WAV, language="en", duration_s=2.0)
    assert all(w.probability is None for w in t.words)


@pytest.mark.anyio
async def test_silence_gives_an_empty_transcript():
    t = await provider(Script(json_response({"language_code": "eng", "text": "", "words": []}))).transcribe(
        WAV, language="en", duration_s=2.0)
    assert t.words == ()


@pytest.mark.anyio
@pytest.mark.parametrize("body", [b"nope", b"[]", b'{"text": 3}', b'{"words": "x"}'])
async def test_unparseable_response_is_a_502(body):
    with pytest.raises(AdapterError) as e:
        await provider(Script(httpx.Response(200, content=body))).transcribe(WAV, language="en", duration_s=2.0)
    assert (e.value.status, e.value.code) == (502, "provider_bad_response")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "status,expected_status,code",
    [(401, 502, "provider_auth_failed"), (402, 402, "provider_payment_required"), (422, 400, "provider_rejected_request")],
)
async def test_non_retryable_statuses(status, expected_status, code):
    script = Script(json_response({"detail": {"status": "invalid_api_key", "message": "ZEBRA"}}, status))
    with pytest.raises(AdapterError) as e:
        await provider(script).transcribe(WAV, language="en", duration_s=2.0)
    assert (e.value.status, e.value.code) == (expected_status, code)
    assert e.value.extra["provider"] == "elevenlabs"
    assert e.value.extra["provider_code"] == "invalid_api_key"
    assert "ZEBRA" not in str(e.value.body())
    assert len(script.requests) == 1


@pytest.mark.anyio
async def test_retry_on_429_then_success_resends_the_same_body_and_flag():
    sleeper = Sleeper()
    script = Script(json_response({}, 429), json_response(elevenlabs_json(WORDS)))
    await provider(script, sleeper).transcribe(WAV, language="en", duration_s=2.0)
    assert len(script.requests) == 2 and len(sleeper.delays) == 1
    assert all(dict(r.url.params) == {"enable_logging": "false"} for r in script.requests)
    assert all(WAV in r.content for r in script.requests)


@pytest.mark.anyio
async def test_5xx_exhausts_to_502_and_timeout_to_504():
    script = Script(json_response({}, 500))
    with pytest.raises(AdapterError) as e:
        await provider(script).transcribe(WAV, language="en", duration_s=2.0)
    assert (e.value.status, len(script.requests)) == (502, 3)
    with pytest.raises(AdapterError) as e:
        await provider(Script(httpx.ConnectTimeout("t"))).transcribe(WAV, language="en", duration_s=2.0)
    assert e.value.status == 504
