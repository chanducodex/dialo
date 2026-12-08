"""Meeting video: the engine's video recording is preferred, played in a video player with the speaker
timeline under it, and streamed and downloaded like the audio."""
from html import unescape

import httpx
import pytest

from dialo_intel.engine_client import EngineClient
from tests.fakes import World

ADMIN = "admin@example.test"
AUDIO = {"id": 501, "type": "audio", "format": "webm"}
VIDEO = {"id": 502, "type": "video", "format": "webm"}


def engine_with(recordings, video_final=True, detail_status=200):
    """The engine's recordings API: the list (no upload bookkeeping) and one recording's detail, where
    each media file says whether its upload finished (`is_final`)."""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/recordings":
            return httpx.Response(200, json={"recordings": recordings})
        if detail_status != 200:
            return httpx.Response(detail_status, json={"detail": "boom"})
        rec_id = int(request.url.path.rsplit("/", 1)[1])
        rec = next(r for r in recordings if r["id"] == rec_id)
        files = [{**m, "is_final": video_final if m["type"] == "video" else True} for m in rec["media_files"]]
        return httpx.Response(200, json={**rec, "media_files": files})

    client = httpx.Client(base_url="http://engine", transport=httpx.MockTransport(handler))
    return EngineClient("http://engine", "key", client=client), seen


@pytest.mark.parametrize("files, expected", [
    ([AUDIO, VIDEO], {"id": 9, "media_id": 502, "format": "webm", "kind": "video"}),
    ([VIDEO, AUDIO], {"id": 9, "media_id": 502, "format": "webm", "kind": "video"}),
    ([AUDIO], {"id": 9, "media_id": 501, "format": "webm", "kind": "audio"}),
])
def test_a_finished_video_is_preferred_and_audio_is_the_fallback(files, expected):
    engine, seen = engine_with([{"id": 9, "meeting_id": 6, "media_files": files}])
    assert engine.recording_for(6) == expected
    assert "meeting_id=6" in seen[0]                       # asks for this meeting, not the latest page


@pytest.mark.parametrize("video_final, detail_status", [(False, 200), (True, 500)])
def test_an_unfinished_or_unknown_video_falls_back_to_the_audio(video_final, detail_status):
    engine, seen = engine_with([{"id": 9, "meeting_id": 6, "media_files": [AUDIO, VIDEO]}],
                               video_final=video_final, detail_status=detail_status)
    assert engine.recording_for(6) == {"id": 9, "media_id": 501, "format": "webm", "kind": "audio"}
    assert any(url.endswith("/recordings/9") for url in seen)     # it asked whether the video finished


def test_an_unfinished_video_without_audio_is_no_recording_yet():
    engine, _ = engine_with([{"id": 9, "meeting_id": 6, "media_files": [VIDEO]}], video_final=False)
    assert engine.recording_for(6) is None


def test_no_recording_for_other_meetings_or_empty_ones():
    engine, _ = engine_with([{"id": 9, "meeting_id": 7, "media_files": [VIDEO]},
                             {"id": 10, "meeting_id": 6, "media_files": []}])
    assert engine.recording_for(6) is None


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def with_recording(world, kind):
    engine = world.operator_engine
    engine.recording_for = lambda meeting_id: ({"id": 11, "media_id": 22, "format": "webm", "kind": kind}
                                               if meeting_id == 6 else None)
    return engine


def test_a_video_recording_plays_in_a_video_player_with_the_timeline_under_it(world):
    with_recording(world, "video")
    page = unescape(world.client(ADMIN).get("/meetings/6").text)
    assert '<video id="player"' in page and "<audio" not in page
    assert page.index('<video id="player"') < page.index("Who talked") < page.index('data-tab="notes"')
    assert "data-playhead" in page and 'data-total-ms="' in page
    assert "Recording (video)" in page and "Audio recording" not in page
    assert 'tabindex="0" role="button"' in page                    # timeline bars work from the keyboard
    assert "data-follow" in page                                   # the transcript follows playback


def test_an_audio_recording_keeps_the_audio_player(world):
    with_recording(world, "audio")
    page = world.client(ADMIN).get("/meetings/6").text
    assert '<audio id="player"' in page and "<video" not in page and "Audio recording" in page


def test_no_recording_means_no_player_and_no_clickable_bars(world):
    with_recording(world, "video")
    world.operator_engine.recording_for = lambda meeting_id: None
    page = world.client(ADMIN).get("/meetings/6").text
    assert 'id="player"' not in page and "data-playhead" not in page and 'role="button"' not in page


def test_the_video_streams_with_ranges_and_downloads_as_a_file(world):
    engine = with_recording(world, "video")
    seen = []

    def media(recording_id, media_id, byte_range=None):
        seen.append((recording_id, media_id, byte_range))
        return 206, {"content-type": "video/webm", "content-range": "bytes 0-3/10", "content-length": "4",
                     "accept-ranges": "bytes"}, iter([b"WEBM"])

    engine.media = media
    browser = world.client(ADMIN)
    part = browser.get("/meetings/6/recording", headers={"range": "bytes=0-3"})
    assert part.status_code == 206 and part.headers["content-type"] == "video/webm"
    assert part.headers["content-range"] == "bytes 0-3/10" and part.content == b"WEBM"
    assert seen[-1] == (11, 22, "bytes=0-3")
    download = browser.get("/meetings/6/recording?download=true")
    assert 'filename="dialo-meeting-6.webm"' in download.headers["content-disposition"]


def test_the_recording_is_refused_to_people_outside_the_meeting(world):
    with_recording(world, "video")
    world.client(ADMIN)                                            # the admin claims the operator account
    outsider = world.client("sam@example.test")
    assert outsider.get("/meetings/6/recording").status_code == 404


@pytest.mark.parametrize("kind, fmt, engine_type, served", [
    ("video", "webm", "video/webm", "video/webm"),
    ("video", "webm", "video/webm; codecs=vp9", "video/webm; codecs=vp9"),
    ("audio", "webm", "audio/webm", "audio/webm"),
    ("video", "webm", "application/octet-stream", "video/webm"),
    ("video", "mp4", "application/octet-stream", "video/mp4"),
    ("audio", "wav", "application/octet-stream", "audio/wav"),
    ("video", "webm", "text/html", "video/webm"),
    ("audio", "webm", "image/svg+xml", "audio/webm"),
    ("video", "webm", None, "video/webm"),
])
def test_the_recording_is_only_ever_served_as_audio_or_video(world, kind, fmt, engine_type, served):
    engine = with_recording(world, kind)
    engine.recording_for = lambda meeting_id: {"id": 11, "media_id": 22, "format": fmt, "kind": kind}
    headers = {"content-length": "4"} | ({"content-type": engine_type} if engine_type else {})
    engine.media = lambda recording_id, media_id, byte_range=None: (200, dict(headers), iter([b"DATA"]))
    response = world.client(ADMIN).get("/meetings/6/recording")
    assert response.status_code == 200 and response.headers["content-type"] == served


def test_a_recording_stream_is_closed_when_the_response_ends(world):
    engine = with_recording(world, "video")
    closed = []

    class Body:
        def __iter__(self):
            return iter([b"WE", b"BM"])

        def close(self):
            closed.append(True)

    engine.media = lambda recording_id, media_id, byte_range=None: (200, {"content-type": "video/webm"}, Body())
    part = world.client(ADMIN).get("/meetings/6/recording")
    assert part.status_code == 200 and part.content == b"WEBM" and closed == [True]


def test_a_stream_the_viewer_abandons_is_still_closed():
    # the browser drops range requests all the time while a video plays: the engine connection must come back
    import anyio
    from dialo_intel.web_common import relay_bytes
    closed = []

    class Body:
        def __iter__(self):
            return iter([b"a", b"b", b"c"])

        def close(self):
            closed.append(True)

    async def abandon():
        chunks = relay_bytes(Body())
        assert await chunks.__anext__() == b"a"
        await chunks.aclose()                                   # what Starlette does when the client goes away

    anyio.run(abandon)
    assert closed == [True]
