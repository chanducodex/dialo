"""My calendar: connect an Outlook (or Google) calendar, choose which meetings get recorded, and switch
single meetings on or off.

The person publishes their calendar as a private ICS link and pastes it here. The engine reads the
feed every few minutes into planned meetings; Dialo's recording planner then decides, every minute,
which notetaker joins each one (one per meeting, however many colleagues are invited). The link is a
secret: the engine stores it and only ever shows a masked form back.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from urllib.parse import urlparse

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from dialo_intel.accounts import Accounts
from dialo_intel.config import Settings
from dialo_intel.engine_client import EngineError, parse_time, meeting_ref
from dialo_intel.recording_plan import DEFAULT_RULE, RULES
from dialo_intel.scheduler import GRACE, RecordingPlanner
from dialo_intel.web_common import Pages, current_user, go, require

CALENDAR_HOSTS = ("outlook.office365.com", "outlook.office.com", "outlook.live.com", "calendar.google.com")
UPCOMING_STATES = {"scheduled", "idle"}
MAX_ICS_URL = 2000
SWITCH_CHOICES = {"on": True, "off": False, "auto": None}
BACK_TO = ("/", "/calendar")
log = logging.getLogger("dialo.calendar")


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


def upcoming(rows: list[dict], now: datetime | None = None) -> list[dict]:
    """Calendar meetings that haven't happened yet, soonest first."""
    items = []
    for row in rows:
        if (row.get("status") or "").lower() not in UPCOMING_STATES:
            continue
        data = row.get("data") or {}
        at = parse_time(data.get("scheduled_at") or row.get("start_time"))
        if now is not None and at is not None and at < now - GRACE:
            continue
        items.append({"row": row, "ref": meeting_ref(row), "auto_join": bool(data.get("auto_join", True)), "at": at})
    return sorted(items, key=lambda i: (i["at"] is None, i["at"] or datetime.min.replace(tzinfo=timezone.utc)))


def with_plans(items: list[dict], planner: RecordingPlanner, accounts: Accounts) -> list[dict]:
    """Each upcoming meeting with what Dialo decided for it, and the person's own switch."""
    plans = planner.plans.plans_for(i["row"]["id"] for i in items)
    switches = planner.plans.switches()
    out = []
    for item in items:
        plan = plans.get(item["row"]["id"])
        recorder = None
        if plan and not plan["record"] and plan["recorder_id"] is not None:
            colleague = accounts.users.by_id(plan["recorder_id"])
            recorder = colleague.display_name if colleague else "A colleague"
        out.append({**item, "plan": plan, "recorder": recorder, "switch": switches.get(item["row"]["id"])})
    return out


def replan(planner: RecordingPlanner) -> None:
    """Apply a change now rather than at the next minute. The loop retries if this pass fails."""
    try:
        planner.run_once()
    except Exception as error:          # a failed pass must not lose the person's saved choice
        log.warning("recording planner pass failed: %s", error)


def calendar_router(accounts: Accounts, settings: Settings, page: Pages, planner: RecordingPlanner) -> APIRouter:
    router = APIRouter(prefix="/calendar")

    def engine(request: Request):
        return accounts.engine_for(require(request, "calendar.own"))

    @router.get("", response_class=HTMLResponse)
    def calendar(request: Request):
        client, user = engine(request), current_user(request)
        rule = planner.plans.rule(user.id) or DEFAULT_RULE
        try:
            config = client.calendar()
            if config.get("ics_url_set") and config.get("bot_name") != settings.bot_name:
                config = client.set_calendar(bot_name=settings.bot_name)    # joins as Dialo, always
            status = client.calendar_status() if config.get("ics_url_set") else {}
            rows = client.planned_meetings()
        except EngineError as error:
            return page(request, "calendar.html", config={}, status={}, meetings=[], problem=str(error),
                        bot_name=settings.bot_name, hosts=CALENDAR_HOSTS, rule=rule, rules=RULES)
        items = with_plans(upcoming(rows, datetime.now(timezone.utc)), planner, accounts)
        return page(request, "calendar.html", config=config, status=status, meetings=items, problem="",
                    bot_name=settings.bot_name, hosts=CALENDAR_HOSTS, rule=rule, rules=RULES)

    @router.post("/connect")
    def connect(request: Request, ics_url: str = Form(""), rule: str = Form(DEFAULT_RULE)):
        url = clean_ics_url(ics_url)
        if url is None:
            return go("/calendar", error="Paste the ICS link that Outlook (or Google Calendar) gives you "
                                         "when you publish your calendar.")
        client, user = engine(request), current_user(request)
        try:
            # Dialo arms each meeting itself (one notetaker per meeting), so the engine's own auto-join stays off
            client.set_calendar(ics_url=url, auto_join=False, bot_name=settings.bot_name)
            result = client.calendar_sync()
        except EngineError:
            return go("/calendar", error="Dialo couldn't use that calendar link. Check that it is the ICS link "
                                         "and that the calendar is published.")
        planner.plans.set_rule(user.id, rule if rule in RULES else DEFAULT_RULE)
        replan(planner)
        if result.get("last_error"):     # the details are on the page; keep them out of URLs and logs
            return go("/calendar", error="Connected, but the first read of the calendar failed. See below.")
        return go("/calendar", message="Calendar connected. Upcoming online meetings are listed below.")

    @router.post("/rule")
    def save_rule(request: Request, rule: str = Form("")):
        client, user = engine(request), current_user(request)
        if rule not in RULES:
            return go("/calendar", error="Pick which meetings to record.")
        planner.plans.set_rule(user.id, rule)
        try:
            if client.calendar().get("auto_join"):
                client.set_calendar(auto_join=False)
        except EngineError as error:
            return go("/calendar", error=str(error))
        replan(planner)
        return go("/calendar", message=f"Saved. {settings.bot_name} records: {RULES[rule].lower()}.")

    @router.post("/meetings/{row_id}/record")
    def switch(request: Request, row_id: int, choice: str = Form(""), back: str = Form("/calendar")):
        user, target = current_user(request), back if back in BACK_TO else "/calendar"
        if choice not in SWITCH_CHOICES:
            return go(target, error="Choose record, don't record, or your rule.")
        try:
            row = engine(request).meeting(row_id)
        except EngineError as error:
            return go(target, error="That meeting isn't in your calendar." if error.refused else str(error))
        if (row.get("status") or "").lower() not in UPCOMING_STATES:
            return go(target, error="That meeting has already started or ended.")
        planner.plans.set_switch(user.id, row_id, SWITCH_CHOICES[choice])
        replan(planner)
        # no meeting title in the message: it travels in the redirect URL, and titles can be confidential
        note = {"on": f"{settings.bot_name} will record that meeting.",
                "off": f"{settings.bot_name} won't record that meeting.",
                "auto": "That meeting follows your rule again."}[choice]
        return go(target, message=note)

    @router.post("/sync")
    def sync(request: Request):
        try:
            result = engine(request).calendar_sync()
        except EngineError as error:
            return go("/calendar", error=str(error))
        replan(planner)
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
