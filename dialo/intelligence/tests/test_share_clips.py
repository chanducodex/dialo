"""Clip links are cut on the server: a clip's recording is its own file holding only that range, never the
whole meeting. The cutter is a test double here, except in the one test that runs the real ffmpeg."""
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import time
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone

import pytest

from dialo_intel import share_clips
from dialo_intel.share_clips import (CUTS_AT_ONCE, CUTS_PER_PERSON, CUTS_WAITING, EDGE_S, ClipCancelled, ClipFailed,
                                     ClipService, FfmpegCutter, cut_command)
from dialo_intel.share_store import TOO_LONG_TO_CUT, LinkOptions, ShareError, ShareStore
from dialo_intel.web_common import Pages, make_templates
from dialo_intel.web_meetings import MeetingAccess
from dialo_intel.web_share import share_router
from tests.fakes import ORIGIN, World

ADMIN = "admin@example.test"
GIB = 1024 ** 3
NOW = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
CLIP = b"CLIP-ONLY"


class HeldJobs:
    """An executor that keeps jobs until the test runs them: a cut 'in the background'."""

    def __init__(self):
        self.jobs = []

    def submit(self, fn, *args):
        self.jobs.append((fn, args))

    def run(self):
        jobs, self.jobs = self.jobs, []
        for fn, args in jobs:
            fn(*args)


class FakeCutter:
    def __init__(self, fail=False, available=True, during=None):
        self.fail, self.ready, self.during, self.calls = fail, available, during, []

    def available(self):
        return self.ready

    def __call__(self, source, out, start, length, kind, cancelled):
        self.calls.append({"source": source.read_bytes(), "start": start, "length": length, "kind": kind})
        if self.during:
            self.during()
        if self.fail:
            out.write_bytes(b"half a file")
            raise ClipFailed("ffmpeg couldn't cut the clip.")
        out.write_bytes(CLIP)


def clip_world(tmp_path, cutter=None, free=50 * GIB, held=True):
    w = World(tmp_path)
    access = MeetingAccess(w.service, w.accounts)
    w.store, w.jobs, w.cutter = access.grants, HeldJobs() if held else None, cutter or FakeCutter()
    w.clips = ClipService(access.grants, w.accounts.engine_for_account, w.cutter, executor=w.jobs,
                          free_bytes=lambda _path: free, background_sweep=False)
    w.use_router(share_router(w.service, w.accounts, w.settings, Pages(make_templates()), access, clips=w.clips))
    w.media_calls = []
    engine, original = w.operator_engine, w.operator_engine.media
    engine.media = lambda *args, **kw: (w.media_calls.append(args), original(*args, **kw))[1]
    return w


@pytest.fixture
def world(tmp_path):
    return clip_world(tmp_path)


def make_clip(world, **form):
    browser = world.client(ADMIN)
    data = {"days": "7", "show_recording": "on", "clip_start": "0.5", "clip_end": "5", **form}
    done = browser.post("/meetings/6/share/link", data=data, headers=ORIGIN, follow_redirects=False)
    assert done.status_code == 303, done.text
    token = re.search(r"/s/([A-Za-z0-9_-]{40,})", browser.get(done.headers["location"]).text).group(1)
    return token, world.store.links_for(6)[0]


# ---- the public side ---------------------------------------------------------------------------------
def test_a_clip_is_cut_in_the_background_and_only_the_clip_is_served(world):
    token, link = make_clip(world)
    public = world.client()
    waiting = public.get(f"/s/{token}")
    assert waiting.status_code == 200 and "Preparing the clip" in waiting.text and "CAQH" in waiting.text
    assert "<video" not in waiting.text and "<audio" not in waiting.text
    assert f'data-clip-status="/s/{token}/clip"' in waiting.text and "/static/share.js" in waiting.text
    assert public.get(f"/s/{token}/recording").status_code == 404
    assert public.get(f"/s/{token}/clip").json() == {"state": "preparing"}
    assert world.media_calls == []                                      # nothing streamed while waiting

    world.jobs.run()
    assert world.cutter.calls == [{"source": b"OGG!", "start": 0.5, "length": 4.5, "kind": "audio"}]
    assert len(world.media_calls) == 1                                  # the cut read the recording once
    assert public.get(f"/s/{token}/clip").json() == {"state": "ready"}
    page = public.get(f"/s/{token}").text
    assert f'src="/s/{token}/recording"' in page and "#t=" not in page and "data-clip-" not in page
    assert 'data-seek="0.5"' in page                                    # seeking counts from the clip's start
    media = public.get(f"/s/{token}/recording")
    assert media.status_code == 200 and media.content == CLIP and media.headers["content-type"] == "audio/webm"
    part = public.get(f"/s/{token}/recording", headers={"Range": "bytes=0-3"})
    assert part.status_code == 206 and part.content == b"CLIP" and part.headers["content-range"] == "bytes 0-3/9"
    assert public.get(f"/s/{token}/recording?download=1").status_code == 403
    assert len(world.media_calls) == 1                                  # playback never touches the full file


def test_a_clip_never_falls_back_to_the_whole_recording(world):
    token, link = make_clip(world)
    public = world.client()
    world.jobs.run()
    world.store.clip_path(link.id).unlink()                              # ready, but the file is gone
    assert public.get(f"/s/{token}/recording").status_code == 404
    world.store.set_clip(link.id, "failed", error="x", now=NOW)
    assert public.get(f"/s/{token}/recording").status_code == 404
    assert len(world.media_calls) == 1


def test_a_failed_cut_shows_the_transcript_only_and_tells_the_owner(tmp_path):
    world = clip_world(tmp_path, FakeCutter(fail=True))
    token, link = make_clip(world)
    world.jobs.run()
    page = world.client().get(f"/s/{token}").text
    assert "CAQH" in page and "<audio" not in page and "<video" not in page and "Preparing" not in page
    assert world.client().get(f"/s/{token}/recording").status_code == 404
    manage = world.client(ADMIN).get("/meetings/6/share").text
    assert "ffmpeg couldn&#39;t cut the clip." in manage and "transcript part only" in manage
    assert not any(world.store.clips_dir.iterdir())                      # partial files are cleaned up


def test_the_owner_sees_a_clip_being_prepared_then_ready(world):
    make_clip(world)
    admin = world.client(ADMIN)
    assert "Preparing the clip" in admin.get("/meetings/6/share").text
    world.jobs.run()
    assert "Clip ready" in admin.get("/meetings/6/share").text


# ---- creating a clip link ----------------------------------------------------------------------------
def test_clip_links_with_the_recording_need_ffmpeg(tmp_path):
    world = clip_world(tmp_path, FakeCutter(available=False))
    admin = world.client(ADMIN)
    refused = admin.post("/meetings/6/share/link", data={"days": "7", "show_recording": "on", "clip_start": "1",
                                                         "clip_end": "9"}, headers=ORIGIN)
    assert refused.status_code == 400 and "ffmpeg" in refused.text and world.store.links_for(6) == []
    token, link = make_clip(world, show_recording="")                    # the transcript part still works
    assert link.clip_state == "" and world.jobs.jobs == []


def test_clip_links_are_refused_when_the_disk_is_nearly_full(tmp_path):
    world = clip_world(tmp_path, free=100 * 1024 * 1024)
    refused = world.client(ADMIN).post("/meetings/6/share/link", data={"days": "7", "show_recording": "on",
                                                                       "clip_start": "1", "clip_end": "9"}, headers=ORIGIN)
    assert refused.status_code == 400 and "disk space" in refused.text and world.store.links_for(6) == []


def test_one_person_has_only_a_few_clips_cutting_at_once(world):
    for _ in range(CUTS_PER_PERSON):
        make_clip(world)
    busy = world.client(ADMIN).post("/meetings/6/share/link", data={"days": "7", "show_recording": "on",
                                                                    "clip_start": "1", "clip_end": "9"}, headers=ORIGIN)
    assert busy.status_code == 400 and "your other clips" in busy.text
    assert len(world.store.links_for(6)) == CUTS_PER_PERSON
    world.jobs.run()
    make_clip(world)


def test_only_a_few_cuts_run_or_wait_at_once(world):
    with ExitStack() as held:
        for person in range(CUTS_AT_ONCE + CUTS_WAITING):
            held.enter_context(world.clips.reserved(True, person))
        with pytest.raises(ShareError, match="other clips"):
            held.enter_context(world.clips.reserved(True, 999))
    with world.clips.reserved(True, 999):                                # slots not used are given back
        pass


def test_clip_links_are_refused_when_clip_storage_is_full(world, monkeypatch):
    make_clip(world)
    world.jobs.run()
    monkeypatch.setattr(share_clips, "MAX_CLIPS_BYTES", len(CLIP))
    full = world.client(ADMIN).post("/meetings/6/share/link", data={"days": "7", "show_recording": "on",
                                                                    "clip_start": "1", "clip_end": "9"}, headers=ORIGIN)
    assert full.status_code == 400 and "clip storage is full" in full.text


def test_clips_are_at_most_ten_minutes(tmp_path):
    store = ShareStore(tmp_path / "s.db")
    base = {"days": 7, "password": "", "show_recording": True, "allow_download": False, "restrict_to": ()}
    store.create_link(6, owner_id=1, created_by=1, options=LinkOptions(**base, clip_start=60, clip_end=660), now=NOW)
    with pytest.raises(ShareError, match="10 minutes"):
        store.create_link(6, owner_id=1, created_by=1, options=LinkOptions(**base, clip_start=60, clip_end=660.1),
                          now=NOW)


# ---- clip files end with their link ------------------------------------------------------------------
def test_turning_off_a_clip_link_deletes_its_file(world):
    token, link = make_clip(world)
    world.jobs.run()
    assert world.store.clip_path(link.id).read_bytes() == CLIP
    world.client(ADMIN).post(f"/meetings/6/share/link/{link.id}/revoke", headers=ORIGIN)
    assert not world.store.clip_path(link.id).exists()
    assert world.client().get(f"/s/{token}/recording").status_code == 404


def test_deleting_the_meeting_deletes_its_clip_files(world):
    token, link = make_clip(world)
    world.jobs.run()
    done = world.client(ADMIN).post("/meetings/6/delete", data={"confirm": "delete"}, headers=ORIGIN,
                                    follow_redirects=False)
    assert done.status_code == 303 and not world.store.clip_path(link.id).exists()
    assert world.store.link_by_id(link.id) is None


def test_expired_and_stray_clip_files_are_swept(world):
    _, old = make_clip(world, days="1")
    _, kept = make_clip(world, days="30")
    world.jobs.run()
    stray = [world.store.clips_dir / "999.webm", world.store.clips_dir / f"{kept.id}.abc123.part"]
    for path in stray:
        path.write_bytes(b"x")
    world.clips.sweep(now=datetime.now(timezone.utc) + timedelta(days=2))
    assert not world.store.clip_path(old.id).exists() and not any(p.exists() for p in stray)
    assert world.store.clip_path(kept.id).read_bytes() == CLIP


def test_a_link_turned_off_while_cutting_is_never_published(tmp_path):
    holder = {}
    cutter = FakeCutter(during=lambda: holder["world"].store.revoke_link(holder["link"].id, meeting_id=6, now=NOW))
    world = holder["world"] = clip_world(tmp_path, cutter)
    token, holder["link"] = make_clip(world)
    world.jobs.run()
    assert cutter.calls and not any(world.store.clips_dir.iterdir())
    assert world.store.link_by_id(holder["link"].id).clip_state != "ready"


def test_a_meeting_deleted_while_cutting_leaves_nothing_behind(tmp_path):
    holder = {}
    world = holder["world"] = clip_world(tmp_path, FakeCutter(during=lambda: holder["world"].store.forget_meeting(6)))
    token, link = make_clip(world)
    world.jobs.run()
    assert world.store.link_by_id(link.id) is None and not any(world.store.clips_dir.iterdir())


def test_a_deleted_recording_ends_its_clips_but_not_their_links(world):
    token, link = make_clip(world)
    world.jobs.run()
    assert world.store.drop_meeting_clips(6, "The recording was deleted.", NOW) == [link.id]
    public = world.client()
    assert public.get(f"/s/{token}/recording").status_code == 404
    assert public.get(f"/s/{token}/clip").json() == {"state": "failed"}
    assert "CAQH" in public.get(f"/s/{token}").text                     # the transcript part still shows
    assert not world.store.clip_path(link.id).exists() and world.store.link_by_id(link.id).revoked_at is None
    assert "The recording was deleted." in world.client(ADMIN).get("/meetings/6/share").text


def test_a_recording_deleted_while_cutting_is_never_published(tmp_path):
    holder = {}
    world = holder["world"] = clip_world(tmp_path, FakeCutter(
        during=lambda: holder["world"].store.drop_meeting_clips(6, "The recording was deleted.", NOW)))
    token, link = make_clip(world)
    world.jobs.run()
    found = world.store.link_by_id(link.id)
    assert (found.clip_state, found.clip_error) == ("failed", "The recording was deleted.")
    assert world.cutter.calls and not any(world.store.clips_dir.iterdir())


def test_a_recording_deleted_as_its_clip_is_published_never_shows_ready(world):
    store, set_clip = world.store, world.store.set_clip

    def deleted_just_before(link_id, state, **kw):
        if state == "ready":
            store.drop_meeting_clips(6, "The recording was deleted.", NOW)
        return set_clip(link_id, state, **kw)
    store.set_clip = deleted_just_before
    token, link = make_clip(world)
    world.jobs.run()
    found = store.link_by_id(link.id)
    assert (found.clip_state, found.clip_error) == ("failed", "The recording was deleted.")
    assert not any(store.clips_dir.iterdir())
    assert "Clip ready" not in world.client(ADMIN).get("/meetings/6/share").text


@pytest.mark.parametrize("status, headers, reason", [
    (500, {"content-length": "4"}, "didn't send the recording (500)"),
    (200, {"content-length": str(9 * GIB)}, "too large"),
])
def test_a_recording_that_cant_be_fetched_fails_the_clip_and_closes_the_stream(tmp_path, status, headers, reason):
    world = clip_world(tmp_path)
    closed = []

    def body():
        try:
            yield b"OGG!"
        finally:
            closed.append(True)

    world.operator_engine.media = lambda *args: (status, headers, body())
    token, link = make_clip(world)
    world.jobs.run()
    found = world.store.link_by_id(link.id)
    assert found.clip_state == "failed" and reason in found.clip_error and closed == [True]
    assert world.cutter.calls == [] and not any(world.store.clips_dir.iterdir())


def test_ffmpeg_is_killed_when_the_link_is_turned_off_or_time_runs_out(monkeypatch):
    monkeypatch.setattr(share_clips, "cut_command",
                        lambda binary, *args: [binary, "-c", "import time; time.sleep(60)"])
    started = time.monotonic()
    with pytest.raises(ClipCancelled):
        FfmpegCutter(sys.executable)("in", "out", 0, 1, "audio", cancelled=lambda: True)
    with pytest.raises(ClipFailed, match="too long"):
        FfmpegCutter(sys.executable, timeout_s=0.5)("in", "out", 0, 1, "audio", cancelled=lambda: False)
    assert time.monotonic() - started < 10 and not share_clips._running._processes


def test_clip_links_from_before_server_cuts_are_cut_too(tmp_path):
    path = tmp_path / "dialo.db"
    old = ShareStore(path)
    base = {"days": 7, "password": "", "show_recording": True, "allow_download": False, "restrict_to": ()}
    _, short = old.create_link(6, owner_id=1, created_by=1, options=LinkOptions(**base, clip_start=1, clip_end=9), now=NOW)
    _, lengthy = old.create_link(6, owner_id=1, created_by=1, options=LinkOptions(**base, clip_start=0, clip_end=60),
                              now=NOW)
    with sqlite3.connect(path) as db:                                    # as they were: no clip record at all
        db.execute("DELETE FROM share_clips")
        db.execute("UPDATE share_links SET clip_end = 900 WHERE id = ?", (lengthy.id,))
    store = ShareStore(path)
    assert store.link_by_id(short.id).clip_state == "preparing"
    assert (store.link_by_id(lengthy.id).clip_state, store.link_by_id(lengthy.id).clip_error) == ("failed", TOO_LONG_TO_CUT)


def test_a_clip_whose_link_expired_before_a_restart_is_not_cut(world):
    token, link = make_clip(world, days="1")
    with sqlite3.connect(world.settings.data_dir / "dialo.db") as db:
        db.execute("UPDATE share_links SET expires_at = ? WHERE id = ?",
                   ((datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(), link.id))
    jobs = HeldJobs()
    ClipService(world.store, world.accounts.engine_for_account, FakeCutter(), executor=jobs,
                free_bytes=lambda _path: 50 * GIB, background_sweep=False).resume()
    assert jobs.jobs == [] and world.store.link_by_id(link.id).clip_state == "failed"


def test_the_background_sweep_ends_clips_of_meetings_deleted_outside_dialo(world):
    token, link = make_clip(world)
    world.jobs.run()
    world.clips.sweep()
    assert world.store.clip_path(link.id).exists()                       # the meeting is still there
    world.operator_engine.rows = []                                      # deleted in the engine directly
    world.clips.sweep(ask_engine=True)
    assert not world.store.clip_path(link.id).exists() and world.store.link_by_id(link.id).revoked_at


def test_by_default_cuts_run_on_background_workers(tmp_path):
    world = clip_world(tmp_path, held=False)
    token, link = make_clip(world)
    deadline = time.monotonic() + 10
    while world.store.link_by_id(link.id).clip_state == "preparing" and time.monotonic() < deadline:
        time.sleep(0.02)
    assert world.store.link_by_id(link.id).clip_state == "ready"
    assert world.client().get(f"/s/{token}/recording").content == CLIP


def test_clips_still_preparing_resume_after_a_restart(world):
    token, link = make_clip(world)
    restarted, jobs = FakeCutter(), HeldJobs()
    again = ClipService(world.store, world.accounts.engine_for_account, restarted, executor=jobs,
                        free_bytes=lambda _path: 50 * GIB, background_sweep=False)
    again.resume()
    jobs.run()
    assert restarted.calls and world.store.link_by_id(link.id).clip_state == "ready"


# ---- the ffmpeg command ------------------------------------------------------------------------------
def test_the_cut_re_encodes_exactly_the_range():
    video = cut_command("ffmpeg", "in.webm", "out.part", 95.5, 30.0, "video")
    assert video.index("-ss") < video.index("-i") < video.index("-t")      # seek the input, then limit the output
    assert video[video.index("-ss") + 1] == "95.500" and video[video.index("-t") + 1] == "30.000"
    joined = " ".join(video)
    for part in ("-c:v libvpx-vp9", "-deadline realtime", "-cpu-used 8", "-crf 40 -b:v 0", "-g 80", "-c:a libopus",
                 f"atrim=start={EDGE_S:.3f}:end={30 - EDGE_S:.3f}", "-map_metadata -1", "-abort_on empty_output_stream",
                 "-f webm"):
        assert part in joined, part
    assert "copy" not in video
    audio = " ".join(cut_command("ffmpeg", "in.webm", "out.part", 0, 12.5, "audio"))
    assert "-vn" in audio and "libvpx" not in audio and "-c:a libopus" in audio


# ---- the real ffmpeg ---------------------------------------------------------------------------------
def _run(*args):
    return subprocess.run(args, capture_output=True, text=True, check=True).stdout


def _samples(ffmpeg, path):
    raw = subprocess.run([ffmpeg, "-v", "error", "-i", str(path), "-vn", "-ac", "1", "-f", "s16le", "-"],
                         capture_output=True, check=True).stdout
    return struct.unpack(f"<{len(raw) // 2}h", raw)


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg is not installed")
def test_the_real_ffmpeg_cuts_exactly_the_clip(tmp_path):
    """A notetaker-like WebM (VP9 at 8 fps with a keyframe every 10 s, plus Opus) that is bright and loud
    outside 4-7 s and dark and silent inside it. The clip must be dark and silent: nothing from either side."""
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    source = tmp_path / "meeting.webm"
    outside = "(lt(T,4)+gte(T,7))"
    _run(ffmpeg, "-v", "error", "-f", "lavfi", "-i",
         f"color=c=black:s=320x240:r=8:d=12,format=yuv420p,geq=lum='16+219*{outside}':cb=128:cr=128",
         "-f", "lavfi", "-i", f"aevalsrc='0.5*sin(2*PI*440*t)*{outside.replace('T', 't')}':s=48000:d=12",
         "-c:v", "libvpx-vp9", "-crf", "40", "-b:v", "0", "-deadline", "realtime", "-cpu-used", "8", "-g", "80",
         "-c:a", "libopus", "-b:a", "64k", str(source))

    def duration(path):
        return float(_run(ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)))

    copied = tmp_path / "copied.webm"                     # the negative control: a stream copy leaks
    _run(ffmpeg, "-v", "error", "-ss", "4", "-i", str(source), "-t", "3", "-c", "copy", str(copied))
    assert duration(copied) > 6 and max(abs(s) for s in _samples(ffmpeg, copied)) > 10000

    clip = tmp_path / "clip.webm"
    FfmpegCutter(ffmpeg)(source, clip, 4.0, 3.0, "video", cancelled=lambda: False)
    assert abs(duration(clip) - 3.0) < 0.05
    frames = _run(ffprobe, "-v", "error", "-select_streams", "v:0", "-count_frames", "-show_entries",
                  "stream=nb_read_frames,start_time", "-of", "csv=p=0", str(clip)).strip()
    assert frames == "0.000000,24"                         # 3 s at 8 fps, starting at zero
    stats = subprocess.run([ffmpeg, "-i", str(clip), "-an", "-vf",
                            "signalstats,metadata=print:key=lavfi.signalstats.YAVG", "-f", "null", "-"],
                           capture_output=True, text=True, check=True).stderr
    brightness = [float(v) for v in re.findall(r"YAVG=([0-9.]+)", stats)]
    assert len(brightness) == 24 and max(brightness) < 40  # every frame dark: no frame from outside 4-7 s
    sound = _samples(ffmpeg, clip)
    assert len(sound) > 2.9 * 48000 and max(abs(s) for s in sound) < 1000    # silent: no tone from either side

    talk = tmp_path / "talk.webm"                          # an audio-only recording
    _run(ffmpeg, "-v", "error", "-i", str(source), "-vn", "-c:a", "copy", str(talk))
    spoken = tmp_path / "spoken.webm"
    FfmpegCutter(ffmpeg)(talk, spoken, 4.0, 3.0, "audio", cancelled=lambda: False)
    streams = _run(ffprobe, "-v", "error", "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(spoken)).split()
    assert streams == ["opus"] and abs(duration(spoken) - 3.0) < 0.05
    assert max(abs(s) for s in _samples(ffmpeg, spoken)) < 1000

    late = tmp_path / "late.webm"                          # a clip after the end of the recording fails cleanly
    with pytest.raises(ClipFailed):
        FfmpegCutter(ffmpeg)(source, late, 20.0, 3.0, "video", cancelled=lambda: False)


def test_a_clip_link_never_allows_downloads_even_when_ticked():
    from dialo_intel.web_share import link_options
    clip = link_options("7", "", "on", "on", "", "10", "20")
    whole = link_options("7", "", "on", "on", "", "", "")
    assert clip.allow_download is False and whole.allow_download is True
