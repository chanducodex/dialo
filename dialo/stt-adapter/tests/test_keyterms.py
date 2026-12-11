"""Key terms: product and customer names sent to Deepgram Nova-3 as `keyterm` prompts, from the environment or a
file an admin edits (re-read when it changes). Privacy flags stay on whatever the list holds."""
import os

import httpx
import pytest

from helpers import Script, Sleeper, deepgram_json, json_response, make_wav, settings_for, tone_pcm
from stt_adapter.config import ConfigError, Settings
from stt_adapter.errors import AdapterError
from stt_adapter.keyterms import MAX_TERMS, TOKEN_BUDGET, KeytermSource, clean_terms, estimate_tokens
from stt_adapter.providers.deepgram import DeepgramProvider

WAV = make_wav(tone_pcm(1.0))
WORDS = [("Hello", 0.0, 0.4)]
TOKEN = "t" * 32


def provider(script: Script, **overrides) -> DeepgramProvider:
    client = httpx.AsyncClient(transport=script.transport)
    return DeepgramProvider(client, settings_for("deepgram", **overrides), sleep=Sleeper())


def sent_terms(script: Script) -> list[str]:
    return script.requests[-1].url.params.get_list("keyterm")


# ------------------------------------------------------------------ settings


def test_terms_come_from_the_environment_split_on_commas_and_lines():
    s = Settings.from_env({"STT_PROVIDER": "fake", "STT_ADAPTER_TOKEN": TOKEN,
                           "STT_KEYTERMS": "PRIME, ComplyScore\nAInfinity ,, CAQH"})
    assert s.keyterms == ("PRIME", "ComplyScore", "AInfinity", "CAQH")


def test_no_terms_by_default():
    s = Settings.from_env({"STT_PROVIDER": "fake", "STT_ADAPTER_TOKEN": TOKEN})
    assert s.keyterms == () and s.keyterms_file == ""


def test_a_keyterms_file_that_is_not_absolute_is_refused():
    with pytest.raises(ConfigError, match="STT_KEYTERMS_FILE"):
        Settings.from_env({"STT_PROVIDER": "fake", "STT_ADAPTER_TOKEN": TOKEN, "STT_KEYTERMS_FILE": "terms.txt"})


# ------------------------------------------------------------------ cleaning


def test_terms_are_trimmed_deduplicated_and_kept_in_order():
    assert clean_terms(["  PRIME ", "prime", "Comply   Score", "", "Acme\x00Health", "x" * 101, "CAQH"]) == (
        "PRIME", "Comply Score", "CAQH")


def test_the_list_stays_inside_deepgrams_token_limit():
    many = [f"Northwind Product {n}" for n in range(400)]
    kept = clean_terms(many)
    assert 0 < len(kept) <= MAX_TERMS
    assert sum(estimate_tokens(t) for t in kept) <= TOKEN_BUDGET < 500
    assert kept == tuple(many[: len(kept)])


# ------------------------------------------------------------------ the file


def test_the_file_is_read_with_comments_and_reread_when_it_changes(tmp_path):
    path = tmp_path / "keyterms.txt"
    path.write_text("# products\nPRIME\nComplyScore\n", encoding="utf-8")
    source = KeytermSource(("CAQH",), str(path))
    assert source.terms() == ("CAQH", "PRIME", "ComplyScore")
    path.write_text("Fabrikam Health\n", encoding="utf-8")
    later = path.stat().st_mtime + 5
    os.utime(path, (later, later))
    assert source.terms() == ("CAQH", "Fabrikam Health")


def test_a_missing_file_leaves_the_environment_terms(tmp_path):
    source = KeytermSource(("PRIME",), str(tmp_path / "nowhere.txt"))
    assert source.terms() == ("PRIME",)


# ------------------------------------------------------------------ the request


@pytest.mark.anyio
async def test_each_term_is_its_own_keyterm_parameter_and_privacy_stays_on():
    script = Script(json_response(deepgram_json(WORDS)))
    await provider(script, keyterms=("PRIME", "Comply Score")).transcribe(WAV, language="en", duration_s=1.0)
    assert sent_terms(script) == ["PRIME", "Comply Score"]
    q = dict(script.requests[0].url.params)
    assert q["mip_opt_out"] == "true" and q["model"] == "nova-3"
    assert "Comply+Score" in str(script.requests[0].url) or "Comply%20Score" in str(script.requests[0].url)


@pytest.mark.anyio
async def test_terms_from_the_file_are_sent(tmp_path):
    path = tmp_path / "keyterms.txt"
    path.write_text("Northwind Traders\n", encoding="utf-8")
    script = Script(json_response(deepgram_json(WORDS)))
    await provider(script, keyterms_file=str(path)).transcribe(WAV, language="en", duration_s=1.0)
    assert sent_terms(script) == ["Northwind Traders"]


@pytest.mark.anyio
async def test_no_terms_means_no_keyterm_parameter():
    script = Script(json_response(deepgram_json(WORDS)))
    await provider(script).transcribe(WAV, language="en", duration_s=1.0)
    assert sent_terms(script) == []


@pytest.mark.anyio
async def test_a_refused_term_list_never_stops_transcription():
    refused = json_response({"err_code": "Bad Request", "err_msg": "Keyterm limit exceeded."}, status=400)
    script = Script(refused, json_response(deepgram_json(WORDS)))
    result = await provider(script, keyterms=("PRIME", "CAQH")).transcribe(WAV, language="en", duration_s=1.0)
    assert [w.word for w in result.words] == ["Hello"]
    assert len(script.requests) == 2
    assert script.requests[0].url.params.get_list("keyterm") == ["PRIME", "CAQH"]
    assert script.requests[1].url.params.get_list("keyterm") == []
    assert dict(script.requests[1].url.params)["mip_opt_out"] == "true"


@pytest.mark.anyio
async def test_a_refused_list_is_not_sent_again_until_it_changes(tmp_path):
    path = tmp_path / "keyterms.txt"
    path.write_text("PRIME\nCAQH\n", encoding="utf-8")
    refused = json_response({"err_code": "Bad Request", "err_msg": "Keyterm limit exceeded."}, status=400)
    ok = json_response(deepgram_json(WORDS))
    script = Script(refused, ok, ok, ok)
    dg = provider(script, keyterms_file=str(path))
    await dg.transcribe(WAV, language="en", duration_s=1.0)
    await dg.transcribe(WAV, language="en", duration_s=1.0)              # one request: the refused list stays out
    assert len(script.requests) == 3 and script.requests[2].url.params.get_list("keyterm") == []
    path.write_text("PRIME\n", encoding="utf-8")
    later = path.stat().st_mtime + 5
    os.utime(path, (later, later))
    await dg.transcribe(WAV, language="en", duration_s=1.0)
    assert script.requests[3].url.params.get_list("keyterm") == ["PRIME"]


@pytest.mark.anyio
async def test_a_refusal_that_is_not_about_the_terms_keeps_them(tmp_path):
    bad = json_response({"err_code": "Bad Request", "err_msg": "Corrupt audio."}, status=400)
    script = Script(bad, bad, json_response(deepgram_json(WORDS)))
    dg = provider(script, keyterms=("PRIME",))
    with pytest.raises(AdapterError):
        await dg.transcribe(WAV, language="en", duration_s=1.0)
    await dg.transcribe(WAV, language="en", duration_s=1.0)
    assert script.requests[2].url.params.get_list("keyterm") == ["PRIME"]


@pytest.mark.anyio
async def test_a_refusal_without_terms_is_not_retried():
    script = Script(json_response({"err_code": "Bad Request"}, status=400))
    with pytest.raises(AdapterError) as error:
        await provider(script).transcribe(WAV, language="en", duration_s=1.0)
    assert error.value.code == "provider_rejected_request" and len(script.requests) == 1


@pytest.mark.anyio
async def test_models_without_keyterm_prompting_get_no_terms():
    script = Script(json_response(deepgram_json(WORDS)))
    await provider(script, deepgram_model="nova-2", keyterms=("PRIME",)).transcribe(WAV, language="en", duration_s=1.0)
    assert sent_terms(script) == []
    assert dict(script.requests[0].url.params)["mip_opt_out"] == "true"
