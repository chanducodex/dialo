"""Connect Claude, Cursor or VS Code: the meeting engine's MCP server, its tools, and copy-paste settings.

The engine serves MCP at the gateway's /mcp with the same API keys (admins create them on Profile). A key
sees only its owner's meetings. This page never shows a real key: the settings carry a placeholder.
"""
from __future__ import annotations

import json

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from dialo_intel.accounts import Accounts
from dialo_intel.config import Settings
from dialo_intel.service import DialoService
from dialo_intel.web_common import Pages, current_user
from dialo_intel.web_meetings import MeetingAccess

KEY_PLACEHOLDER = "<your Dialo API key>"
ADDRESS_PLACEHOLDER = "<the MCP address from your admin>"
NOT_YET = "not available in this engine version"
MCP_TOOLS = (
    ("parse_meeting_link", "Read a Teams, Google Meet, Zoom or Jitsi link"),
    ("request_meeting_bot", "Send the notetaker to a meeting"),
    ("get_bot_status", "Your notetakers in meetings right now"),
    ("stop_bot", "Take the notetaker out of a meeting"),
    ("list_meetings", "Your meetings"),
    ("get_meeting_transcript", "A meeting's transcript"),
    ("search_transcripts", "Search across your transcripts"),
    ("annotate_meeting", "Rename a meeting or add notes to it"),
    ("get_meeting_chat", "Read a meeting's chat"),
    ("list_recordings", "Your recordings"),
    ("get_recording", "One recording and its files"),
    ("report_issue", "Report a problem with the meeting engine"),
    ("update_bot_config", f"Change a running notetaker's settings ({NOT_YET})"),
    ("speak_in_meeting", f"Have the notetaker speak ({NOT_YET})"),
)


def client_configs(mcp_url: str) -> list[dict]:
    """Copy-paste settings per app, each with the key placeholder."""
    bearer = f"Bearer {KEY_PLACEHOLDER}"
    desktop = {"mcpServers": {"dialo": {"command": "npx",
                                        "args": ["-y", "mcp-remote", mcp_url, "--header", f"Authorization: {bearer}"]}}}
    cursor = {"mcpServers": {"dialo": {"url": mcp_url, "headers": {"Authorization": bearer}}}}
    vscode = {"servers": {"dialo": {"type": "http", "url": mcp_url, "headers": {"Authorization": bearer}}}}
    return [
        {"app": "Claude Code", "where": "Run in a terminal",
         "text": f'claude mcp add --transport http dialo {mcp_url} --header "Authorization: {bearer}"'},
        {"app": "Claude Desktop", "where": "Settings → Developer → Edit config (claude_desktop_config.json); needs Node.js",
         "text": json.dumps(desktop, indent=2)},
        {"app": "Cursor", "where": "~/.cursor/mcp.json", "text": json.dumps(cursor, indent=2)},
        {"app": "VS Code", "where": ".vscode/mcp.json in your project", "text": json.dumps(vscode, indent=2)},
    ]


def mcp_address(settings: Settings) -> str:
    """Where people's apps reach MCP: DIALO_PUBLIC_MCP_URL when set; on this computer the engine's own address;
    behind the proxy otherwise "" (the engine's address is private to the server, so the page says to ask)."""
    if settings.public_mcp_url:
        return settings.public_mcp_url
    return "" if settings.behind_proxy else settings.engine_url.rstrip("/") + "/mcp"


def mcp_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
               access: MeetingAccess) -> APIRouter:
    router = APIRouter()

    @router.get("/settings/mcp", response_class=HTMLResponse)
    def mcp(request: Request):
        mcp_url = mcp_address(settings)
        local = bool(mcp_url) and not settings.public_mcp_url
        return page(request, "mcp.html", mcp_url=mcp_url, mcp_local=local, tools=MCP_TOOLS,
                    configs=client_configs(mcp_url or ADDRESS_PLACEHOLDER), address_placeholder=ADDRESS_PLACEHOLDER,
                    can_make_keys=current_user(request).can("users.manage"), placeholder=KEY_PLACEHOLDER)

    return router
