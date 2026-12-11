"""System health (admins): is the meeting engine up, what it can do, which bot image it runs, each person's
calendar sync, Dialo's own background work, and disk space. Probed on every page load; nothing writes."""
from __future__ import annotations

import os
import shutil
from datetime import datetime, timezone
from functools import partial

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from dialo_intel import health_ops, health_probe
from dialo_intel.accounts import Accounts
from dialo_intel.analysis_health import WINDOW as RECENT_FAILURES, missing_notes
from dialo_intel.config import Settings
from dialo_intel.engine_fanout import fan_out
from dialo_intel.engine_client import EngineError, parse_time
from dialo_intel.service import DialoService
from dialo_intel.web_common import Pages, require
from dialo_intel.web_meetings import MeetingAccess

LOW_DISK_GB = 5
PROBE_DEADLINE_S = 3.0          # the engine probes run side by side; each has its own 2 s limit


def _unanswered(read) -> health_probe.Probe:
    """A probe that failed outright or was still running at the deadline, as a "down" row."""
    problem = "Didn't answer in time" if read.late else read.error.__class__.__name__
    return health_probe.Probe(False, int(PROBE_DEADLINE_S * 1000), None, {}, problem)


def _services(settings: Settings) -> list[dict]:
    """The engine's three services, probed side by side within PROBE_DEADLINE_S."""
    targets = (("Meeting engine (gateway)", settings.engine_url),
               ("Account service", settings.engine_admin_url),
               ("Meeting service", health_probe.meeting_api_url(settings)))
    reads = fan_out([partial(health_probe.probe, base.rstrip("/") + "/health") for _label, base in targets],
                    deadline_s=PROBE_DEADLINE_S)
    reports = [read.value if read.ok else _unanswered(read) for read in reads]
    return [{"label": label, "probe": report, "body": report.body} for (label, _base), report in zip(targets, reports)]


def _calendar_rows(user, engine) -> list[dict]:
    """One row per calendar of this person (the engine allows ten), or one "not connected" row."""
    rows = []
    for found in engine.calendars():
        try:
            status = engine.calendar_status_one(found["id"])
        except EngineError:
            status = {}
        rows.append({"user": user, "connected": True, "calendar": found.get("name") or "Calendar",
                     "paused": found.get("enabled") is False, "last_sync": parse_time(status.get("last_sync")),
                     "error": health_probe.redact(status.get("last_error")) if status.get("last_error") else ""})
    return rows or [{"user": user, "connected": False, "calendar": "", "paused": False, "last_sync": None, "error": ""}]


def _calendars(accounts: Accounts) -> list[dict]:
    """Everyone's calendars, read side by side: a person whose engine account errs or doesn't answer within the
    page's deadline gets an "unknown" row instead of holding the page up."""
    people = [user for user in accounts.users.all() if user.active and user.engine_key]
    reads = fan_out([partial(lambda u: _calendar_rows(u, accounts.engine_for(u)), user) for user in people])
    rows = []
    for user, read in zip(people, reads):
        if read.ok:
            rows += read.value
            continue
        problem = "Didn't answer in time" if read.late else read.error.__class__.__name__
        rows.append({"user": user, "connected": None, "calendar": "", "paused": False, "last_sync": None,
                     "error": problem})
    return rows


def _mail_state() -> dict:
    try:
        from dialo_intel.mailer import load_mail_config
        value = load_mail_config().configured
        return {"configured": bool(value() if callable(value) else value), "error": ""}
    except Exception as error:      # the email module is optional for this page
        return {"configured": None, "error": error.__class__.__name__}


def _disk(path) -> dict:
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return {}
    free_gb = usage.free / 1024 ** 3
    return {"free_gb": round(free_gb, 1), "total_gb": round(usage.total / 1024 ** 3, 1),
            "used_pct": round((usage.total - usage.free) * 100 / usage.total) if usage.total else 0,
            "low": free_gb < LOW_DISK_GB}


def _background(service: DialoService, settings: Settings, planner) -> dict:
    last = getattr(planner, "last_run", None) if planner is not None else None
    when, run = (last if isinstance(last, tuple) and len(last) == 2 else (None, last))
    return {"planner_on": settings.plan_recordings, "planner_every_s": settings.plan_every_s,
            "planner_when": when, "planner_run": run,
            "analysis_on": settings.auto_analyze, "analysis_every_s": settings.auto_analyze_every_s,
            "analysis_busy": getattr(service, "busy_count", None),
            "analysis_failed": service.attempts.failed_since(datetime.now(timezone.utc) - RECENT_FAILURES),
            "mail": _mail_state()}


def health_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                  access: MeetingAccess, planner=None) -> APIRouter:
    router = APIRouter()

    @router.get("/admin/health", response_class=HTMLResponse)
    def health(request: Request):
        viewer = require(request, "users.manage")
        services = _services(settings)
        meeting = services[2]["body"]
        env = health_probe.engine_env(os.environ.get("DIALO_ENGINE_ENV_FILE", "").strip())
        return page(request, "health.html", services=services, capabilities=health_probe.capabilities(meeting),
                    pipeline=meeting.get("pipeline") if isinstance(meeting.get("pipeline"), dict) else {},
                    bot_image=env.get("BROWSER_IMAGE", ""), video=env.get("VEXA_VIDEO_RECORDING"),
                    env_configured=bool(os.environ.get("DIALO_ENGINE_ENV_FILE", "").strip()),
                    calendars=_calendars(accounts), background=_background(service, settings, planner),
                    bot_names=accounts.bot_name_report(),
                    disk=_disk(settings.data_dir), checked_at=datetime.now(timezone.utc),
                    missing_notes=missing_notes(service, accounts, access.privacy, viewer, settings.auto_analyze),
                    ops=health_ops.view(accounts, settings))      # setup, loops, notetakers (_health_ops.html)

    return router
