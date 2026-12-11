"""The fake provider, end to end through the real app (no network, no key)."""

import pytest
from fastapi.testclient import TestClient

from helpers import make_wav, post_transcription, script_wav, settings_for, silence_pcm, tone_pcm
from stt_adapter.app import create_app

SCRIPT = "SSSS_SSS__SSSSS"


@pytest.fixture
def client():
    with TestClient(create_app(settings_for("fake"))) as c:
        yield c


def test_fake_returns_the_full_verbose_json_shape(client):
    r = post_transcription(client, script_wav(SCRIPT), language="en")
    assert r.status_code == 200
    data = r.json()
    assert data["language"] == "en"
    assert data["duration"] == pytest.approx(len(SCRIPT) * 0.4)
    assert len(data["segments"]) == 3  # sentences end where the audio goes silent
    first = data["segments"][0]
    assert first["text"].startswith(" ") and first["text"].strip().endswith(".")
    assert data["segments"][1]["text"].strip()[0].isupper()  # capitalised after a pause
    assert [w["start"] for w in first["words"]] == [0.0, 0.4, 0.8, 1.2]
    assert data["text"] == " ".join(s["text"].strip() for s in data["segments"])


def test_fake_is_deterministic(client):
    wav = script_wav(SCRIPT)
    a = post_transcription(client, wav, language="en").json()
    b = post_transcription(client, wav, language="en").json()
    assert a == b


def test_same_audio_content_gives_the_same_words_at_any_window_offset(client):
    full = post_transcription(client, script_wav("SSSSS"), language="en").json()
    tail = post_transcription(client, make_wav(script_wav("SSSSS")[44 + 2 * 6400 * 2 :]), language="en").json()
    full_words = [w["word"] for s in full["segments"] for w in s["words"]]
    tail_words = [w["word"] for s in tail["segments"] for w in s["words"]]
    # the tail is frames 2..4 of the full audio: same frame bytes, same words (casing may differ at the start)
    assert len(tail_words) == 3
    assert [w.lower().strip(".") for w in tail_words] == [w.lower().strip(".") for w in full_words[2:]]


def test_silence_gives_no_words(client):
    data = post_transcription(client, make_wav(silence_pcm(2.0)), language="en").json()
    assert data["text"] == "" and data["segments"] == []


def test_the_probe_tone_gets_a_200(client):
    r = post_transcription(client, make_wav(tone_pcm(1.0)), response_format="json", model="whisper-1")
    assert r.status_code == 200 and r.json()["text"]


def test_no_language_gives_en_for_the_fake(client):
    assert post_transcription(client, script_wav("SS")).json()["language"] == "en"
