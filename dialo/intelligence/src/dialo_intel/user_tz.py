"""Which time zone a person sees times in: their own.

Every page sets the dialo_tz cookie to the browser's time zone name (static/theme.js), and Dialo saves it on the
person's account, unless they chose a zone on Profile. Pages print times in the chosen zone, else the browser's;
work done without a page (routines, emails, digests) uses the saved zone. Before either is known, the server's own
zone is used: the TZ environment variable when it names a zone, else the machine's clock. Times are stored in UTC; a
time without a zone is UTC.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone, tzinfo
from functools import lru_cache
from urllib.parse import unquote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

TZ_COOKIE = "dialo_tz"
MAX_NAME = 64
ZONE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_+\-]*(/[A-Za-z0-9_+\-]+){0,2}")


@lru_cache(maxsize=256)
def zone_named(name: str) -> tzinfo | None:
    """The zone with this IANA name ("Asia/Kolkata"), or None for anything that isn't one."""
    if not isinstance(name, str) or not name or len(name) > MAX_NAME or not ZONE_NAME.fullmatch(name):
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


def zones_known() -> bool:
    """Whether this machine has the IANA zone list; without it everyone's times are in the server's own zone."""
    return zone_named("UTC") is not None


def server_zone() -> tzinfo:
    """The server's own zone: TZ when it names one, else whatever the machine's clock uses."""
    return zone_named(os.environ.get("TZ", "")) or datetime.now().astimezone().tzinfo or timezone.utc


def browser_zone_name(cookies) -> str | None:
    """The zone name the browser reported in the dialo_tz cookie, when it is a real zone."""
    raw = cookies.get(TZ_COOKIE, "") if hasattr(cookies, "get") else ""
    name = unquote(raw or "")[:MAX_NAME + 1]
    return name if zone_named(name) is not None else None


def person_zone(user, fallback: tzinfo | None = None) -> tzinfo:
    """A person's saved zone (chosen on Profile, or their browser's), else `fallback`, else the server's."""
    return zone_named(getattr(user, "time_zone", "") or "") or fallback or server_zone()


def zone_to_remember(user, cookies) -> str | None:
    """The browser's zone when it should replace the one saved for this person: they haven't chosen one on
    Profile, and it differs from what is saved."""
    if user is None or getattr(user, "time_zone_chosen", False):
        return None
    name = browser_zone_name(cookies or {})
    return name if name and name != getattr(user, "time_zone", "") else None


def request_zone(request) -> tzinfo:
    """The zone for the person behind this request: the one they chose on Profile, else their browser's, else the
    one saved for them, else the server's."""
    user = getattr(getattr(request, "state", None), "user", None)
    if user is not None and getattr(user, "time_zone_chosen", False) and zone_named(user.time_zone):
        return zone_named(user.time_zone)
    cookies = getattr(request, "cookies", None) or {}
    browser = browser_zone_name(cookies)
    return zone_named(browser) if browser else person_zone(user)


def as_datetime(value) -> datetime | None:
    """A stored time (a datetime or an ISO string) as an aware datetime; a time without a zone is UTC."""
    if isinstance(value, datetime):
        when = value
    elif isinstance(value, str) and value.strip():
        try:
            when = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return when if when.tzinfo is not None else when.replace(tzinfo=timezone.utc)


def format_local(value, zone: tzinfo, fmt: str = "%d %b %Y, %H:%M", missing: str = "—") -> str:
    when = as_datetime(value)
    return when.astimezone(zone).strftime(fmt) if when is not None else missing
