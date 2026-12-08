"""Meeting link -> (platform, native meeting id), exactly as the meeting engine reads it.

Ported from the engine's own parser (core/meetings/services/meeting-api/src/meeting_api/collector/meeting_link.py,
Apache-2.0), so the ids Dialo computes match the ids the engine stores and reports for running notetakers. Pure
string logic: hosts are compared exactly (never by substring), and the Teams thread pattern is bounded so a long
crafted link can't make the scan slow.

Id formats: google_meet "abc-defg-hij"; zoom 9-11 digits; teams the "19:meeting_...@thread.v2" thread id or the
"/meet/<id>" short-link segment; jitsi the room (room@host away from meet.jit.si)."""
from __future__ import annotations

import re
from urllib.parse import parse_qs, unquote, urlparse

_GMEET_ID = re.compile(r"^[a-z]{3}-[a-z]{4}-[a-z]{3}$")
_ZOOM_ID = re.compile(r"\d{9,11}")
_TEAMS_THREAD = re.compile(r"19:meeting_[^@%\s/]{1,256}@thread\.v2", re.IGNORECASE)
_TEAMS_SHORT = re.compile(r"/meet/([^/?#]+)", re.IGNORECASE)
_JITSI_ROOM = re.compile(r"^[^/?#\s]+$")
_ZOOM_HOSTED_PATH = re.compile(r"^/(?:meeting|j)/(\d{10,11})/?$", re.IGNORECASE)
MAX_LINK = 2_048


def _host_is(host: str, domain: str) -> bool:
    """The host IS the domain or a dot-separated subdomain of it (never a substring test)."""
    return host == domain or host.endswith("." + domain)


def _has_passcode(query: str) -> bool:
    params = parse_qs(query or "")
    return bool((params.get("password") or [""])[0] or (params.get("pwd") or [""])[0])


def parse_meeting_url(raw: str) -> tuple[str, str] | None:
    """(platform, native_meeting_id) for a pasted meeting link or bare id; None when it isn't one."""
    value = (raw or "").strip()
    if not value or len(value) > MAX_LINK:
        return None
    if _GMEET_ID.match(value.lower()):
        return "google_meet", value.lower()
    parsed = urlparse(value)
    host = (parsed.hostname or "").lower()
    if not host:
        return ("zoom", value) if re.fullmatch(r"\d{9,11}", value) else None
    if _host_is(host, "meet.google.com"):
        code = next((p for p in reversed(parsed.path.split("/")) if p), "").lower()
        return ("google_meet", code) if _GMEET_ID.match(code) else None
    if "zoom" in host:                         # a Zoom front door that says "zoom"; only digits are taken from it
        found = _ZOOM_ID.search(parsed.path) or _ZOOM_ID.search(parsed.query)
        return ("zoom", found.group(0)) if found else None
    if _host_is(host, "teams.microsoft.com") or _host_is(host, "teams.live.com"):
        thread = _TEAMS_THREAD.search(unquote(value))
        if thread:
            return "teams", thread.group(0)
        short = _TEAMS_SHORT.search(parsed.path)
        return ("teams", short.group(1)) if short else None
    if host != "meet.jit.si":                  # Zoom on an organisation's own domain: Zoom's join path + a passcode
        hosted = _ZOOM_HOSTED_PATH.match(parsed.path)
        if hosted and _has_passcode(parsed.query):
            return "zoom", hosted.group(1)
    if host == "meet.jit.si" or "jitsi" in host or "meet" in host.split("."):
        room = parsed.path.strip("/")
        if not room or not _JITSI_ROOM.match(room):
            return None
        return "jitsi", room if host == "meet.jit.si" else f"{room}@{host}"
    return None
