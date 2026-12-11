"""My calendars: connect up to ten Outlook (or Google) calendars, choose which meetings get recorded, and
switch single meetings on or off.

Each calendar has a name, can be checked, renamed, given a new link, paused or disconnected. The person
publishes each calendar as a private ICS link and pastes it here. The engine reads the
feed every few minutes into planned meetings; Dialo's recording planner then decides, every minute,
which notetaker joins each one (one per meeting, however many colleagues are invited). Saving a choice
wakes the planner, so it applies within moments. The link is a secret: the engine stores it and only
ever shows a masked form back.

With DIALO_PLAN_RECORDINGS off, the engine's own auto-join stays in charge: the rule maps to it (manual
means off), and a per-meeting switch is sent to the engine directly.

The company recording policy (Settings → Recording policy) gives the rule of people who haven't chosen one, can cap
the rules people may choose (the page offers only those), and excludes some meetings whatever anyone switches.
"""
from __future__ import annotations

from datetime import datetime, timezone
from urllib.parse import urlparse

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from dialo_intel import calendar_connections as cals
from dialo_intel.accounts import Accounts
from dialo_intel.config import Settings
from dialo_intel.engine_client import EngineError, parse_time, meeting_ref
from dialo_intel.plan_store import stamp
from dialo_intel.policy_store import policy_at
from dialo_intel.recording_plan import OBJECTED, POLICY_PREFIX, RULES, EARLIEST, same_occurrence
from dialo_intel.scheduler import GRACE, RecordingPlanner
from dialo_intel.web_common import Pages, current_user, go, require

CALENDAR_HOSTS = ("outlook.office365.com", "outlook.office.com", "outlook.live.com", "calendar.google.com")
UPCOMING_STATES = {"scheduled", "idle"}
MAX_ICS_URL = 2000
SWITCH_CHOICES = {"on": True, "off": False, "auto": None}
BACK_TO = ("/", "/calendar", "/home")
NO_TIME = "No start time in the invite, so no notetaker is planned"
ENGINE_RULE = "The meeting engine's own auto-join decides (Dialo's planner is off)"
NOT_YOURS = "That isn't one of your calendars."
BAD_LINK = ("Dialo couldn't use that calendar link. Check that it is the ICS link and that the calendar is "
            "published.")
LIMIT = f"You can connect up to {cals.MAX_CALENDARS} calendars. Disconnect one first."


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
    return sorted(items, key=lambda i: (i["at"] is None, i["at"] or EARLIEST))


def _engine_view(item: dict) -> dict:
    on = item["auto_join"]
    return {"record": on, "reason": ENGINE_RULE, "recorder_id": None}


def blocked_reason(reason: str) -> bool:
    """The company policy or a guest's objection keeps the notetaker out: switching it on changes nothing."""
    return (reason or "").startswith(POLICY_PREFIX) or reason == OBJECTED


def with_plans(items: list[dict], planner: RecordingPlanner, accounts: Accounts) -> list[dict]:
    """Each upcoming meeting with what Dialo decided for this occurrence, and the person's own switch."""
    decisions = planner.plans.decisions_for((i["row"]["id"], i["at"]) for i in items)
    switches = planner.plans.switches()
    out = []
    for item in items:
        owner = accounts.users.by_engine_account(item["row"].get("user_id")) if item["row"].get("user_id") is not None else None
        scheduled = (item["row"].get("status") or "").lower() == "scheduled" and item["at"] is not None
        if not scheduled:
            plan = {"record": False, "reason": NO_TIME, "recorder_id": None}
        elif not planner.enabled:
            plan = _engine_view(item)
        else:
            plan = decisions.get((item["row"]["id"], stamp(item["at"])))
        recorder = None
        if plan and not plan["record"] and plan["recorder_id"] is not None and (owner is None or plan["recorder_id"] != owner.id):
            colleague = accounts.users.by_id(plan["recorder_id"])
            recorder = colleague.display_name if colleague else "A colleague"
        stored = switches.get((item["row"]["id"], owner.id)) if owner and scheduled else None
        switch = stored[0] if stored and same_occurrence(stored[1], item["at"]) else None
        out.append({**item, "plan": plan, "recorder": recorder, "switch": switch, "switchable": scheduled,
                    "blocked": bool(plan) and blocked_reason(plan["reason"])})   # no switch can record it
    return out


def calendar_router(accounts: Accounts, settings: Settings, page: Pages, planner: RecordingPlanner) -> APIRouter:
    router = APIRouter(prefix="/calendar")

    def engine(request: Request):
        return accounts.engine_for(require(request, "calendar.own"))

    def engine_auto_join(rule: str) -> bool:
        """What the engine's own per-calendar auto-join should be: off while Dialo plans each meeting."""
        return False if planner.enabled else rule != "manual"

    def page_calendars(client) -> list[dict]:
        """Every calendar with its last read; each one joins as Dialo, always."""
        views = []
        for found in client.calendars():
            if found.get("bot_name") != settings.bot_name:
                found = {**found, **client.update_calendar(found["id"], bot_name=settings.bot_name)}
            views.append(cals.view(found, cals.last_read(client, found["id"])))
        return views

    @router.get("", response_class=HTMLResponse)
    def calendar(request: Request):
        client, user = engine(request), current_user(request)
        policy = policy_at(settings.data_dir)               # the company's default rule, ceiling and exclusions
        context = {"bot_name": settings.bot_name, "hosts": CALENDAR_HOSTS,
                   "rule": policy.rule_for(planner.plans.rule(user.id)), "policy": policy,
                   "rules": {k: v for k, v in RULES.items() if policy.allows(k)},
                   "planning": planner.enabled, "max_calendars": cals.MAX_CALENDARS}
        try:
            calendars = page_calendars(client)
            rows = client.planned_meetings() if calendars else []
        except EngineError as error:
            return page(request, "calendar.html", calendars=[], meetings=[], problem=str(error), **context)
        items = with_plans(upcoming(rows, datetime.now(timezone.utc)), planner, accounts)
        return page(request, "calendar.html", calendars=calendars, meetings=items, problem="", **context)

    def add_calendar(request: Request, name: str, ics_url: str, rule: str):
        url, label = clean_ics_url(ics_url), cals.clean_name(name)
        if url is None:
            return go("/calendar", error="Paste the ICS link that Outlook (or Google Calendar) gives you "
                                         "when you publish your calendar.")
        if label is None:
            return go("/calendar", error="Give the calendar a name (up to 100 characters), such as Work.")
        client, user = engine(request), current_user(request)
        policy = policy_at(settings.data_dir)
        chosen = rule if policy.allows(rule) else None     # adding or replacing a calendar keeps the saved rule
        current = policy.rule_for(chosen or planner.plans.rule(user.id))
        try:
            if len(client.calendars()) >= cals.MAX_CALENDARS:
                return go("/calendar", error=LIMIT)
            created = client.add_calendar(label, url, auto_join=engine_auto_join(current), bot_name=settings.bot_name)
            result = client.calendar_sync_one(created["id"])
        except EngineError as error:
            return go("/calendar", error=LIMIT if error.status == 409 else BAD_LINK)
        if chosen:
            planner.plans.set_rule(user.id, chosen)
        else:
            planner.plans.ensure_rule(user.id, policy.default_rule)
        planner.request()
        if result.get("last_error"):     # the details are on the page; keep them out of URLs and logs
            return go("/calendar", error="Connected, but the first read of the calendar failed. See below.")
        return go("/calendar", message="Calendar connected. Upcoming online meetings are listed below.")

    @router.post("/add")
    def add(request: Request, name: str = Form(""), ics_url: str = Form(""), rule: str = Form("")):
        return add_calendar(request, name, ics_url, rule)

    @router.post("/connect")             # the first calendar, from older forms: named "Calendar"
    def connect(request: Request, ics_url: str = Form(""), rule: str = Form("")):
        return add_calendar(request, "Calendar", ics_url, rule)

    @router.post("/rule")
    def save_rule(request: Request, rule: str = Form("")):
        client, user = engine(request), current_user(request)
        if rule not in RULES:
            return go("/calendar", error="Pick which meetings to record.")
        if not policy_at(settings.data_dir).allows(rule):
            return go("/calendar", error="Your company's recording policy doesn't allow that rule. Pick a narrower one.")
        planner.plans.set_rule(user.id, rule)
        want = engine_auto_join(rule)
        try:
            for found in client.calendars():           # the rule covers every calendar of this person
                if bool(found.get("auto_join")) != want:
                    client.update_calendar(found["id"], auto_join=want)
        except EngineError as error:
            return go("/calendar", error=str(error))
        planner.request()
        return go("/calendar", message=f"Saved. {settings.bot_name} records: {RULES[rule].lower()}. "
                                       "Upcoming meetings update within a minute.")

    @router.post("/meetings/{row_id}/record")
    def switch(request: Request, row_id: int, choice: str = Form(""), back: str = Form("/calendar")):
        user, target = current_user(request), back if back in BACK_TO else "/calendar"
        if choice not in SWITCH_CHOICES:
            return go(target, error="Choose record, don't record, or your rule.")
        client = engine(request)
        try:
            row = client.meeting(row_id)
        except EngineError as error:
            return go(target, error="That meeting isn't in your calendar." if error.refused else str(error))
        if row.get("user_id") != user.engine_user_id:              # a meeting shared with you isn't yours to switch
            return go(target, error="That meeting isn't in your calendar.")
        status = (row.get("status") or "").lower()
        at = parse_time((row.get("data") or {}).get("scheduled_at"))
        if status not in UPCOMING_STATES:
            return go(target, error="That meeting has already started or ended.")
        if status != "scheduled" or at is None:
            return go(target, error="That meeting has no start time yet, so no notetaker can be planned.")
        value = SWITCH_CHOICES[choice]
        planner.plans.set_switch(user.id, row_id, at, value)
        if not planner.enabled:
            try:
                rule = policy_at(settings.data_dir).rule_for(planner.plans.rule(user.id))
                client.set_auto_join(row_id, value if value is not None else rule != "manual")
            except EngineError as error:
                return go(target, error=str(error))
        planner.request()
        # no meeting title in the message: it travels in the redirect URL, and titles can be confidential
        note = {"on": f"{settings.bot_name} will record that meeting.",
                "off": f"{settings.bot_name} won't record that meeting.",
                "auto": "That meeting follows your rule again."}[choice]
        return go(target, message=note)

    @router.post("/sync")
    def sync(request: Request):
        try:
            result = engine(request).calendar_sync()       # every calendar of this person
        except EngineError as error:
            return go("/calendar", error=str(error))
        planner.request()
        if result.get("last_error"):
            return go("/calendar", error="The calendar could not be read. See below.")
        return go("/calendar", message="Calendars checked just now.")

    # ---- one calendar --------------------------------------------------------------------------------
    def own(request: Request, calendar_id: str):
        """(engine, this person's calendar) or (engine, None): the engine lists only their own."""
        client = engine(request)
        return client, cals.find(client.calendars(), calendar_id)

    def one(request: Request, calendar_id: str, act) -> object:
        """Run `act(engine)` on one of this person's calendars, with the same answers for everything else."""
        try:
            client, found = own(request, calendar_id)
            if found is None:
                return go("/calendar", error=NOT_YOURS)
            return act(client)
        except EngineError as error:
            return go("/calendar", error=NOT_YOURS if error.status == 404 else str(error))

    def read_now(client, calendar_id: str, message: str):
        result = client.calendar_sync_one(calendar_id)
        planner.request()
        if result.get("last_error"):
            return go("/calendar", error="The calendar could not be read. See below.")
        return go("/calendar", message=message)

    @router.post("/{calendar_id}/sync")
    def sync_one(request: Request, calendar_id: str):
        return one(request, calendar_id, lambda client: read_now(client, calendar_id, "Calendar checked just now."))

    @router.post("/{calendar_id}/rename")
    def rename(request: Request, calendar_id: str, name: str = Form("")):
        label = cals.clean_name(name)

        def act(client):
            if label is None:
                return go("/calendar", error="Give the calendar a name (up to 100 characters), such as Work.")
            client.update_calendar(calendar_id, name=label)
            return go("/calendar", message="Calendar renamed.")
        return one(request, calendar_id, act)

    @router.post("/{calendar_id}/replace")
    def replace_link(request: Request, calendar_id: str, ics_url: str = Form("")):
        url = clean_ics_url(ics_url)

        def act(client):
            if url is None:
                return go("/calendar", error="Paste the ICS link that Outlook (or Google Calendar) gives you "
                                             "when you publish your calendar.")
            try:
                client.update_calendar(calendar_id, ics_url=url)
            except EngineError as error:
                return go("/calendar", error=NOT_YOURS if error.status == 404 else BAD_LINK)
            return read_now(client, calendar_id, "Calendar link replaced.")
        return one(request, calendar_id, act)

    @router.post("/{calendar_id}/pause")
    def pause(request: Request, calendar_id: str):
        def act(client):
            client.update_calendar(calendar_id, enabled=False)
            # a pause takes effect on the next read: the calendar's planned meetings are retired then
            return read_now(client, calendar_id, f"Calendar paused: {settings.bot_name} won't plan its meetings.")
        return one(request, calendar_id, act)

    @router.post("/{calendar_id}/resume")
    def resume(request: Request, calendar_id: str):
        def act(client):
            client.update_calendar(calendar_id, enabled=True)
            return read_now(client, calendar_id, "Calendar is back on.")
        return one(request, calendar_id, act)

    @router.post("/{calendar_id}/disconnect")
    def disconnect(request: Request, calendar_id: str, confirm: str = Form("")):
        def act(client):
            if confirm != "yes":
                return go("/calendar", error="Tick the box to confirm, then Disconnect.")
            client.remove_calendar(calendar_id)
            planner.request()
            return go("/calendar", message=f"Calendar disconnected. {settings.bot_name} won't join its meetings by itself.")
        return one(request, calendar_id, act)

    return router
