"""Clip links cut on the server: a clip that includes the recording gets its own media file holding only that
range, so the link can never serve the rest of the meeting.

Creating such a link takes a slot first. It is refused, with the reason, when ffmpeg is missing, the disk is
nearly full or too many cuts are already waiting. Then, in the background:

1. the meeting's recording is downloaded from the engine into a work file in the clips folder;
2. ffmpeg re-encodes just the range (VP9 realtime + Opus for video, Opus for audio): see cut_command;
3. the result becomes clips/<link id>.webm, but only while the link is still on.

The public recording route serves only that file. A failed cut leaves the link showing the transcript part
only, and the owner sees why. Work files are always removed. Finished clips go with their link (share_store),
and a sweep deletes the files of expired or unknown links.
"""
from __future__ import annotations

import atexit
import inspect
import logging
import os
import queue
import secrets
import shutil
import subprocess
import threading
import time
import weakref
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator, Protocol

from dialo_intel.engine_client import EngineError
from dialo_intel.share_store import Link, ShareError, ShareStore

log = logging.getLogger("dialo.share")
CUTS_AT_ONCE = 2                    # ffmpeg processes at a time (decoding, filters and encoding: CUT_THREADS each)
CUTS_WAITING = 8                    # beyond this many queued cuts, new clip links are refused for now
CUTS_PER_PERSON = 3                 # one person's clips queued or cutting at once
CUT_THREADS = 2
CUT_NICENESS = 10                   # on Linux, ffmpeg yields the CPU to the web app
CUT_TIMEOUT_S = 15 * 60
MIN_FREE_BYTES = 2 * 1024 ** 3      # a cut never leaves less free disk than this
MAX_CLIPS_BYTES = 20 * 1024 ** 3    # all finished clips together
MAX_SOURCE_BYTES = 8 * 1024 ** 3    # recordings larger than this aren't cut
INPUT_FORMATS = "matroska,webm,mov,mp4,m4a,3gp,3g2,mj2,ogg,wav"   # what ffmpeg may read a recording as
CHECK_EVERY_BYTES = 32 * 1024 ** 2  # while downloading: is the link still on, is there still room
EDGE_S = 0.010                      # the audio is trimmed this far inside each end (see cut_command)
SWEEP_EVERY_S = 10 * 60
VIDEO_CODEC = ("-c:v", "libvpx-vp9", "-pix_fmt", "yuv420p", "-crf", "40", "-b:v", "0", "-deadline", "realtime",
               "-cpu-used", "8", "-row-mt", "1", "-g", "80")      # the notetaker's own VP9 settings
AUDIO_CODEC = ("-c:a", "libopus", "-b:a", "64k")
FFMPEG_ENV = ("PATH", "SYSTEMROOT", "LD_LIBRARY_PATH", "TMP", "TEMP")    # ffmpeg sees none of Dialo's secrets

INCLUDE = "Untick \"Include the recording\" to share this part of the transcript"
NO_FFMPEG = f"Dialo can't cut clips on this server because ffmpeg isn't installed. {INCLUDE}, or ask an admin to install it."
LOW_DISK = f"Dialo's server is low on disk space, so it can't prepare a clip right now. {INCLUDE}, or try again later."
BUSY = "Dialo is preparing other clips right now. Try again in a few minutes."
YOURS_BUSY = "Dialo is still preparing your other clips. Try again when they are ready."
STORE_FULL = f"Dialo's clip storage is full. {INCLUDE}, or turn off clip links you no longer need."
TURNED_OFF = "The link was turned off before its clip was ready."


class ClipFailed(Exception):
    """A cut that didn't work, in words for the link's owner."""


class ClipCancelled(ClipFailed):
    """The link was turned off (or its meeting or recording deleted) while its clip was being cut."""


class Cutter(Protocol):
    def available(self) -> bool: ...

    def __call__(self, source: Path, out: Path, start: float, length: float, kind: str,
                 cancelled: Callable[[], bool]) -> None: ...


def cut_command(ffmpeg: str, source, out, start: float, length: float, kind: str) -> list[str]:
    """ffmpeg arguments that re-encode exactly [start, start + length) of `source` into a WebM at `out`.

    `-ss` before the input seeks to the keyframe before `start`, decodes from there and drops every frame
    before `start` (a stream copy would keep everything from that keyframe on); `-t` ends the output at
    `length`. WebM times are whole milliseconds and Opus sought mid-file lands about 1 ms early, so the
    audio is trimmed EDGE_S inside each end: a clip may lose 10 ms of its own sound, never gain any from
    outside. Metadata and chapters are dropped, and an empty result (a clip after the end) is an error.
    ffmpeg may read only local files, and only as a recording format (never, say, a playlist)."""
    audio_trim = f"atrim=start={EDGE_S:.3f}:end={max(EDGE_S, length - EDGE_S):.3f}"
    streams = ["-map", "0:v:0", "-map", "0:a:0?", *VIDEO_CODEC] if kind == "video" else ["-map", "0:a:0", "-vn"]
    return [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-abort_on", "empty_output_stream",
            "-protocol_whitelist", "file", "-format_whitelist", INPUT_FORMATS, "-filter_threads", str(CUT_THREADS),
            "-threads", str(CUT_THREADS), "-ss", f"{start:.3f}", "-i", f"file:{source}", "-t", f"{length:.3f}",
            *streams, "-af", audio_trim, *AUDIO_CODEC, "-threads", str(CUT_THREADS),
            "-map_metadata", "-1", "-map_chapters", "-1", "-f", "webm", f"file:{out}"]


class FfmpegCutter:
    """Cuts with the ffmpeg binary named by DIALO_FFMPEG (a name on PATH or a full path)."""

    def __init__(self, binary: str = "ffmpeg", timeout_s: float = CUT_TIMEOUT_S) -> None:
        self.binary, self.timeout_s = binary, timeout_s

    def available(self) -> bool:
        return shutil.which(self.binary) is not None

    def __call__(self, source: Path, out: Path, start: float, length: float, kind: str,
                 cancelled: Callable[[], bool]) -> None:
        binary = shutil.which(self.binary)
        if binary is None:
            raise ClipFailed("ffmpeg isn't installed on the Dialo server.")
        env = {name: os.environ[name] for name in FFMPEG_ENV if name in os.environ}
        process = subprocess.Popen(cut_command(binary, source, out, start, length, kind), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env)
        _running.add(process)
        try:
            _lower_priority(process.pid)
            errors = self._wait(process, cancelled)
        finally:                              # whatever stopped the wait, ffmpeg never outlives it
            if process.poll() is None:
                process.kill()
                process.communicate()
            _running.discard(process)
        if process.returncode != 0:
            detail = (errors or b"").decode("utf-8", "replace").strip()[-500:]
            log.warning("ffmpeg couldn't cut a clip (exit %s): %s", process.returncode, detail)
            raise ClipFailed("ffmpeg couldn't cut the clip. Check that the clip is inside the recording.")

    def _wait(self, process: subprocess.Popen, cancelled: Callable[[], bool]) -> bytes:
        """ffmpeg's error output once it ends; raises when the link is turned off or time runs out."""
        deadline = time.monotonic() + self.timeout_s
        while True:
            try:
                return process.communicate(timeout=1.0)[1] or b""
            except subprocess.TimeoutExpired:
                if cancelled():
                    raise ClipCancelled(TURNED_OFF) from None
                if time.monotonic() > deadline:
                    raise ClipFailed("Cutting the clip took too long.") from None


class _Running:
    """The ffmpeg processes cutting right now, killed if Dialo exits mid-cut (the cut resumes at the next start)."""

    def __init__(self) -> None:
        self._processes: set[subprocess.Popen] = set()
        self._lock = threading.Lock()
        atexit.register(self.kill_all)

    def add(self, process: subprocess.Popen) -> None:
        with self._lock:
            self._processes.add(process)

    def discard(self, process: subprocess.Popen) -> None:
        with self._lock:
            self._processes.discard(process)

    def kill_all(self) -> None:
        with self._lock:
            running = list(self._processes)
        for process in running:
            if process.poll() is None:
                process.kill()


_running = _Running()


def _lower_priority(pid: int) -> None:
    if hasattr(os, "setpriority"):            # Linux and macOS; Windows keeps the normal priority
        try:
            os.setpriority(os.PRIO_PROCESS, pid, CUT_NICENESS)
        except OSError:
            pass


class ClipService:
    """Cuts clip links' recordings in the background, a few at a time, and finds the finished files."""

    def __init__(self, store: ShareStore, engine_for: Callable[[int], object | None], cutter: Cutter, *,
                 executor=None, free_bytes: Callable[[Path], int] | None = None,
                 background_sweep: bool = True) -> None:
        self.store, self.engine_for, self.cutter = store, engine_for, cutter
        self._executor = executor if executor is not None else _Workers(CUTS_AT_ONCE)
        self._free = free_bytes or (lambda path: shutil.disk_usage(path).free)
        self._background_sweep = background_sweep
        self._lock = threading.Lock()
        self._outstanding, self._per_person, self._cutting = 0, {}, frozenset()
        if store.clips_dir.is_dir():          # leftovers of an earlier run: work files, clips of ended links
            self.sweep()
            _watch(self)

    @classmethod
    def for_app(cls, store: ShareStore, accounts, settings) -> "ClipService":
        return cls(store, accounts.engine_for_account, FfmpegCutter(settings.ffmpeg_bin))

    # ---- taking a slot when a link is created -----------------------------------------------------
    @contextmanager
    def reserved(self, wanted: bool, person: int) -> Iterator[Callable[[Link], None]]:
        """When `wanted`, a slot for one cut asked for by `person` (a Dialo user id): yields start(link).
        Raises ShareError, in words for the person, when no cut can be taken on now. A slot that isn't
        started is given back."""
        if not wanted:
            yield lambda _link: None
            return
        self._reserve(person)
        handed_over: list[int] = []

        def start(link: Link) -> None:
            handed_over.append(link.id)       # from here _submit owns the slot, even if it fails
            self._submit(link, person)

        try:
            yield start
        finally:
            if not handed_over:
                self._release(person)

    def _reserve(self, person: int) -> None:
        if not self.cutter.available():
            raise ShareError(NO_FFMPEG)
        if self._free(self._disk()) < MIN_FREE_BYTES:
            raise ShareError(LOW_DISK)
        if self._stored_bytes() >= MAX_CLIPS_BYTES:
            raise ShareError(STORE_FULL)
        with self._lock:
            if self._outstanding >= CUTS_AT_ONCE + CUTS_WAITING:
                raise ShareError(BUSY)
            if self._per_person.get(person, 0) >= CUTS_PER_PERSON:
                raise ShareError(YOURS_BUSY)
            self._take(person)

    def _take(self, person: int) -> None:     # with self._lock held
        self._outstanding += 1
        self._per_person = {**self._per_person, person: self._per_person.get(person, 0) + 1}

    def _release(self, person: int) -> None:
        with self._lock:
            self._outstanding -= 1
            left = self._per_person.get(person, 1) - 1
            self._per_person = {k: v for k, v in {**self._per_person, person: left}.items() if v > 0}

    def _submit(self, link: Link, person: int) -> None:
        with self._lock:
            duplicate = link.id in self._cutting
            if not duplicate:
                self._cutting = self._cutting | {link.id}
        if duplicate:
            self._release(person)
            return
        try:
            _watch(self)
            self._executor.submit(self._run, link.id, person)
        except Exception:
            with self._lock:
                self._cutting = self._cutting - {link.id}
            self._release(person)
            self._fail(link.id, "The clip couldn't be queued.")
            raise

    def resume(self) -> None:
        """Cut again the clips a restart interrupted (their work files were swept at start). They were
        accepted before, so they queue even past the limits."""
        for link in self.store.preparing_clips():
            if link.status(_now()) != "active":
                self.store.set_clip(link.id, "failed", error=TURNED_OFF, now=_now())
                continue
            with self._lock:
                self._take(link.created_by)
            self._submit(link, link.created_by)

    # ---- the cut ------------------------------------------------------------------------------------
    def _run(self, link_id: int, person: int) -> None:
        tag = secrets.token_hex(6)
        source = self.store.clips_dir / f"{link_id}.{tag}.source"
        part = self.store.clips_dir / f"{link_id}.{tag}.part"
        try:
            self._cut(link_id, source, part)
        except ClipFailed as error:
            if not isinstance(error, ClipCancelled):
                log.warning("Clip for share link %s wasn't cut: %s", link_id, error)
            self._fail(link_id, str(error))
        except Exception:                     # the worker must survive anything; the owner sees a plain reason
            log.exception("Clip for share link %s wasn't cut", link_id)
            self._fail(link_id, "The clip couldn't be cut.")
        finally:
            for path in (source, part):
                _remove(path)
            with self._lock:
                self._cutting = self._cutting - {link_id}
            self._release(person)

    def _cut(self, link_id: int, source: Path, part: Path) -> None:
        link = self._live(link_id)
        engine = self.engine_for(link.owner_id)
        if engine is None:
            raise ClipFailed("The account that recorded this meeting can't be reached.")
        try:
            found = engine.recording_for(link.meeting_id)
            if not found:
                raise ClipFailed("This meeting has no recording to cut.")
            self.store.clips_dir.mkdir(parents=True, exist_ok=True)
            self._download(engine, found, source, link_id)
        except EngineError as error:
            raise ClipFailed("The meeting engine couldn't send the recording.") from error
        kind = "video" if found.get("kind") == "video" else "audio"
        self.cutter(source, part, float(link.clip_start), round(link.clip_end - link.clip_start, 3), kind,
                    cancelled=lambda: not self._wanted(link_id))
        _remove(source)                       # the whole recording stays only as long as the cut needs it
        if not part.is_file() or part.stat().st_size == 0:
            raise ClipFailed("ffmpeg produced no clip.")
        self._live(link_id)
        final = self.store.clip_path(link_id)
        os.replace(part, final)
        if not self._wanted(link_id) or not self.store.set_clip(link_id, "ready", kind=kind, now=_now()):
            _remove(final)                    # turned off, or its recording deleted, while it was being published
            raise ClipCancelled(TURNED_OFF)

    def _download(self, engine, found: dict, source: Path, link_id: int) -> None:
        status, headers, body = engine.media(found["id"], found["media_id"], None)
        try:
            self._save(status, headers, body, source, link_id)
        finally:
            _close_stream(body)

    def _save(self, status: int, headers: dict, body, source: Path, link_id: int) -> None:
        if status != 200:
            raise ClipFailed(f"The meeting engine didn't send the recording ({status}).")
        size = _content_length(headers)
        if size > MAX_SOURCE_BYTES:
            raise ClipFailed("The recording is too large to cut a clip from.")
        self._room_for(size)
        written, checked = 0, 0
        with source.open("wb") as file:
            for chunk in body:
                file.write(chunk)
                written += len(chunk)
                if written > MAX_SOURCE_BYTES:
                    raise ClipFailed("The recording is too large to cut a clip from.")
                if written - checked >= CHECK_EVERY_BYTES:
                    checked = written
                    self._live(link_id)
                    self._room_for(0)

    def _fail(self, link_id: int, reason: str) -> None:
        link = self.store.link_by_id(link_id)
        if link is not None and link.clip_state == "preparing":     # never overwrite a clip that is ready
            self.store.set_clip(link_id, "failed", error=reason, now=_now())

    def _room_for(self, size: int) -> None:
        if self._free(self._disk()) - size < MIN_FREE_BYTES:
            raise ClipFailed("There wasn't enough disk space to cut the clip.")

    def _wanted(self, link_id: int) -> bool:
        link = self.store.link_by_id(link_id)
        return link is not None and link.status(_now()) == "active" and link.clip_state == "preparing"

    def _live(self, link_id: int) -> Link:
        link = self.store.link_by_id(link_id)
        if link is None or link.status(_now()) != "active" or link.clip_state != "preparing":
            raise ClipCancelled(TURNED_OFF)
        return link

    def _disk(self) -> Path:
        folder = self.store.clips_dir
        return folder if folder.is_dir() else folder.parent

    def _stored_bytes(self) -> int:
        folder = self.store.clips_dir
        if not folder.is_dir():
            return 0
        total = 0
        for path in folder.iterdir():
            try:
                total += path.stat().st_size
            except OSError:                   # removed while counting
                continue
        return total

    # ---- what the public route serves, and the sweep ------------------------------------------------
    def ready_file(self, link: Link) -> Path | None:
        """This clip link's own cut, when it is ready and still on disk. Never anything else."""
        if not link.clip_ready:
            return None
        path = self.store.clip_path(link.id)
        return path if path.is_file() else None

    def state(self, link: Link) -> str:
        """preparing, ready or failed, as the public page and its poller see it."""
        if link.clip_state == "preparing":
            return "preparing"
        return "ready" if self.ready_file(link) is not None else "failed"

    def sweep(self, now: datetime | None = None, *, ask_engine: bool = False) -> None:
        """Delete the clip files that may not stay: finished clips of links that ended (expired, turned off,
        forgotten) or never existed, and work files no cut here is using. With `ask_engine`, first turn off
        the links whose meeting the engine no longer has (deleted outside Dialo)."""
        folder = self.store.clips_dir
        if not folder.is_dir():
            return
        now = now or _now()
        if ask_engine:
            self._end_links_of_gone_meetings(now)
        keep = self.store.kept_clips(now)
        files = [path for path in folder.iterdir() if path.is_file()]
        with self._lock:                      # after listing: a cut that starts later isn't in the list
            busy = self._cutting
        for path in files:
            head, _, rest = path.name.partition(".")
            link_id = int(head) if head.isdigit() else None
            if link_id not in (keep if rest == "webm" else busy):
                _remove(path)

    def _end_links_of_gone_meetings(self, now: datetime) -> None:
        links = [link for link in map(self.store.link_by_id, sorted(self.store.kept_clips(now))) if link is not None]
        gone: set[int] = set()
        for meeting_id, owner_id in sorted({(link.meeting_id, link.owner_id) for link in links}):
            engine = self.engine_for(owner_id)
            if engine is None:                # the owner can't be asked now; the link can't be opened either
                continue
            try:
                engine.meeting(meeting_id)
            except EngineError as error:
                if error.refused:
                    gone.add(meeting_id)
        for link in links:
            if link.meeting_id in gone:
                self.store.revoke_link(link.id, meeting_id=link.meeting_id, now=now)


class _Workers:
    """A few daemon threads taking cuts off a queue. Daemon, so stopping Dialo never waits for a cut: an
    interrupted one is still "preparing", and resume() cuts it again at the next start."""

    def __init__(self, count: int) -> None:
        self._count, self._queue, self._threads = count, queue.SimpleQueue(), []
        self._lock = threading.Lock()

    def submit(self, fn: Callable, *args) -> None:
        with self._lock:
            while len(self._threads) < self._count:
                thread = threading.Thread(target=self._work, daemon=True, name=f"dialo-clip-{len(self._threads)}")
                self._threads.append(thread)
                thread.start()
        self._queue.put((fn, args))

    def _work(self) -> None:
        while True:
            fn, args = self._queue.get()
            try:
                fn(*args)
            except Exception:                 # a worker outlives any one cut
                log.exception("A clip cut failed unexpectedly")


# ---- one background sweeper per process, for every clip service in it ---------------------------------
_watched: "weakref.WeakSet[ClipService]" = weakref.WeakSet()
_sweeper: list[threading.Thread] = []
_sweeper_lock = threading.Lock()


def _watch(service: ClipService) -> None:
    if not service._background_sweep:
        return
    with _sweeper_lock:
        _watched.add(service)
        if not _sweeper:
            thread = threading.Thread(target=_sweep_forever, daemon=True, name="dialo-clip-sweeper")
            _sweeper.append(thread)
            thread.start()


def _sweep_forever() -> None:
    while True:
        time.sleep(SWEEP_EVERY_S)
        with _sweeper_lock:
            services = list(_watched)
        for service in services:
            try:
                service.sweep(ask_engine=True)
            except Exception:                 # keep sweeping the others, and next time
                log.exception("Sweeping clip files failed")


def _close_stream(body) -> None:
    """Close the engine's media stream. A generator that never started ignores close(), which would leave
    its HTTP response open, so it is started first (reading at most one chunk)."""
    try:
        if inspect.isgenerator(body) and inspect.getgeneratorstate(body) == inspect.GEN_CREATED:
            next(body, None)
    except Exception:                         # the stream is being dropped anyway
        pass
    finally:
        closing = getattr(body, "close", None)
        if closing is not None:
            closing()


def _content_length(headers: dict) -> int:
    value = next((v for k, v in headers.items() if k.lower() == "content-length"), "0")
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _remove(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as error:                  # Windows keeps a file that is still open: the sweep retries
        log.warning("Couldn't delete clip work file %s yet: %s", path.name, error)


def _now() -> datetime:
    return datetime.now(timezone.utc)
