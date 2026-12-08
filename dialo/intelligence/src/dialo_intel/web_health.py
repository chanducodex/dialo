"""System health (admins): is the meeting engine up, what it can do, which bot image it runs, each person's
calendar sync, Dialo's own background work, and disk space. Probed on every page load; nothing writes."""
from __future__ import annotations

import os
import shutil
from datetime import datetime, timezone

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from dialo_intel import health_probe
from dialo_intel.accounts import Accounts
from dialo_intel.config import Settings
from dialo_intel.engine_client import EngineError, parse_time
from dialo_intel.service import DialoService
from dialo_intel.web_common import Pages, require
from dialo_intel.web_meetings import MeetingAccess

LOW_DISK_GB = 5


def _services(settings: Settings) -> list[dict]:
    targets = (("Meeting engine (gateway)", settings.engine_url),
               ("Account service", settings.engine_admin_url),
               ("Meeting service", health_probe.meeting_api_url(settings)))
    out = []
    for label, base in targets:
        report = health_probe.probe(base.rstrip("/") + "/health")
        out.append({"label": label, "probe": report, "body": report.body})
    return out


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
    rows = []
    for user in accounts.users.all():
        if not (user.active and user.engine_key):
            continue
        try:
            rows += _calendar_rows(user, accounts.engine_for(user))
        except EngineError as error:
            rows.append({"user": user, "connected": None, "calendar": "", "paused": False, "last_sync": None,
                         "error": error.__class__.__name__})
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
            "analysis_busy": getattr(service, "busy_count", None), "analysis_failed": len(service.last_error),
            "mail": _mail_state()}


def health_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                  access: MeetingAccess, planner=None) -> APIRouter:
    router = APIRouter()

    @router.get("/admin/health", response_class=HTMLResponse)
    def health(request: Request):
        require(request, "users.manage")
        services = _services(settings)
        meeting = services[2]["body"]
        env = health_probe.engine_env(os.environ.get("DIALO_ENGINE_ENV_FILE", "").strip())
        return page(request, "health.html", services=services, capabilities=health_probe.capabilities(meeting),
                    pipeline=meeting.get("pipeline") if isinstance(meeting.get("pipeline"), dict) else {},
                    bot_image=env.get("BROWSER_IMAGE", ""), video=env.get("VEXA_VIDEO_RECORDING"),
                    env_configured=bool(os.environ.get("DIALO_ENGINE_ENV_FILE", "").strip()),
                    calendars=_calendars(accounts), background=_background(service, settings, planner),
                    disk=_disk(settings.data_dir), checked_at=datetime.now(timezone.utc))

    return router
