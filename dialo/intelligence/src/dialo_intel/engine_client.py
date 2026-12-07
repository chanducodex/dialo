"""Read meetings and transcripts from the Dialo meeting engine API, and Teams captions from bot containers."""
from __future__ import annotations

import re
import subprocess
import tempfile
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import quote

import httpx

from dialo_intel.captions import collapse_captions, parse_jsonl
from dialo_intel.models import Line, MeetingRef

Runner = Callable[..., subprocess.CompletedProcess]
log = logging.getLogger("dialo.engine")


class EngineError(RuntimeError):
    pass


def _parse_time(value) -> datetime | None:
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
                      started_at=_parse_time(row.get("start_time")), ended_at=_parse_time(row.get("end_time")))


class EngineClient:
    def __init__(self, base_url: str, api_key: str, client: httpx.Client | None = None) -> None:
        self._client = client or httpx.Client(base_url=base_url, timeout=30, headers={"X-API-Key": api_key})

    def _get(self, path: str) -> dict | list:
        try:
            response = self._client.get(path)
        except httpx.HTTPError as error:
            raise EngineError(f"Cannot reach the Dialo meeting engine ({error.__class__.__name__}). Is the stack up?") from error
        if response.status_code >= 400:
            log.warning("GET %s -> %s: %s", path, response.status_code, response.text[:300])
            raise EngineError(f"The Dialo meeting engine answered {response.status_code} for {path.split('?')[0]}.")
        try:
            return response.json()
        except ValueError as error:
            raise EngineError("The Dialo meeting engine returned something that isn't JSON.") from error

    def meetings(self, limit: int = 50) -> list[dict]:
        payload = self._get(f"/meetings?limit={limit}")
        rows = payload.get("meetings", payload) if isinstance(payload, dict) else payload
        return list(rows or [])

    def meeting(self, meeting_id: int) -> dict:
        return dict(self._get(f"/meetings/{meeting_id}"))

    def segments(self, meeting_id: int) -> list[dict]:
        payload = self._get(f"/transcripts/by-id/{meeting_id}")
        return list(payload.get("segments", []) if isinstance(payload, dict) else [])

    def send_bot(self, meeting_url: str, bot_name: str) -> dict:
        try:
            response = self._client.post("/bots", json={"meeting_url": meeting_url, "bot_name": bot_name,
                                                        "language": "en"})
        except httpx.HTTPError as error:
            raise EngineError("Cannot reach the Dialo meeting engine. Is the stack up?") from error
        if response.status_code >= 400:
            # the body can echo the meeting link and passcode: log it, don't show it
            log.warning("POST /bots -> %s: %s", response.status_code, response.text[:300])
            reason = {409: "a Dialo bot is already in that meeting", 403: "the bot limit was reached",
                      422: "Dialo could not read that meeting link"}.get(response.status_code, "see the Dialo log")
            raise EngineError(f"The bot could not be sent ({response.status_code}: {reason}).")
        return response.json()

    def stop_bot(self, platform: str, native_id: str) -> None:
        try:
            response = self._client.delete(f"/bots/{platform}/{quote(native_id, safe='')}")
        except httpx.HTTPError as error:
            raise EngineError("Cannot reach the Dialo meeting engine. Is the stack up?") from error
        if response.status_code >= 400:
            raise EngineError(f"The bot could not be stopped ({response.status_code}).")


    def recording_for(self, meeting_id: int) -> dict | None:
        """The meeting's audio recording: {id, media_id, format}, or None."""
        payload = self._get("/recordings")
        rows = payload.get("recordings", payload) if isinstance(payload, dict) else payload
        for row in rows or []:
            media = (row.get("media_files") or [None])[0]
            if row.get("meeting_id") == meeting_id and media:
                return {"id": int(row["id"]), "media_id": int(media["id"]), "format": media.get("format") or "webm"}
        return None

    def media(self, recording_id: int, media_id: int, byte_range: str | None = None):
        """Stream a recording's bytes (Range-capable): (status, headers, byte iterator)."""
        headers = {"Range": byte_range} if byte_range else {}
        request = self._client.build_request("GET", f"/recordings/{int(recording_id)}/media/{int(media_id)}/raw",
                                             headers=headers)
        try:
            response = self._client.send(request, stream=True)
        except httpx.HTTPError as error:
            raise EngineError("Cannot reach the Dialo meeting engine.") from error
        keep = {k: v for k, v in response.headers.items()
                if k.lower() in {"content-type", "content-length", "content-range", "accept-ranges"}}

        def body():
            try:
                yield from response.iter_bytes()
            finally:
                response.close()

        return response.status_code, keep, body()


class CaptionsSource:
    """Copy the captions tape out of a meeting's bot container (running or exited)."""

    def __init__(self, docker_bin: str = "docker", runner: Runner = subprocess.run) -> None:
        self.docker_bin, self.runner = docker_bin, runner

    def _docker(self, *args: str) -> subprocess.CompletedProcess:
        try:
            return self.runner([self.docker_bin, *args], capture_output=True, text=True, encoding="utf-8",
                               timeout=60)
        except (OSError, subprocess.SubprocessError) as error:
            # no Docker, or Docker hung: captions are a bonus source, so carry on without them
            log.warning("docker %s failed: %s", args[0], error)
            return subprocess.CompletedProcess(args, 1, "", str(error))

    def container_for(self, meeting_id: int) -> str | None:
        proc = self._docker("ps", "-a", "--filter", f"name=^engine-mtg-{int(meeting_id)}-", "--format", "{{.Names}}")
        names = [n for n in (proc.stdout or "").split() if re.fullmatch(rf"engine-mtg-{int(meeting_id)}-[\w-]+", n)]
        return names[0] if proc.returncode == 0 and names else None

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
