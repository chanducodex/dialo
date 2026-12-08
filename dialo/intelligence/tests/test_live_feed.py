"""Real-time transcript: Dialo relays the engine's live feed for one meeting to the browser as server-sent events."""
import json
from contextlib import asynccontextmanager

import pytest
from websockets.exceptions import ConnectionClosedOK

from dialo_intel.live_feed import StreamSlots, events, segment, sse
from dialo_intel.web_live_feed import live_feed_router
from dialo_intel.web_meetings import MeetingAccess
from tests.fakes import ROW, World

ADMIN, SAM = "admin@example.test", "sam@example.test"
LIVE = dict(ROW, status="active", end_time=None)


def frame(**kw) -> str:
    return json.dumps(kw)


# ---- reading the engine's frames ------------------------------------------------------------------------------------
def test_confirmed_and_draft_segments_are_read_from_every_frame_shape():
    bot = frame(type="transcript", meeting={"id": 6}, speaker="Ana",
                confirmed=[{"segment_id": "s1", "speaker": "Ana", "text": " Budget is fine. ", "start": 12.3456,
                            "completed": True}],
                pending=[{"segment_id": "s2", "speaker": "Ana", "text": "And the", "start": 15.0, "completed": False}])
    [(name, data)] = events(bot, 6)
    assert name == "segments"
    assert data["segments"] == [
        {"id": "s1", "speaker": "Ana", "text": "Budget is fine.", "start_ms": 12345, "completed": True},
        {"id": "s2", "speaker": "Ana", "text": "And the", "start_ms": 15000, "completed": False}]
    collector = frame(type="transcript", meeting={"id": 6}, segments=[{"text": "Hi", "start": 1}])
    [(_, data)] = events(collector, 6)
    assert data["segments"][0]["speaker"] == "Unknown speaker" and data["segments"][0]["completed"] is True
    single = frame(type="transcript", meeting={"id": 6}, segment={"segment_id": "s3", "text": "Ok", "start": 2})
    assert events(single, 6)[0][1]["segments"][0]["id"] == "s3"


def test_frames_for_other_meetings_and_noise_are_dropped():
    # the engine socket also carries the account's other meetings' status: never relay those
    assert events(frame(type="transcript", meeting={"id": 7}, segments=[{"text": "secret", "start": 1}]), 6) == []
    assert events(frame(type="meeting.status", meeting_id=7, payload={"status": "completed"}), 6) == []
    for noise in ("not json", "[1,2]", frame(type="subscribed", meetings=[]), frame(type="pong"),
                  frame(type="transcript", meeting={"id": 6}, segments=[{"text": "   "}]),
                  frame(type="transcript", segments=[{"text": "no meeting id"}])):
        assert events(noise, 6) == [], noise


def test_status_retractions_and_engine_errors():
    assert events(frame(type="meeting.status", meeting={"id": 6}, payload={"status": "completed"}), 6) == [
        ("status", {"status": "completed", "ended": True})]
    assert events(frame(type="meeting.status", meeting_id=6, payload={"status": "active"}), 6) == [
        ("status", {"status": "active", "ended": False})]
    assert events(frame(type="transcript_retract", meeting={"id": 6}, segment_ids=["s2", "", None]), 6) == [
        ("retract", {"ids": ["s2"]})]
    assert events(frame(type="error", error="authorization_service_error", details="secret detail"), 6) == [
        ("unavailable", {"reason": "authorization_service_error"})]


def test_segments_are_bounded():
    huge = segment({"segment_id": "x" * 500, "speaker": "S" * 500, "text": "w" * 10_000, "start": "nonsense"})
    assert len(huge["id"]) == 200 and len(huge["speaker"]) == 120 and len(huge["text"]) == 4000
    assert huge["start_ms"] == 0
    assert segment({"text": "neg", "start": -4})["start_ms"] == 0


def test_server_sent_events_are_one_line_of_json():
    out = sse("segments", {"segments": [{"text": "line one\nline two </script>"}]})
    assert out.startswith("event: segments\ndata: ") and out.endswith("\n\n")
    assert out.count("\n") == 3                       # the newline inside the text is escaped by JSON


def test_stream_slots_cap_each_person_and_the_server():
    slots = StreamSlots(per_person=2, total=3)
    assert slots.acquire(1) and slots.acquire(1) and not slots.acquire(1)
    assert slots.acquire(2) and not slots.acquire(3)               # the server is full
    slots.release(1)
    assert slots.acquire(3)
    slots.release(99)                                              # releasing what was never taken is harmless


# ---- the endpoint ---------------------------------------------------------------------------------------------------
class FakeSocket:
    def __init__(self, frames):
        self.frames, self.sent = list(frames), []

    async def send(self, text):
        self.sent.append(json.loads(text))

    async def recv(self):
        if not self.frames:
            raise ConnectionClosedOK(None, None)
        item = self.frames.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def wire(world: World, socket: FakeSocket | None = None, slots=None, fail=None):
    seen = {}

    @asynccontextmanager
    async def connect(url, **kwargs):
        seen.update(url=url, **kwargs)
        if fail:
            raise fail
        yield socket

    world.use_router(live_feed_router(MeetingAccess(world.service, world.accounts), connect=connect, slots=slots))
    return seen


@pytest.fixture
def live_world(tmp_path):
    return World(tmp_path, rows=[LIVE])


def test_a_live_meeting_streams_its_transcript_and_ends_with_the_meeting(live_world):
    socket = FakeSocket([frame(type="subscribed", meetings=[]),
                         frame(type="transcript", meeting={"id": 6}, segments=[{"text": "Pricing next week", "start": 3,
                                                                                 "speaker": "Ana"}]),
                         frame(type="transcript", meeting={"id": 9}, segments=[{"text": "someone else's", "start": 1}]),
                         frame(type="meeting.status", meeting={"id": 6}, payload={"status": "completed"}),
                         frame(type="transcript", meeting={"id": 6}, segments=[{"text": "after the end", "start": 9}])])
    seen = wire(live_world, socket)
    client = live_world.client(ADMIN)
    response = client.get("/meetings/6/live/stream")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-store"
    body = response.text
    assert "event: ready" in body and "Pricing next week" in body and '"ended":true' in body
    assert "someone else's" not in body and "after the end" not in body
    # the engine key goes in a header to the engine, never in the URL and never to the browser
    assert seen["url"].endswith("/ws") and "key" not in seen["url"]
    key = seen["additional_headers"]["X-API-Key"]
    assert key and key not in body
    assert socket.sent == [{"action": "subscribe", "meetings": [{"platform": ROW["platform"],
                                                                 "native_id": ROW["native_meeting_id"]}]}]


def test_a_meeting_that_is_not_live_has_nothing_to_stream(tmp_path):
    world = World(tmp_path)                                   # ROW is a finished meeting
    wire(world, FakeSocket([]))
    assert world.client(ADMIN).get("/meetings/6/live/stream").status_code == 204


def test_people_who_may_not_open_the_meeting_get_nothing(live_world):
    socket = FakeSocket([frame(type="transcript", meeting={"id": 6}, segments=[{"text": "private words", "start": 1}])])
    wire(live_world, socket)
    live_world.client(ADMIN)                                  # the admin owns the operator engine and meeting 6
    response = live_world.client(SAM).get("/meetings/6/live/stream")
    assert response.status_code == 404 and "private words" not in response.text
    assert live_world.client().get("/meetings/6/live/stream", follow_redirects=False).status_code in (302, 303, 307, 401)


def test_an_engine_that_cannot_be_reached_tells_the_page_to_fall_back(live_world):
    wire(live_world, fail=OSError("refused"))
    body = live_world.client(ADMIN).get("/meetings/6/live/stream").text
    assert "event: unavailable" in body and "refused" not in body


def test_a_feed_that_drops_mid_meeting_tells_the_page(live_world):
    wire(live_world, FakeSocket([frame(type="transcript", meeting={"id": 6}, segments=[{"text": "first", "start": 1}])]))
    body = live_world.client(ADMIN).get("/meetings/6/live/stream").text
    assert "first" in body and "event: unavailable" in body


def test_too_many_streams_are_refused_politely(live_world):
    full = StreamSlots(per_person=1, total=1)
    full.acquire(12345)                                        # someone else holds the only slot
    wire(live_world, FakeSocket([]), slots=full)
    body = live_world.client(ADMIN).get("/meetings/6/live/stream").text
    assert "event: busy" in body and "event: ready" not in body


def test_a_finished_stream_gives_its_slot_back(live_world):
    slots = StreamSlots(per_person=1, total=1)
    wire(live_world, FakeSocket([frame(type="meeting.status", meeting={"id": 6}, payload={"status": "completed"})]),
         slots=slots)
    live_world.client(ADMIN).get("/meetings/6/live/stream")
    assert slots.acquire(1)


def test_a_stream_stops_when_the_person_may_no_longer_watch(live_world, monkeypatch):
    # Access is checked again while the stream runs: a turned-off person, a revoked grant or a meeting made private
    # ends the relay instead of letting it run on for hours.
    import dialo_intel.web_live_feed as feed
    monkeypatch.setattr(feed, "RECHECK_S", 0)                  # check on every frame in this test
    frames = [frame(type="transcript", meeting={"id": 6}, segments=[{"text": f"line {n}", "start": n}])
              for n in range(1, 6)]
    wire(live_world, FakeSocket(frames))
    client = live_world.client(ADMIN)
    calls = []

    def revoked(self, user, meeting_id):
        calls.append(meeting_id)
        return len(calls) < 3                                  # allowed twice, then no longer
    monkeypatch.setattr(MeetingAccess, "can_read", revoked)
    body = client.get("/meetings/6/live/stream").text
    assert "line 1" in body and "line 5" not in body and "event: unavailable" in body


# ---- backfill: lines confirmed before the socket was subscribed, or during a reconnect, are sent first -------------
def test_the_stream_starts_with_lines_the_page_does_not_have_yet(live_world):
    # FakeEngine.segments has one confirmed line at 1 s ("Our CAQH backlog is hurting us")
    wire(live_world, FakeSocket([frame(type="meeting.status", meeting={"id": 6}, payload={"status": "completed"})]))
    body = live_world.client(ADMIN).get("/meetings/6/live/stream?after=0").text
    assert body.index("CAQH backlog") < body.index('"ended":true')
    assert "\nid: 1000\n" in body                              # the browser resumes from here after a reconnect


def test_lines_well_before_what_the_page_has_are_not_sent_again(live_world):
    wire(live_world, FakeSocket([frame(type="meeting.status", meeting={"id": 6}, payload={"status": "completed"})]))
    body = live_world.client(ADMIN).get("/meetings/6/live/stream?after=999000").text
    assert "CAQH backlog" not in body


def test_a_reconnect_resumes_from_the_last_event_it_saw(live_world):
    wire(live_world, FakeSocket([frame(type="meeting.status", meeting={"id": 6}, payload={"status": "completed"})]))
    body = live_world.client(ADMIN).get("/meetings/6/live/stream", headers={"Last-Event-ID": "999000"}).text
    assert "CAQH backlog" not in body
    nonsense = live_world.client(ADMIN).get("/meetings/6/live/stream?after=-5",
                                            headers={"Last-Event-ID": "x<script>"}).text
    assert "CAQH backlog" in nonsense                          # bad values are ignored, never echoed
    assert "<script>" not in nonsense


def test_a_malformed_retraction_is_ignored_not_fatal():
    assert events(frame(type="transcript_retract", meeting={"id": 6}, segment_ids=7), 6) == []
