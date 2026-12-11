"""Transcript times are seconds from the meeting's start, whether the engine sent an offset or clock time."""
import json

import httpx

from dialo_intel.engine_client import EngineClient
from dialo_intel.live_feed import events, segment
from dialo_intel.meeting_search import group_hits
from dialo_intel.segment_time import EPOCH_THRESHOLD_S, in_meeting_time, is_clock_time, offset_seconds
from dialo_intel.transcript import lines_from_engine_segments

START = 1_796_733_940.663          # 2026-12-08 12:45:40.663 UTC, the meeting's start
CLOCK = START + 22.045             # a live line 22 s in


def _engine(segments, meeting=None, meeting_status=200):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/transcripts/by-id/"):
            return httpx.Response(200, json={"segments": segments})
        if request.url.path.startswith("/meetings/"):
            return httpx.Response(meeting_status, json=meeting or {})
        return httpx.Response(404)
    client = httpx.Client(base_url="http://engine", transport=httpx.MockTransport(handler))
    return EngineClient("http://engine", "key", client=client)


def test_offsets_stay_and_clock_time_becomes_time_into_the_meeting():
    assert offset_seconds(12.5, START) == 12.5
    assert offset_seconds(12.5, None) == 12.5
    assert round(offset_seconds(CLOCK, START), 3) == 22.045
    assert offset_seconds(START - 5, START) == 0.0                  # never before the start
    assert offset_seconds(CLOCK, None) == 0.0
    for bad in (None, "", "x", float("nan"), float("inf"), [1]):
        assert offset_seconds(bad, START) == 0.0
    assert is_clock_time(EPOCH_THRESHOLD_S) and not is_clock_time(EPOCH_THRESHOLD_S - 1)


def test_in_meeting_time_returns_new_segments_and_falls_back_to_the_first_line():
    raw = [{"start": CLOCK, "end": CLOCK + 3, "text": "a"}, {"start": CLOCK + 10, "text": "b"}]
    shifted = in_meeting_time(raw, None)
    assert [s["start"] for s in shifted] == [0.0, 10.0]
    assert shifted[1]["end"] == 10.0                               # no end: the start
    assert raw[0]["start"] == CLOCK                                # the input is untouched


def test_engine_segments_with_clock_time_are_timed_from_the_meeting_start():
    engine = _engine([{"start": CLOCK, "end": CLOCK + 3.3, "text": "Shall we start with pricing?", "speaker": "Sam"}],
                     meeting={"start_time": "2026-12-08T12:45:40.663"})
    lines = lines_from_engine_segments(engine.segments(3))
    assert lines[0].start_ms == 22_045


def test_engine_segments_already_in_offsets_skip_the_meeting_lookup():
    engine = _engine([{"start": 4.0, "end": 6.0, "text": "hi"}], meeting_status=500)
    assert engine.segments(1) == [{"start": 4.0, "end": 6.0, "text": "hi"}]


def test_engine_segments_survive_a_missing_meeting_start():
    engine = _engine([{"start": CLOCK, "text": "a"}, {"start": CLOCK + 7, "text": "b"}], meeting_status=503)
    assert [s["start"] for s in engine.segments(3)] == [0.0, 7.0]


def test_live_frames_with_clock_time_use_the_meeting_start():
    frame = json.dumps({"type": "transcript", "meeting_id": 3,
                        "confirmed": [{"start": CLOCK, "text": "hello", "speaker": "A", "segment_id": "s1"}]})
    [(name, data)] = events(frame, 3, START)
    assert name == "segments" and data["segments"][0]["start_ms"] == 22_045
    assert segment({"start": 3.5, "text": "x"})["start_ms"] == 3_500


def test_search_hits_show_time_into_the_meeting():
    rows = {3: {"id": 3, "platform": "teams", "native_meeting_id": "1", "start_time": "2026-12-08T12:45:40.663"}}
    [result] = group_hits([{"meeting_db_id": 3, "start": CLOCK, "text": "pricing", "speaker": "A"}], rows,
                          ("pricing",), recorded_by=lambda row: "")
    assert result.hits[0].seconds == 22 and result.hits[0].clock == "0:22"
