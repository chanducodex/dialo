"""GET /palette/items: what the ⌘K palette searches besides the menu and its actions.

Meetings: the person's own recent ones, colleagues' meetings they may read (the same rule as the Meetings
list), and the analysed meetings they may see (the Dialo AI rule: the team's for managers and admins).
Accounts: built from those same meeting reports. Titles are sent as plain text: the palette puts them
on the page with textContent only.
"""
from __future__ import annotations

import logging
import sqlite3

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from dialo_intel.engine_client import EngineError, meeting_ref
from dialo_intel.meeting_view import display_title
from dialo_intel.sharing import meeting_time
from dialo_intel.web_accounts import accounts_from
from dialo_intel.web_calendar import UPCOMING_STATES
from dialo_intel.web_common import current_user
from dialo_intel.web_meeting_tools import visible_analyses

MAX_MEETINGS = 30
MAX_ACCOUNTS = 30
log = logging.getLogger("dialo.palette")


def _recorded(rows: list[dict]) -> list[dict]:
    return [r for r in rows if r.get("id") is not None and (r.get("status") or "").lower() not in UPCOMING_STATES]


def _item(meeting_id: int, title: str | None, platform: str, when, ai_title: str = "") -> dict:
    return {"id": int(meeting_id), "title": display_title(title, platform, when, ai_title),
            "when": when.isoformat() if when else None, "platform": platform}


def _meeting_items(rows: list[dict], reports: list) -> list[dict]:
    found: dict[int, tuple] = {}
    ai_titles = {int(s.meeting.meeting_id): s.analysis.ai_title for s in reports if s.meeting.meeting_id is not None}
    for row in _recorded(rows):
        ref = meeting_ref(row)
        found[int(row["id"])] = (meeting_time(row), _item(row["id"], ref.title, ref.platform, meeting_time(row),
                                                          ai_titles.get(int(row["id"]), "")))
    for stored in reports:
        ref = stored.meeting
        if ref.meeting_id is not None and int(ref.meeting_id) not in found:
            when = ref.started_at or stored.analyzed_at
            found[int(ref.meeting_id)] = (when, _item(ref.meeting_id, ref.title, ref.platform, when,
                                                      stored.analysis.ai_title))
    newest = sorted(found.values(), key=lambda pair: (pair[0] is not None, pair[0].timestamp() if pair[0] else 0),
                    reverse=True)
    return [item for _when, item in newest[:MAX_MEETINGS]]


def _reports(service, access, request: Request) -> list:
    """The meeting reports this person may read (the Dialo AI rule): read once per open, for meetings and accounts."""
    try:
        return visible_analyses(service, access, request)
    except (EngineError, sqlite3.Error) as error:    # reports are extra: the rest of the palette still answers
        log.warning("palette: meeting reports unavailable (%s)", error.__class__.__name__)
        return []


def _account_items(service, accounts, settings, reports: list) -> list[dict]:
    """The customer accounts in those same reports."""
    try:
        found = accounts_from(service, accounts, settings, reports)
    except sqlite3.Error as error:                   # the store is busy: the rest of the palette still answers
        log.warning("palette: accounts unavailable (%s)", error.__class__.__name__)
        return []
    return [{"domain": a.domain, "name": a.name} for a in found[:MAX_ACCOUNTS]]


def palette_router(service, accounts, settings, page, access) -> APIRouter:
    router = APIRouter()

    @router.get("/palette/items")
    def items(request: Request):
        user = current_user(request)
        try:
            rows = access.rows_of(access.own(request))
            rows = rows + access.shared_with(rows, user)
        except EngineError as error:
            log.warning("palette: meetings unavailable (%s)", error.status)
            rows = []
        reports = _reports(service, access, request)
        return JSONResponse({"meetings": _meeting_items(rows, reports),
                             "accounts": _account_items(service, accounts, settings, reports)},
                            headers={"Cache-Control": "no-store"})

    return router
