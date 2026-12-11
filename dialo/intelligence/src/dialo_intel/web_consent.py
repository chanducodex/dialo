"""The guest's "Please don't record me" page (/optout/<signed link>, no sign-in), and the recording notice on the live
meeting page.

The page needs no session, so it is rate-limited per address and per link, and a link whose signature doesn't match is
refused. Asking shows the notice and one button; the button (a POST, so mail scanners that open links change nothing)
records the objection. Before the call it switches the owner's notetaker off for that meeting (pinned, so the calendar
sync leaves it off) and the planner keeps every colleague's copy off too; after the call it asks the owner and the
admins to review the recording. Each objection is on the audit log.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from dialo_intel import audit_log
from dialo_intel.consent import ConsentStore, Disclosure
from dialo_intel.engine_client import EngineError, parse_time
from dialo_intel.login_limiter import LoginLimiter
from dialo_intel.notifications_store import NotificationStore
from dialo_intel.recording_plan import same_occurrence

log = logging.getLogger("dialo.consent")
OPT_OUT_PREFIX = "/optout/"
VIEWS = LoginLimiter(attempts=60, window_s=600)         # per address and per link
PUBLIC_HEADERS = {"X-Robots-Tag": "noindex, nofollow, noarchive"}
NOT_YET = ("scheduled", "idle")                         # the notetaker hasn't gone to the meeting
TOLD_BEFORE = "A guest asked not to be recorded, so the notetaker won't join this meeting."
_TOKEN_IN_TEXT = re.compile(r"(/optout/)[0-9a-f.]+")
LOGS_WITH_PATHS = ("uvicorn.access", "dialo.slow")      # the access log, and slow requests (slow_requests.py)
TOLD_AFTER = ("A guest asked not to be recorded in this meeting after it was recorded. Review it, and delete the "
              "recording if it should go.")


class RedactOptOutLinks(logging.Filter):
    """Keep opt-out link signatures out of the logs that name request paths."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_TOKEN_IN_TEXT.sub(r"\1…", a) if isinstance(a, str) else a for a in record.args)
        if isinstance(record.msg, str):
            record.msg = _TOKEN_IN_TEXT.sub(r"\1…", record.msg)
        return True


_REDACT = RedactOptOutLinks()


def _address(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def notice_view(store: ConsentStore, bot_name: str) -> dict | None:
    """The notice the live meeting page shows the rep, or None when the admin hasn't written one."""
    notice = store.notice()
    if not notice.active:
        return None
    return {"say": notice.say_for(bot_name), "text": notice.text, "contact": notice.contact}


def consent_router(service, accounts, settings, page, access, planner) -> APIRouter:
    router = APIRouter()
    store = ConsentStore.at(settings.data_dir)
    bell = NotificationStore(settings.data_dir / "dialo.db")
    page.templates.env.globals["recording_notice"] = lambda: notice_view(store, settings.bot_name)
    for name in LOGS_WITH_PATHS:
        if _REDACT not in logging.getLogger(name).filters:
            logging.getLogger(name).addFilter(_REDACT)

    def show(request: Request, mode: str, status_code: int = 200, **context) -> HTMLResponse:
        response = page.templates.TemplateResponse(request, "consent_optout.html",
                                                   {"mode": mode, "bot_name": settings.bot_name, **context},
                                                   status_code=status_code)
        response.headers.update(PUBLIC_HEADERS)
        return response

    def checked(request: Request, token: str) -> tuple[Disclosure | None, HTMLResponse | None]:
        if not VIEWS.allow(f"ip:{_address(request)}", f"link:{token[:48]}"):
            return None, show(request, "busy", status_code=429)
        found = store.verify(token)
        return (found, None) if found is not None else (None, show(request, "invalid", status_code=404))

    def context_of(found: Disclosure) -> dict:
        owner, at = accounts.users.by_id(found.owner_id), parse_time(found.at)
        return {"host": owner.display_name if owner else "your host", "notice": store.notice(),
                "when": at.strftime("%d %b %Y, %H:%M UTC") if at else "", "objection": store.objection(found.id)}

    @router.get(OPT_OUT_PREFIX + "{token}", response_class=HTMLResponse)
    def ask(request: Request, token: str):
        found, refused = checked(request, token)
        if refused is not None:
            return refused
        context = context_of(found)
        return show(request, "already" if context["objection"] else "ask", **context)

    @router.post(OPT_OUT_PREFIX + "{token}", response_class=HTMLResponse)
    def object_to_recording(request: Request, token: str):
        found, refused = checked(request, token)
        if refused is not None:
            return refused
        if store.objection(found.id) is not None:
            return show(request, "already", **context_of(found))
        state = _stand_down(accounts, planner, found)
        store.record_objection(found, state)
        _tell(accounts, bell, found, state)
        audit_log.record(accounts.users, None, audit_log.CONSENT_OBJECTION, found.row_id, target=found.email,
                         detail=state)
        planner.request()
        return show(request, state, **context_of(found))

    return router


def _upcoming(row: dict, at) -> bool:
    """The engine's row is still the planned occurrence the guest was told about."""
    data = row.get("data") if isinstance(row.get("data"), dict) else {}
    return (str(row.get("status") or "").lower() in NOT_YET
            and same_occurrence(at, parse_time(data.get("scheduled_at") or row.get("start_time"))))


def _stand_down(accounts, planner, found: Disclosure) -> str:
    """Keep the notetaker out of a meeting that hasn't happened ("planned"); "recorded" when it is too late. While
    the engine can't be read, the start time decides, and the planner disarms the meeting once it can."""
    owner = accounts.users.by_id(found.owner_id)
    at = parse_time(found.at)
    if owner is None or not owner.engine_key:
        return "planned"                              # no account to record it any more
    engine = accounts.engine_for(owner)
    try:
        upcoming = _upcoming(engine.meeting(found.row_id), at)
    except EngineError as error:
        log.warning("guest objection: meeting %s unreadable: %s", found.row_id, error)
        if error.refused:
            return "planned"                          # gone from the engine: nothing will record it
        upcoming = at is not None and at > datetime.now(timezone.utc)
    if not upcoming:
        return "recorded"
    planner.plans.set_switch(owner.id, found.row_id, at, False)
    try:
        engine.set_auto_join(found.row_id, False)      # pinned: the calendar sync leaves it off
    except EngineError as error:                     # the planner disarms it on its next pass
        log.warning("guest objection: couldn't disarm meeting %s now: %s", found.row_id, error)
    return "planned"


def _tell(accounts, bell: NotificationStore, found: Disclosure, state: str) -> None:
    """The owner always hears of it; after the recording, every admin does too, to review it."""
    people = {found.owner_id}
    if state == "recorded":
        people |= {u.id for u in accounts.users.all() if u.active and u.can("users.manage")}
    for user_id in sorted(people):
        bell.add(user_id, "notetaker", TOLD_AFTER if state == "recorded" else TOLD_BEFORE, meeting_id=found.row_id,
                 dedupe=f"consent:{found.id}:{user_id}")
