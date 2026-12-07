"""My calendar: connect an Outlook (or Google) calendar so the notetaker joins meetings by itself.

The person publishes their calendar as a private ICS link and pastes it here. The engine reads the
feed every few minutes, lists the upcoming online meetings, and sends the notetaker to each one when
it starts (when auto-join is on). The link is a secret: the engine stores it and only ever shows a
masked form back.
"""
from __future__ import annotations

from datetime import datetime, timezone
from urllib.parse import urlparse

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from dialo_intel.accounts import Accounts
from dialo_intel.config import Settings
from dialo_intel.engine_client import EngineError, parse_time, meeting_ref
from dialo_intel.web_common import Pages, go, require

CALENDAR_HOSTS = ("outlook.office365.com", "outlook.office.com", "outlook.live.com", "calendar.google.com")
UPCOMING_STATES = {"scheduled", "idle"}
MAX_ICS_URL = 2000


def clean_ics_url(url: str) -> str | None:
    """The link if it is a plain https calendar feed from Outlook or Google, else None."""
    raw = (url or "").strip()
    if not raw or len(raw) > MAX_ICS_URL or "\\" in raw or any(ch.isspace() for ch in raw):
        return None
    if raw.startswith("webcal://"):
        raw = "https://" + raw[len("webcal://"):]
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or "@" in parsed.netloc or parsed.port is not None or host not in CALENDAR_HOSTS:
        return None
    return raw


def upcoming(rows: list[dict]) -> list[dict]:
    """Calendar meetings the notetaker will join, soonest first."""
    items = []
    for row in rows:
        if (row.get("status") or "").lower() not in UPCOMING_STATES:
            continue
        data = row.get("data") or {}
        items.append({"row": row, "ref": meeting_ref(row), "auto_join": bool(data.get("auto_join", True)),
                      "at": parse_time(data.get("scheduled_at") or row.get("start_time"))})
    return sorted(items, key=lambda i: (i["at"] is None, i["at"] or datetime.min.replace(tzinfo=timezone.utc)))


def calendar_router(accounts: Accounts, settings: Settings, page: Pages) -> APIRouter:
    router = APIRouter(prefix="/calendar")

    def engine(request: Request):
        return accounts.engine_for(require(request, "calendar.own"))

    @router.get("", response_class=HTMLResponse)
    def calendar(request: Request):
        client = engine(request)
        try:
            config = client.calendar()
            if config.get("ics_url_set") and config.get("bot_name") != settings.bot_name:
                config = client.set_calendar(bot_name=settings.bot_name)    # joins as Dialo, always
            status = client.calendar_status() if config.get("ics_url_set") else {}
            rows = client.meetings(limit=100)
        except EngineError as error:
            return page(request, "calendar.html", config={}, status={}, meetings=[], problem=str(error),
                        bot_name=settings.bot_name, hosts=CALENDAR_HOSTS)
        return page(request, "calendar.html", config=config, status=status, meetings=upcoming(rows), problem="",
                    bot_name=settings.bot_name, hosts=CALENDAR_HOSTS)

    @router.post("/connect")
    def connect(request: Request, ics_url: str = Form(""), auto_join: str = Form("")):
        url = clean_ics_url(ics_url)
        if url is None:
            return go("/calendar", error="Paste the ICS link that Outlook (or Google Calendar) gives you "
                                         "when you publish your calendar.")
        client = engine(request)
        try:
            client.set_calendar(ics_url=url, auto_join=auto_join == "on", bot_name=settings.bot_name)
            result = client.calendar_sync()
        except EngineError:
            return go("/calendar", error="Dialo couldn't use that calendar link. Check that it is the ICS link "
                                         "and that the calendar is published.")
        if result.get("last_error"):     # the details are on the page; keep them out of URLs and logs
            return go("/calendar", error="Connected, but the first read of the calendar failed. See below.")
        return go("/calendar", message="Calendar connected. Upcoming online meetings are listed below.")

    @router.post("/auto-join")
    def auto_join(request: Request, auto_join: str = Form("")):
        on = auto_join == "on"
        try:
            engine(request).set_calendar(auto_join=on, bot_name=settings.bot_name)
        except EngineError as error:
            return go("/calendar", error=str(error))
        return go("/calendar", message=f"Auto-join is {'on' if on else 'off'}.")

    @router.post("/sync")
    def sync(request: Request):
        try:
            result = engine(request).calendar_sync()
        except EngineError as error:
            return go("/calendar", error=str(error))
        if result.get("last_error"):
            return go("/calendar", error="The calendar could not be read. See below.")
        return go("/calendar", message="Calendar checked just now.")

    @router.post("/disconnect")
    def disconnect(request: Request):
        try:
            engine(request).set_calendar(ics_url="")
        except EngineError as error:
            return go("/calendar", error=str(error))
        return go("/calendar", message="Calendar disconnected. The notetaker won't join meetings by itself.")

    return router
