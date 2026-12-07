"""Connections: what Dialo is connected to, its live status, and where each one is set up."""
from __future__ import annotations

from dataclasses import dataclass

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from dialo_intel.accounts import Accounts
from dialo_intel.config import Settings
from dialo_intel.engine_client import EngineError
from dialo_intel.web_common import Pages, current_user

CONNECTED, PREVIEW, OFF, DOWN = "Connected", "Preview only", "Not connected", "Not reachable"


@dataclass(frozen=True)
class Connection:
    name: str
    status: str
    detail: str
    link: str = ""
    link_label: str = ""

    @property
    def tone(self) -> str:
        return {CONNECTED: "good", PREVIEW: "warn", DOWN: "bad"}.get(self.status, "")


def _engine_and_calendar(engine, settings: Settings) -> list[Connection]:
    try:
        engine.me()
        calendar = engine.calendar()
    except EngineError:
        return [Connection("Meeting notetaker", DOWN, "The meeting engine isn't answering. Start the stack."),
                Connection("Calendar", DOWN, "Can't be read while the meeting engine is down.", "/calendar", "Open")]
    notetaker = Connection("Meeting notetaker", CONNECTED,
                           f"{settings.bot_name} joins Teams, Google Meet and Zoom, records audio, and reads "
                           "Teams live captions. Transcripts run on this machine's GPU.")
    if calendar.get("ics_url_set"):
        auto = "joins your meetings automatically" if calendar.get("auto_join") else "auto-join is off"
        cal = Connection("Calendar", CONNECTED, f"{calendar.get('ics_url_masked') or 'Calendar feed'}: {auto}.",
                         "/calendar", "Manage")
    else:
        cal = Connection("Calendar", OFF, "Connect Outlook or Google Calendar so the notetaker joins by itself.",
                         "/calendar", "Connect")
    return [notetaker, cal]


def _services(settings: Settings) -> list[Connection]:
    hubspot = (Connection("HubSpot", CONNECTED, "Meetings, tasks and deal scores can be sent to HubSpot.")
               if settings.hubspot_token else
               Connection("HubSpot", PREVIEW, "Dialo shows exactly what it would send. Set HUBSPOT_TOKEN to send for real."))
    return [
        hubspot,
        Connection("Claude (AI notes and scores)", CONNECTED,
                   f"Claude ({settings.claude_model}) through Claude Code on this machine."),
        Connection("Microsoft 365", OFF, "Outlook mail and Teams meeting details through Microsoft Graph: "
                                         "needs an Atlas Entra app registration."),
        Connection("Sign-in", CONNECTED, "Email sign-in on this machine. Microsoft single sign-on comes later."),
    ]


def _settings_view(settings: Settings) -> list[tuple[str, str]]:
    """What an admin may see of Dialo's settings (never a secret)."""
    domains = ", ".join("@" + d for d in settings.allowed_email_domains) or "any"
    return [
        ("Notetaker name", settings.bot_name),
        ("Sign-up", "anyone with an allowed email" if settings.allow_registrations else "invite-only"),
        ("Allowed email domains", domains),
        ("Sign-in lasts", f"{settings.session_days} days"),
        ("Automatic analysis", f"on, {settings.auto_analyze_lookback_h} h look-back" if settings.auto_analyze else "off"),
        ("AI model", settings.claude_model),
        ("HubSpot", "live" if settings.hubspot_token else "preview only"),
        ("Meeting engine", settings.engine_url),
        ("Data folder", str(settings.data_dir)),
    ]


def connections_router(accounts: Accounts, settings: Settings, page: Pages) -> APIRouter:
    router = APIRouter()

    @router.get("/connections", response_class=HTMLResponse)
    def connections(request: Request):
        user = current_user(request)
        items = _engine_and_calendar(accounts.engine_for(user), settings) + _services(settings)
        return page(request, "connections.html", connections=items, hubspot_live=bool(settings.hubspot_token),
                    can_setup_hubspot=user.can("hubspot.setup"),
                    settings_view=_settings_view(settings) if user.can("users.manage") else [])

    return router
