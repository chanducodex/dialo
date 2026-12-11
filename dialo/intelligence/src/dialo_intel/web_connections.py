"""Connections: what Dialo is connected to, its live status, and where each one is set up.

Every line reads the real setup: the meeting service and calendar for this person, and Dialo's email transport, AI back
end, dictation and HubSpot mode from its settings (as `integrations` reports them at start). Admins also see which
setting is missing; everyone else is told to ask an admin. Everyone sees which back end Dialo AI runs on and its data
terms. No line ever shows a key, token or address.
"""
from __future__ import annotations

from dataclasses import dataclass

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from dialo_intel import ai_backend, error_text, integrations
from dialo_intel.accounts import Accounts
from dialo_intel.config import Settings
from dialo_intel.engine_client import EngineError
from dialo_intel.mailer import load_mail_config
from dialo_intel.web_common import Pages, current_user

CONNECTED, PREVIEW, OFF, DOWN = "Connected", "Preview only", "Not connected", "Not reachable"
DIALO_AI = "Dialo AI"
PLATFORMS = "Teams, Google Meet, Zoom and Jitsi"         # the links clean_meeting_url accepts
ASK_ADMIN = "Ask an admin to set it up."
DICTATION = "Speech-to-text for dictation"            # its line in integrations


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
    except EngineError as error:                 # a refusal's message is already a plain sentence (error_text)
        return [Connection("Meeting notetaker", DOWN, error_text.ENGINE_DOWN if error.status is None else str(error)),
                Connection("Calendar", DOWN, "Can't be read while Dialo can't reach its meeting service.", "/calendar",
                           "Open")]
    notetaker = Connection("Meeting notetaker", CONNECTED,
                           f"{settings.bot_name} joins {PLATFORMS} calls, records them and writes the transcript.")
    if calendar.get("ics_url_set"):
        auto = "joins your meetings automatically" if calendar.get("auto_join") else "auto-join is off"
        cal = Connection("Calendar", CONNECTED, f"{calendar.get('ics_url_masked') or 'Calendar feed'}: {auto}.",
                         "/calendar", "Manage")
    else:
        cal = Connection("Calendar", OFF, "Connect Outlook or Google Calendar so the notetaker joins by itself.",
                         "/calendar", "Connect")
    return [notetaker, cal]


def _missing(admin: bool, reason: str) -> str:
    """Which setting is missing, for admins; everyone else is asked to tell an admin."""
    return reason if admin and reason else ASK_ADMIN


def _email(admin: bool) -> Connection:
    config = load_mail_config()
    if config.configured:
        return Connection("Email", CONNECTED, f"Recaps, sign-in codes and reminders are sent through {config.provider}.",
                          "/emails", "Emails")
    return Connection("Email", OFF, f"Emails are shown as previews only. {_missing(admin, config.why_not)}")


def _dialo_ai(admin: bool) -> Connection:
    """The back end Dialo AI runs on and its data terms (`ai_backend`): everyone who records calls should know them."""
    backend = ai_backend.choose()
    if backend.problem:
        return Connection(DIALO_AI, DOWN, f"Dialo AI can't write notes or answer right now. {_missing(admin, backend.problem)}")
    if backend.kind == ai_backend.API:
        return Connection(DIALO_AI, CONNECTED, backend.terms)
    return Connection(DIALO_AI, CONNECTED, f"Runs on a {backend.label} on Dialo's server. {backend.terms}")


def _dictation(settings: Settings, admin: bool) -> Connection:
    found = next((i for i in integrations.integrations(settings) if i.name == DICTATION), None)
    if found is not None and found.ready:
        return Connection("Dictation", CONNECTED, "Speak instead of typing in Dialo's writing boxes.")
    return Connection("Dictation", OFF, f"Dictation is off. {_missing(admin, found.reason if found else '')}")


def _hubspot(settings: Settings, admin: bool) -> Connection:
    if settings.hubspot_token:
        return Connection("HubSpot", CONNECTED, "Meetings, tasks and deal scores can be sent to HubSpot.")
    how = "Set HUBSPOT_TOKEN to send for real." if admin else "Ask an admin to connect HubSpot to send for real."
    return Connection("HubSpot", PREVIEW, f"Dialo shows exactly what it would send. {how}")


def _sign_in(settings: Settings) -> Connection:
    microsoft = "on" if settings.microsoft_configured else "off"
    return Connection("Sign-in", CONNECTED, f"Email and password, or a code sent by email. Sign in with Microsoft 365 "
                                            f"is {microsoft}.")


def _services(settings: Settings, admin: bool) -> list[Connection]:
    return [_email(admin), _dialo_ai(admin), _dictation(settings, admin), _hubspot(settings, admin), _sign_in(settings)]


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
        ("Notetakers at once", f"at most {settings.max_live_notetakers}" if settings.max_live_notetakers > 0
         else "no limit"),
        ("Meeting engine", settings.engine_url),
        ("Data folder", str(settings.data_dir)),
    ]


def connections_router(accounts: Accounts, settings: Settings, page: Pages) -> APIRouter:
    router = APIRouter()

    @router.get("/connections", response_class=HTMLResponse)
    def connections(request: Request):
        user = current_user(request)
        items = _engine_and_calendar(accounts.engine_for(user), settings) + _services(settings, user.can("users.manage"))
        return page(request, "connections.html", connections=items, hubspot_live=bool(settings.hubspot_token),
                    can_setup_hubspot=user.can("hubspot.setup"),
                    settings_view=_settings_view(settings) if user.can("users.manage") else [])

    return router
