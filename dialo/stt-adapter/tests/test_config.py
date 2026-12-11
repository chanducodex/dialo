import pytest

from stt_adapter.config import ConfigError, Settings

TOKEN = "t" * 32


def env(**kw):
    base = {"STT_PROVIDER": "fake", "STT_ADAPTER_TOKEN": TOKEN}
    base.update(kw)
    return base


def test_unset_provider_refuses_to_start():
    with pytest.raises(ConfigError, match="STT_PROVIDER"):
        Settings.from_env({"STT_ADAPTER_TOKEN": TOKEN})


def test_unknown_provider_refuses_to_start():
    with pytest.raises(ConfigError, match="deepgram, elevenlabs, fake"):
        Settings.from_env(env(STT_PROVIDER="whisper"))


@pytest.mark.parametrize(
    "provider,var",
    [("deepgram", "DEEPGRAM_API_KEY"), ("elevenlabs", "ELEVENLABS_API_KEY")],
)
@pytest.mark.parametrize("value", [None, "", "   "])
def test_hosted_provider_without_key_refuses_to_start(provider, var, value):
    e = env(STT_PROVIDER=provider)
    if value is not None:
        e[var] = value
    with pytest.raises(ConfigError, match=var):
        Settings.from_env(e)


def test_only_the_selected_providers_key_is_required():
    s = Settings.from_env(env(STT_PROVIDER="deepgram", DEEPGRAM_API_KEY="dg-key-1234567890"))
    assert s.hosted and s.provider == "deepgram"
    s = Settings.from_env(env(STT_PROVIDER="elevenlabs", ELEVENLABS_API_KEY="el-key-1234567890"))
    assert s.hosted and s.provider == "elevenlabs"


def test_fake_needs_no_key_and_is_not_hosted():
    s = Settings.from_env(env())
    assert not s.hosted


def test_missing_or_short_adapter_token_refuses_to_start():
    with pytest.raises(ConfigError, match="STT_ADAPTER_TOKEN"):
        Settings.from_env({"STT_PROVIDER": "fake"})
    with pytest.raises(ConfigError, match="at least 16"):
        Settings.from_env(env(STT_ADAPTER_TOKEN="short"))


def test_error_messages_never_contain_secret_values():
    secret = "SUPERSECRETVALUE1234567890"
    with pytest.raises(ConfigError) as e:
        Settings.from_env(env(STT_PROVIDER="nope", STT_ADAPTER_TOKEN=secret, DEEPGRAM_API_KEY=secret))
    assert secret not in str(e.value)


def test_repr_hides_keys_and_token():
    s = Settings.from_env(env(STT_PROVIDER="deepgram", DEEPGRAM_API_KEY="dg-key-REPRCHECK1234"))
    assert "REPRCHECK" not in repr(s)
    assert TOKEN not in repr(s)


def test_defaults_are_conservative():
    s = Settings.from_env(env())
    assert s.deepgram_model == "nova-3"
    assert s.elevenlabs_model == "scribe_v2"
    assert s.max_audio_seconds == 35.0
    assert s.max_audio_bytes == 2_000_000
    assert s.max_concurrency >= 1
    assert s.max_retries == 2
    assert s.language_mode == "pinned"
    assert s.text_style == "punctuated"
    assert s.host == "127.0.0.1"
    assert s.total_timeout_seconds < 30  # under the engine's own 30 s per request


def test_overrides_are_parsed():
    s = Settings.from_env(
        env(STT_MAX_CONCURRENCY="3", STT_MAX_AUDIO_SECONDS="20", STT_DEEPGRAM_MODEL="nova-2", STT_LANGUAGE_MODE="detect",
            STT_TEXT_STYLE="plain", STT_PORT="9000", STT_HOST="0.0.0.0")
    )
    assert (s.max_concurrency, s.max_audio_seconds, s.deepgram_model) == (3, 20.0, "nova-2")
    assert (s.language_mode, s.text_style, s.port, s.host) == ("detect", "plain", 9000, "0.0.0.0")


@pytest.mark.parametrize(
    "var,value",
    [("STT_MAX_CONCURRENCY", "0"), ("STT_MAX_CONCURRENCY", "x"), ("STT_MAX_AUDIO_SECONDS", "-1"),
     ("STT_LANGUAGE_MODE", "auto"), ("STT_TEXT_STYLE", "loud"), ("STT_PORT", "70000"), ("STT_MAX_RETRIES", "-1")],
)
def test_bad_numbers_and_choices_are_rejected_naming_the_variable(var, value):
    with pytest.raises(ConfigError, match=var):
        Settings.from_env(env(**{var: value}))


def test_total_timeout_must_cover_one_attempt():
    with pytest.raises(ConfigError, match="STT_TOTAL_TIMEOUT_S"):
        Settings.from_env(env(STT_PROVIDER_TIMEOUT_S="20", STT_TOTAL_TIMEOUT_S="10"))
