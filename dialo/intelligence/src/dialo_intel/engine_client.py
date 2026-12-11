"""Read meetings and transcripts from the Dialo meeting engine API, and Teams captions from bot containers."""
from __future__ import annotations

import re
import subprocess
import tempfile
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import quote, urlencode

import httpx

from dialo_intel import error_text
from dialo_intel.captions import collapse_captions, parse_jsonl
from dialo_intel.log_redact import endpoint
from dialo_intel.models import Line, MeetingRef
from dialo_intel.segment_time import first_clock_time, in_meeting_time

Runner = Callable[..., subprocess.CompletedProcess]
log = logging.getLogger("dialo.engine")
SEARCH_QUERY_CAP = 200                   # the engine's own limit on a search query
# A notetaker in one of these is still on its way, in the meeting, or getting help there: the meeting is live.
# The one list every part of Dialo uses (the engine treats needs_help as live, before and after active).
LIVE_STATUSES = frozenset({"requested", "joining", "awaiting_admission", "active", "needs_help",
                           "needs_human_help", "stopping"})
CALENDAR_ID = re.compile(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}")   # a UUID


class EngineError(RuntimeError):
    """A failed engine call. The message is for people (error_text); `detail` is the technical account for the log.
    `status` is the HTTP status, or None when the engine couldn't be reached."""

    def __init__(self, message: str, status: int | None = None, detail: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.detail = detail or message

    @property
    def refused(self) -> bool:
        """The engine answered that this key may not do or see that (as opposed to being down)."""
        return self.status in (401, 403, 404)


def parse_time(value) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    # The engine stores UTC without saying so: make that explicit instead of letting it read as local time
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def meeting_ref(row: dict) -> MeetingRef:
    data = row.get("data") or {}
    return MeetingRef(platform=row.get("platform") or "", native_id=str(row.get("native_meeting_id") or ""),
                      title=data.get("title") or row.get("title") or None, meeting_id=row.get("id"),
                      owner_id=row.get("user_id"),
                      started_at=parse_time(row.get("start_time")), ended_at=parse_time(row.get("end_time")))


PLATFORM_NAMES = {"google_meet": "Google Meet", "teams": "Teams", "zoom": "Zoom", "jitsi": "Jitsi"}


def platform_name(platform: str | None) -> str:
    """How a meeting platform is written for people: the engine's "google_meet" is "Google Meet"."""
    if not platform:
        return ""
    return PLATFORM_NAMES.get(platform, platform.replace("_", " ").capitalize())


class MediaStream:
    """A recording's bytes from the engine. Whoever streams it calls close() when done, read or not, which hands the
    connection back. Never close it from a garbage-collection hook: those can run in a thread that already holds the
    HTTP connection pool's lock, and then every later request on that account hangs."""

    def __init__(self, response: httpx.Response) -> None:
        self._response = response

    def __iter__(self):
        return self._response.iter_bytes()

    def close(self) -> None:
        self._response.close()


class EngineClient:
    def __init__(self, base_url: str, api_key: str, client: httpx.Client | None = None) -> None:
        self._client = client or httpx.Client(base_url=base_url, timeout=30, headers={"X-API-Key": api_key})

    def close(self) -> None:
        self._client.close()

    def live_feed(self) -> tuple[str, str]:
        """The engine's real-time feed (its /ws socket) and the key to open it with. The key stays on the server:
        Dialo opens the socket itself and relays only what the page needs."""
        base = str(self._client.base_url).rstrip("/")
        scheme, _, rest = base.partition("://")
        return f"{'wss' if scheme == 'https' else 'ws'}://{rest}/ws", self._client.headers.get("X-API-Key", "")

    def _get(self, path: str, timeout: float | None = None) -> dict | list:
        try:
            # a caller in a hurry (the colleague check) may cap this one call; otherwise the client's own timeout
            response = self._client.get(path, **({"timeout": timeout} if timeout is not None else {}))
        except httpx.HTTPError as error:
            raise EngineError(error_text.ENGINE_DOWN,
                              detail=f"GET {endpoint(path)}: {error.__class__.__name__}") from error
        if response.status_code >= 400:
            # the endpoint and status only: queries carry search words, bodies can echo links and passcodes
            log.warning("GET %s -> %s", endpoint(path), response.status_code)
            raise EngineError(error_text.engine_status(response.status_code), response.status_code,
                              detail=f"GET {endpoint(path)} -> {response.status_code}")
        try:
            return response.json()
        except ValueError as error:
            raise EngineError(error_text.ENGINE_TROUBLE, detail=f"GET {endpoint(path)}: not JSON") from error

    def meetings(self, limit: int = 50, offset: int = 0) -> list[dict]:
        """One page of this account's meetings, newest first: `limit` rows (the engine sends at most 100) after
        skipping `offset`."""
        payload = self._get(f"/meetings?limit={int(limit)}" + (f"&offset={int(offset)}" if offset else ""))
        rows = payload.get("meetings", payload) if isinstance(payload, dict) else payload
        return list(rows or [])

    def meeting(self, meeting_id: int) -> dict:
        return dict(self._get(f"/meetings/{meeting_id}"))

    def planned_meetings(self, limit: int = 100, max_pages: int = 5) -> list[dict]:
        """Calendar meetings that haven't started: the engine sends a notetaker to each armed one.
        The engine returns at most 100 rows a call, so keep reading while pages come back full."""
        rows: list[dict] = []
        for page in range(max(1, max_pages)):
            payload = self._get(f"/meetings?status=scheduled&limit={int(limit)}&offset={page * int(limit)}")
            found = payload.get("meetings", payload) if isinstance(payload, dict) else payload
            batch = list(found or [])
            rows += batch
            if len(batch) < int(limit):
                break
        return rows

    def set_auto_join(self, meeting_id: int, on: bool) -> dict:
        """Arm (or disarm) one planned meeting. The engine marks it as set by hand, so calendar sync keeps it."""
        return self._send("PATCH", f"/meetings/{int(meeting_id)}", {"auto_join": bool(on)})

    def segments(self, meeting_id: int) -> list[dict]:
        """The meeting's transcript segments, timed in seconds from the meeting's start (the live pipeline stores
        clock time: see segment_time)."""
        payload = self._get(f"/transcripts/by-id/{meeting_id}")
        raw = list(payload.get("segments", []) if isinstance(payload, dict) else [])
        if first_clock_time(raw) is None:
            return raw
        return in_meeting_time(raw, self.meeting_start(meeting_id))

    def meeting_start(self, meeting_id: int) -> float | None:
        """When the meeting started, in epoch seconds; None when the engine can't say."""
        try:
            started = parse_time(self.meeting(meeting_id).get("start_time"))
        except EngineError:
            log.warning("start time of meeting %s unavailable; timing its transcript from the first line", meeting_id)
            return None
        return started.timestamp() if started else None

    def send_bot(self, meeting_url: str, bot_name: str, language: str | None = "en",
                 passcode: str | None = None) -> dict:
        """Send the notetaker. No language means the engine detects it; a passcode is for Zoom/Teams links without one."""
        body = {"meeting_url": meeting_url, "bot_name": bot_name,
                **({"language": language} if language else {}), **({"passcode": passcode} if passcode else {})}
        try:
            response = self._client.post("/bots", json=body)
        except httpx.HTTPError as error:
            raise EngineError(error_text.ENGINE_DOWN, detail=f"POST /bots: {error.__class__.__name__}") from error
        if response.status_code >= 400:
            # the body can echo the meeting link and passcode: the status only
            log.warning("POST /bots -> %s", response.status_code)
            raise EngineError(error_text.send_refused(response.status_code), response.status_code,
                              detail=f"POST /bots -> {response.status_code}")
        return response.json()

    def stop_bot(self, platform: str, native_id: str) -> None:
        try:
            response = self._client.delete(f"/bots/{platform}/{quote(native_id, safe='')}")
        except httpx.HTTPError as error:
            raise EngineError(error_text.ENGINE_DOWN, detail=f"DELETE /bots: {error.__class__.__name__}") from error
        if response.status_code >= 400:
            log.warning("DELETE /bots -> %s", response.status_code)
            raise EngineError(error_text.stop_refused(response.status_code), response.status_code,
                              detail=f"DELETE /bots -> {response.status_code}")

    # ---- the signed-in person's account and calendar -----------------------------------------
    def _send(self, method: str, path: str, body: dict | None = None) -> dict:
        try:
            response = self._client.request(method, path, json=body)
        except httpx.HTTPError as error:
            raise EngineError(error_text.ENGINE_DOWN,
                              detail=f"{method} {endpoint(path)}: {error.__class__.__name__}") from error
        if response.status_code >= 400:
            # calendar bodies can echo the secret feed link: log the status only
            log.warning("%s %s -> %s", method, endpoint(path), response.status_code)
            raise EngineError(error_text.engine_status(response.status_code), response.status_code,
                              detail=f"{method} {endpoint(path)} -> {response.status_code}")
        try:
            return dict(response.json()) if response.content else {}
        except ValueError as error:
            raise EngineError(error_text.ENGINE_TROUBLE, detail=f"{method} {endpoint(path)}: not JSON") from error

    def me(self) -> dict:
        """The engine account behind this key: {user_id, email, scopes}."""
        return dict(self._get("/auth/me"))

    def calendar(self) -> dict:
        """{ics_url_set, ics_url_masked, auto_join, bot_name}; the feed link itself is never returned."""
        return dict(self._get("/user/calendar"))

    def set_calendar(self, *, ics_url: str | None = None, auto_join: bool | None = None,
                     bot_name: str | None = None) -> dict:
        """Connect (ics_url), disconnect (ics_url=""), or change auto-join / the notetaker's name."""
        body = {k: v for k, v in (("ics_url", ics_url), ("auto_join", auto_join), ("bot_name", bot_name))
                if v is not None}
        return self._send("PUT", "/user/calendar", body)

    def calendar_sync(self) -> dict:
        """Read the calendar feed now: {last_sync, last_error, counts}."""
        return self._send("POST", "/user/calendar/sync")

    def calendar_status(self) -> dict:
        return self._send("GET", "/user/calendar/sync")

    # ---- meeting housekeeping ------------------------------------------------------------------
    @staticmethod
    def _native_path(platform: str, native_id: str) -> str:
        return f"/meetings/{quote(platform, safe='')}/{quote(native_id, safe='')}"

    def rename(self, meeting_id: int, title: str) -> dict:
        """Set this meeting's title (an annotation: allowed in any state, never touches the bot). By id,
        because every occurrence of a recurring meeting shares one link."""
        return self._send("POST", f"/meetings/{int(meeting_id)}/annotate", {"title": title})

    def delete_meeting(self, meeting_id: int) -> dict:
        """Delete this meeting with its transcript and recording. Permanent; refused while it's live."""
        return self._send("DELETE", f"/meetings/{int(meeting_id)}")

    def running_bots(self, timeout: float | None = None) -> list[dict]:
        """This account's notetakers in meetings now: the engine's meeting rows (`id`, `platform`, ...)."""
        payload = self._get("/bots/status", timeout=timeout)
        return list(payload.get("running_bots") or []) if isinstance(payload, dict) else []

    # ---- webhooks (the person's own) -----------------------------------------------------------
    def webhook(self) -> dict:
        return dict(self._get("/user/webhook"))

    def set_webhook(self, url: str, secret: str | None = None) -> dict:
        return self._send("PUT", "/user/webhook", {"webhook_url": url, **({"webhook_secret": secret} if secret else {})})

    def webhook_deliveries(self, limit: int = 20) -> list[dict]:
        payload = self._get(f"/user/webhook/deliveries?limit={int(limit)}")
        return list(payload.get("deliveries") or []) if isinstance(payload, dict) else []

    def recording_for(self, meeting_id: int) -> dict | None:
        """The meeting's recording: {id, media_id, format, kind}, or None.

        The video (the meeting as the notetaker saw it, with the sound) is used only once its upload has
        finished; until then, or if that can't be checked, the audio is. The bot uploads the video after
        the meeting, so an unfinished one is a partial file."""
        payload = self._get(f"/recordings?meeting_id={int(meeting_id)}")
        rows = payload.get("recordings", payload) if isinstance(payload, dict) else payload
        for row in rows or []:
            if row.get("meeting_id") != meeting_id:
                continue
            files = [m for m in row.get("media_files") or [] if isinstance(m, dict) and m.get("id") is not None]
            video = next((m for m in files if m.get("type") == "video"), None)
            audio = next((m for m in files if m.get("type") != "video"), None)
            media = video if video and self._finished(int(row["id"]), video["id"]) else audio
            if media:
                return {"id": int(row["id"]), "media_id": int(media["id"]), "format": media.get("format") or "webm",
                        "kind": "video" if media is video else "audio"}
        return None

    def recording_ids(self, meeting_id: int) -> list[int]:
        """The ids of every recording of this meeting (the retention run deletes them one by one)."""
        payload = self._get(f"/recordings?meeting_id={int(meeting_id)}")
        rows = payload.get("recordings", payload) if isinstance(payload, dict) else payload
        return [int(r["id"]) for r in rows or [] if isinstance(r, dict) and r.get("meeting_id") == meeting_id
                and r.get("id") is not None]

    def delete_recording(self, recording_id: int) -> dict:
        """Delete one recording's files and its record (the meeting and its transcript stay). The engine refuses
        (409) while the meeting is still going, and answers 404 for a recording that isn't there."""
        return self._send("DELETE", f"/recordings/{int(recording_id)}")

    def _finished(self, recording_id: int, media_id) -> bool:
        """Whether this media file's upload finished. Only a recording's detail says so (the list leaves
        upload bookkeeping out)."""
        try:
            detail = self._get(f"/recordings/{int(recording_id)}")
        except EngineError:
            return False
        files = detail.get("media_files") if isinstance(detail, dict) else None
        return any(isinstance(m, dict) and str(m.get("id")) == str(media_id) and m.get("is_final") is True
                   for m in files or [])

    def media(self, recording_id: int, media_id: int, byte_range: str | None = None):
        """Stream a recording's bytes (Range-capable): (status, headers, byte iterator)."""
        headers = {"Range": byte_range} if byte_range else {}
        request = self._client.build_request("GET", f"/recordings/{int(recording_id)}/media/{int(media_id)}/raw",
                                             headers=headers)
        try:
            response = self._client.send(request, stream=True)
        except httpx.HTTPError as error:
            raise EngineError(error_text.ENGINE_DOWN, detail=f"GET recording media: {error.__class__.__name__}") from error
        keep = {k: v for k, v in response.headers.items()
                if k.lower() in {"content-type", "content-length", "content-range", "accept-ranges"}}

        return response.status_code, keep, MediaStream(response)

    # ---- settings pages ----------------------------------------------------------------------
    def save_webhook(self, url: str, *, secret: str | None = None, events: dict[str, bool] | None = None) -> dict:
        """Set the webhook link, and when given a new signing secret and which events are sent.
        The engine keeps the current secret and events when they're left out."""
        body = {"webhook_url": url, **({"webhook_secret": secret} if secret else {}),
                **({"webhook_events": dict(events)} if events is not None else {})}
        return self._send("PUT", "/user/webhook", body)

    def transcription(self) -> dict:
        """This account's transcription override: {url, token_set}. The token itself is never kept."""
        payload = self._get("/user/transcription")
        return {"url": payload.get("url"), "token_set": bool(payload.get("token_set"))} if isinstance(payload, dict) else {}

    # ---- meeting extras: transcript search, meeting chat, meetings planned by hand -------------
    def search_transcripts(self, query: str, limit: int = 20, meeting_id: int | None = None) -> list[dict]:
        """Full-text search over THIS account's transcripts (the engine never searches anyone else's).
        Each hit: {meeting_db_id, platform, native_meeting_id, start, end, speaker, text, snippet, rank}."""
        params = {"q": query[:SEARCH_QUERY_CAP], "limit": max(1, min(int(limit), 100)),
                  **({"meeting_id": int(meeting_id)} if meeting_id is not None else {})}
        payload = self._get("/transcripts/search?" + urlencode(params))
        return list(payload.get("hits") or []) if isinstance(payload, dict) else []

    def meeting_chat(self, platform: str, native_id: str) -> list[dict]:
        """Messages typed into the meeting chat: [{sender, text, timestamp, is_from_bot}]."""
        payload = self._get(f"/bots/{quote(platform, safe='')}/{quote(native_id, safe='')}/chat")
        return list(payload.get("messages") or []) if isinstance(payload, dict) else []

    def plan_meeting(self, *, title: str, scheduled_at: str, meeting_url: str) -> dict:
        """Plan a meeting by hand: the notetaker joins it when it starts (auto-join on)."""
        return self._send("POST", "/meetings", {"title": title, "scheduled_at": scheduled_at,
                                                "meeting_url": meeting_url, "auto_join": True})

    def update_plan(self, meeting_id: int, *, title: str, scheduled_at: str, meeting_url: str) -> dict:
        """Change a planned meeting (refused by the engine once its notetaker has started)."""
        return self._send("PATCH", f"/meetings/{int(meeting_id)}",
                          {"title": title, "scheduled_at": scheduled_at, "meeting_url": meeting_url})

    # ---- several calendars per person (/user/calendars; the singular calls above edit the first one) ----
    @staticmethod
    def _calendar_path(calendar_id: str, tail: str = "") -> str:
        """A calendar's path. Ids are the engine's UUIDs: anything else could walk the path, so it's refused."""
        if not isinstance(calendar_id, str) or not CALENDAR_ID.fullmatch(calendar_id):
            raise EngineError("That isn't a calendar id Dialo knows.", 404)
        return f"/user/calendars/{quote(calendar_id, safe='')}{tail}"

    def calendars(self) -> list[dict]:
        """This person's calendars: {id, name, ics_url_set, ics_url_masked, auto_join, bot_name, enabled}.
        A feed connected the old (singular) way shows as one calendar named "Calendar"."""
        payload = self._get("/user/calendars")
        rows = payload.get("calendars") if isinstance(payload, dict) else payload
        return [dict(row) for row in rows or [] if isinstance(row, dict) and row.get("id")]

    def add_calendar(self, name: str, ics_url: str, auto_join: bool = True, bot_name: str | None = None) -> dict:
        """Connect another calendar (the engine allows 10; 409 past that). The link is write-only."""
        body = {"name": name, "ics_url": ics_url, "auto_join": bool(auto_join),
                **({"bot_name": bot_name} if bot_name else {})}
        return self._send("POST", "/user/calendars", body)

    def update_calendar(self, calendar_id: str, *, name: str | None = None, ics_url: str | None = None,
                        auto_join: bool | None = None, bot_name: str | None = None,
                        enabled: bool | None = None) -> dict:
        """Change one calendar: only the fields given are sent (enabled False pauses it)."""
        body = {k: v for k, v in (("name", name), ("ics_url", ics_url), ("auto_join", auto_join),
                                  ("bot_name", bot_name), ("enabled", enabled)) if v is not None}
        return self._send("PATCH", self._calendar_path(calendar_id), body)

    def remove_calendar(self, calendar_id: str) -> dict:
        """Disconnect one calendar: the engine forgets its link and retires the meetings only it planned."""
        return self._send("DELETE", self._calendar_path(calendar_id))

    def calendar_sync_one(self, calendar_id: str) -> dict:
        """Read one calendar now: {last_sync, last_error, counts}."""
        return self._send("POST", self._calendar_path(calendar_id, "/sync"))

    def calendar_status_one(self, calendar_id: str) -> dict:
        return self._send("GET", self._calendar_path(calendar_id, "/sync"))


class CaptionsFolder:
    """Teams captions saved as files, one folder per meeting: <root>/<meeting id>/*.captions.jsonl. For a server where
    Dialo has no Docker access: the host copies each bot container's captions tape there (deploy: save-captions)."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def lines(self, meeting_id: int) -> list[Line]:
        folder = self.root / str(int(meeting_id))
        if not folder.is_dir():
            return []
        records = []
        for path in sorted(folder.glob("*.captions.jsonl")):
            if path.is_file() and not path.is_symlink():
                records += parse_jsonl(path.read_text(encoding="utf-8", errors="replace"))
        return collapse_captions(records)


class CaptionsSource:
    """Copy the captions tape out of a meeting's bot container (running or exited)."""

    def __init__(self, docker_bin: str = "docker", prefix: str = "vexa-mtg-", runner: Runner = subprocess.run) -> None:
        if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]*-", prefix):
            raise ValueError("The bot container prefix must look like 'name-mtg-'.")
        self.docker_bin, self.prefix, self.runner = docker_bin, prefix, runner

    def _docker(self, *args: str) -> subprocess.CompletedProcess:
        try:
            return self.runner([self.docker_bin, *args], capture_output=True, text=True, encoding="utf-8",
                               timeout=60)
        except (OSError, subprocess.SubprocessError) as error:
            # no Docker, or Docker hung: captions are a bonus source, so carry on without them
            log.warning("docker %s failed: %s", args[0], error)
            return subprocess.CompletedProcess(args, 1, "", str(error))

    def container_for(self, meeting_id: int) -> str | None:
        """This stack's bot container for the meeting. Several stacks can share one Docker daemon and
        their meeting ids overlap, so the name must start with this stack's prefix, and an ambiguous
        answer is treated as none."""
        mid = int(meeting_id)
        proc = self._docker("ps", "-a", "--filter", f"name=^{self.prefix}{mid}-", "--format", "{{.Names}}")
        pattern = re.compile(rf"{re.escape(self.prefix)}{mid}-[\w-]+")
        names = [n for n in (proc.stdout or "").split() if pattern.fullmatch(n)]
        if proc.returncode != 0 or not names:
            return None
        if len(names) > 1:
            log.warning("meeting %s matches %d bot containers; skipping its captions", mid, len(names))
            return None
        return names[0]

    def lines(self, meeting_id: int) -> list[Line]:
        container = self.container_for(meeting_id)
        if not container:
            return []
        with tempfile.TemporaryDirectory(prefix="dialo-captions-") as tmp:
            proc = self._docker("cp", f"{container}:/tmp/captured-signal/.", tmp)
            if proc.returncode != 0:
                return []
            records = []
            for path in sorted(Path(tmp).glob("*.captions.jsonl")):
                records += parse_jsonl(path.read_text(encoding="utf-8", errors="replace"))
        return collapse_captions(records)
