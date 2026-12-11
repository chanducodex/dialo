"""Replay the window sequence the engine bot sends and check confirmed prefixes stay stable."""

import pytest
from fastapi.testclient import TestClient

from engine_replay import replay, words_of
from helpers import script_frames, script_wav, settings_for, post_transcription
from stt_adapter.app import create_app

# 14 s of speech with sentence pauses, a 1-frame breath, and a long unpunctuated run that hits the 15 s cap
TALK = "SSSSSS__SSSSS_SSSSSSS___SSSS_SSSSSSSS__SSSSS"
LONG_RUN = "S" * 46 + "__" + "SSS"  # 18.4 s of continuous speech


@pytest.fixture
def client():
    with TestClient(create_app(settings_for("fake"))) as c:
        yield c


def reference_words(client, script: str) -> list[str]:
    """What the adapter says about the whole audio in one request."""
    data = post_transcription(client, script_wav(script), language="en").json()
    return [w for s in data["segments"] for w in words_of(s["text"])]


@pytest.mark.parametrize("script", [TALK, LONG_RUN])
def test_confirmed_words_always_extend_the_reference_transcript(client, script):
    ref = reference_words(client, script)
    result = replay(client, script_frames(script))
    # every confirm step is a prefix of the reference: nothing confirmed is ever retracted or rewritten
    assert result.steps, "nothing was confirmed before the turn closed"
    for step in result.steps:
        assert step == ref[: len(step)]
    # and the whole turn, confirmed plus the final flush, is exactly the reference
    assert result.all_words == ref


def test_confirmation_is_incremental_not_all_at_the_end(client):
    result = replay(client, script_frames(TALK))
    assert len(result.confirmed) >= 4
    assert len(result.confirmed) > len(result.flushed)


def test_confirmed_text_is_not_duplicated(client):
    result = replay(client, script_frames(TALK))
    texts = result.confirmed + result.flushed
    assert len(texts) == len(set(texts))


def test_cost_multiplier_is_bounded(client):
    result = replay(client, script_frames(TALK))
    speech_s = TALK.count("S") * 0.4
    # the engine re-sends the unconfirmed window until two results agree: a few times the speech, never unbounded
    assert result.requests <= result.ticks + 1
    assert result.sent_s / speech_s < 6.0


def test_prompt_is_the_last_confirmed_segment_and_is_accepted(client):
    result = replay(client, script_frames(TALK))
    assert result.prompts[0] == ""
    assert any(p for p in result.prompts), "the prompt never carried continuity text"
    assert set(result.prompts[1:]) <= set([""] + result.confirmed)


def test_long_unpunctuated_speech_is_cut_at_the_cap_and_still_confirms(client):
    result = replay(client, script_frames(LONG_RUN))
    assert len(result.confirmed) >= 2


def test_window_growth_never_recuts_earlier_segments(client):
    """Direct form of the property: segment i of a longer window equals segment i of a shorter one."""
    frames = script_frames(TALK)
    previous = None
    for n in range(5, len(frames) + 1, 5):
        wav = script_wav(TALK[:n])
        segs = post_transcription(client, wav, language="en").json()["segments"]
        if previous is not None:
            closed = previous[:-1]
            # a closed segment may only change by gaining its terminal period on the tail word
            assert [s["words"][0]["word"] for s in closed] == [s["words"][0]["word"] for s in segs[: len(closed)]]
            assert [len(s["words"]) for s in closed] == [len(s["words"]) for s in segs[: len(closed)]]
        previous = segs
