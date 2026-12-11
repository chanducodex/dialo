import httpx
import pytest

from helpers import DG_KEY, Script, Sleeper, deepgram_json, json_response, make_wav, settings_for, tone_pcm
from stt_adapter.errors import AdapterError
from stt_adapter.providers.deepgram import DeepgramProvider

WAV = make_wav(tone_pcm(2.0))
WORDS = [("Hello", 0.0, 0.4), ("team.", 0.5, 0.9), ("How", 1.2, 1.4), ("are", 1.5, 1.6), ("you?", 1.7, 1.9)]


def provider(script: Script, sleeper: Sleeper | None = None, **overrides):
    client = httpx.AsyncClient(transport=script.transport)
    return DeepgramProvider(client, settings_for("deepgram", **overrides), sleep=sleeper or Sleeper())


# ------------------------------------------------------------------ request shape


@pytest.mark.anyio
async def test_request_is_a_raw_wav_post_with_privacy_flags_always_on():
    script = Script(json_response(deepgram_json(WORDS)))
    await provider(script).transcribe(WAV, language="en", duration_s=2.0)
    (req,) = script.requests
    assert req.method == "POST"
    assert (req.url.scheme, req.url.host, req.url.path) == ("https", "api.deepgram.com", "/v1/listen")
    q = dict(req.url.params)
    assert q["model"] == "nova-3"
    assert q["utterances"] == "true"
    assert q["smart_format"] == "true"
    assert q["mip_opt_out"] == "true"
    assert q["language"] == "en"
    assert "detect_language" not in q
    assert req.headers["Authorization"] == f"Token {DG_KEY}"
    assert req.headers["Content-Type"] == "audio/wav"
    assert req.content == WAV


@pytest.mark.anyio
async def test_no_language_means_detect():
    script = Script(json_response(deepgram_json(WORDS, detected_language="de")))
    t = await provider(script).transcribe(WAV, language=None, duration_s=2.0)
    q = dict(script.requests[0].url.params)
    assert q["detect_language"] == "true" and "language" not in q
    assert t.language == "de"


@pytest.mark.anyio
async def test_detect_mode_ignores_the_request_language():
    script = Script(json_response(deepgram_json(WORDS)))
    await provider(script, language_mode="detect").transcribe(WAV, language="en", duration_s=2.0)
    q = dict(script.requests[0].url.params)
    assert q["detect_language"] == "true" and "language" not in q


@pytest.mark.anyio
async def test_model_comes_from_settings():
    script = Script(json_response(deepgram_json(WORDS)))
    await provider(script, deepgram_model="nova-2").transcribe(WAV, language="en", duration_s=2.0)
    assert dict(script.requests[0].url.params)["model"] == "nova-2"


@pytest.mark.anyio
async def test_key_is_only_in_the_authorization_header():
    script = Script(json_response(deepgram_json(WORDS)))
    await provider(script).transcribe(WAV, language="en", duration_s=2.0)
    (req,) = script.requests
    assert DG_KEY not in str(req.url)
    assert DG_KEY.encode() not in req.content


# ------------------------------------------------------------------ response mapping


@pytest.mark.anyio
async def test_maps_words_language_duration_and_confidence():
    payload = deepgram_json(WORDS, duration=1.95, detected_language="en", language_confidence=0.91)
    t = await provider(Script(json_response(payload))).transcribe(WAV, language=None, duration_s=2.0)
    assert [x.word for x in t.words] == ["Hello", "team.", "How", "are", "you?"]
    assert t.words[0].start == 0.0 and t.words[1].end == 0.9
    assert t.words[0].probability == pytest.approx(0.97)
    assert t.duration == pytest.approx(1.95)
    assert t.language == "en"
    assert t.language_probability == pytest.approx(0.91)


@pytest.mark.anyio
async def test_falls_back_to_unpunctuated_word_when_no_punctuated_word():
    payload = deepgram_json(WORDS)
    for item in payload["results"]["channels"][0]["alternatives"][0]["words"]:
        del item["punctuated_word"]
    t = await provider(Script(json_response(payload))).transcribe(WAV, language="en", duration_s=2.0)
    assert [x.word for x in t.words] == ["hello", "team", "how", "are", "you"]


@pytest.mark.anyio
async def test_falls_back_to_utterance_words_when_channel_words_are_missing():
    payload = deepgram_json(WORDS)
    payload["results"]["channels"][0]["alternatives"][0]["words"] = []
    t = await provider(Script(json_response(payload))).transcribe(WAV, language="en", duration_s=2.0)
    assert len(t.words) == 5


@pytest.mark.anyio
async def test_silence_gives_an_empty_transcript():
    payload = deepgram_json([], duration=2.0)
    t = await provider(Script(json_response(payload))).transcribe(WAV, language="en", duration_s=2.0)
    assert t.words == () and t.text == ""


@pytest.mark.anyio
async def test_transcript_without_words_is_kept_as_text():
    payload = deepgram_json([], duration=2.0)
    payload["results"]["channels"][0]["alternatives"][0]["transcript"] = "just text"
    t = await provider(Script(json_response(payload))).transcribe(WAV, language="en", duration_s=2.0)
    assert t.words == () and t.text == "just text"


@pytest.mark.anyio
async def test_malformed_word_entries_are_skipped():
    payload = deepgram_json(WORDS)
    payload["results"]["channels"][0]["alternatives"][0]["words"].insert(1, {"punctuated_word": "bad"})
    t = await provider(Script(json_response(payload))).transcribe(WAV, language="en", duration_s=2.0)
    assert len(t.words) == 5


@pytest.mark.anyio
@pytest.mark.parametrize("body", [b"not json", b"[]", b'{"results": {}}', b'{"results": {"channels": []}}'])
async def test_unparseable_response_is_a_502(body):
    script = Script(httpx.Response(200, content=body))
    with pytest.raises(AdapterError) as e:
        await provider(script).transcribe(WAV, language="en", duration_s=2.0)
    assert (e.value.status, e.value.code) == (502, "provider_bad_response")


# ------------------------------------------------------------------ error mapping


async def failing(status, headers=None, body=None, **kw):
    script = Script(json_response(body or {"err_code": "SOME_CODE", "err_msg": "ZEBRA text"}, status, headers))
    with pytest.raises(AdapterError) as e:
        await provider(script, **kw).transcribe(WAV, language="en", duration_s=2.0)
    return e.value, script


@pytest.mark.anyio
@pytest.mark.parametrize(
    "status,expected_status,code",
    [
        (401, 502, "provider_auth_failed"),
        (403, 502, "provider_auth_failed"),
        (402, 402, "provider_payment_required"),
        (400, 400, "provider_rejected_request"),
        (413, 400, "provider_rejected_request"),
        (422, 400, "provider_rejected_request"),
    ],
)
async def test_non_retryable_provider_statuses(status, expected_status, code):
    err, script = await failing(status)
    assert (err.status, err.code) == (expected_status, code)
    assert len(script.requests) == 1  # never retried
    assert err.extra["provider_status"] == status
    assert err.extra["provider"] == "deepgram"
    assert err.extra["provider_code"] == "SOME_CODE"


@pytest.mark.anyio
async def test_provider_error_text_is_never_passed_on():
    err, _ = await failing(400)
    assert "ZEBRA" not in str(err.body()) and "ZEBRA" not in err.message


@pytest.mark.anyio
async def test_unsafe_provider_error_codes_are_dropped():
    err, _ = await failing(400, body={"err_code": "has spaces and\nnewline"})
    assert "provider_code" not in err.extra


@pytest.mark.anyio
async def test_429_after_retries_is_429_with_retry_after():
    err, script = await failing(429, headers={"Retry-After": "3"})
    assert (err.status, err.code) == (429, "provider_rate_limited")
    assert err.retry_after == 3
    assert len(script.requests) == 3  # 1 try + max_retries=2


@pytest.mark.anyio
async def test_5xx_after_retries_is_502():
    err, script = await failing(503)
    assert (err.status, err.code) == (502, "provider_unavailable")
    assert err.extra["provider_status"] == 503
    assert len(script.requests) == 3


@pytest.mark.anyio
async def test_timeout_is_504_and_not_retried():
    script = Script(httpx.ReadTimeout("slow"))
    with pytest.raises(AdapterError) as e:
        await provider(script).transcribe(WAV, language="en", duration_s=2.0)
    assert (e.value.status, e.value.code) == (504, "provider_timeout")
    assert len(script.requests) == 1


@pytest.mark.anyio
async def test_connection_error_is_502_and_not_retried():
    script = Script(httpx.ConnectError("refused"))
    with pytest.raises(AdapterError) as e:
        await provider(script).transcribe(WAV, language="en", duration_s=2.0)
    assert (e.value.status, e.value.code) == (502, "provider_unreachable")
    assert len(script.requests) == 1


# ------------------------------------------------------------------ retries


@pytest.mark.anyio
@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
async def test_retries_on_429_and_5xx_then_succeeds(status):
    sleeper = Sleeper()
    script = Script(json_response({}, status), json_response(deepgram_json(WORDS)))
    t = await provider(script, sleeper).transcribe(WAV, language="en", duration_s=2.0)
    assert len(t.words) == 5
    assert len(script.requests) == 2
    assert len(sleeper.delays) == 1


@pytest.mark.anyio
async def test_backoff_grows_and_privacy_flags_stay_on_every_attempt():
    sleeper = Sleeper()
    script = Script(json_response({}, 503), json_response({}, 503), json_response(deepgram_json(WORDS)))
    await provider(script, sleeper, retry_backoff_seconds=0.3).transcribe(WAV, language="en", duration_s=2.0)
    assert len(script.requests) == 3
    assert 0.3 <= sleeper.delays[0] <= 0.3 * 1.25 + 1e-9
    assert 0.6 <= sleeper.delays[1] <= 0.6 * 1.25 + 1e-9
    for req in script.requests:
        assert dict(req.url.params)["mip_opt_out"] == "true"
        assert req.headers["Authorization"] == f"Token {DG_KEY}"
        assert req.content == WAV


@pytest.mark.anyio
async def test_retry_after_is_honoured_but_bounded():
    sleeper = Sleeper()
    script = Script(json_response({}, 429, {"Retry-After": "1"}), json_response({}, 429, {"Retry-After": "600"}),
                    json_response(deepgram_json(WORDS)))
    await provider(script, sleeper).transcribe(WAV, language="en", duration_s=2.0)
    assert sleeper.delays[0] >= 1.0
    assert sleeper.delays[1] <= 2.0 + 1e-9


@pytest.mark.anyio
async def test_no_retry_when_the_total_budget_is_spent():
    sleeper = Sleeper()
    script = Script(json_response({}, 503))
    with pytest.raises(AdapterError):
        await provider(script, sleeper, total_timeout_seconds=0.05, provider_timeout_seconds=0.05,
                       retry_backoff_seconds=1.0).transcribe(WAV, language="en", duration_s=2.0)
    assert len(script.requests) == 1
    assert sleeper.delays == []


@pytest.mark.anyio
async def test_zero_retries_setting():
    script = Script(json_response({}, 503))
    with pytest.raises(AdapterError):
        await provider(script, max_retries=0).transcribe(WAV, language="en", duration_s=2.0)
    assert len(script.requests) == 1
