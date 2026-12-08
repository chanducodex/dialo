"""Dialo web app: the frame (sessions, security headers, error pages) around the page routers.

Every page except sign-in needs a session. Dialo listens on this machine only; open it at
http://dialo.localhost:3220 so its session cookie isn't shared with other local apps.
"""
from __future__ import annotations

import logging
import threading
from contextlib import asynccontextmanager
from functools import partial
from urllib.parse import urlencode

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from dialo_intel.slow_requests import SlowRequests
from dialo_intel.accounts import Accounts, PermissionDenied
from dialo_intel.config import Settings
from dialo_intel.plan_store import PlanStore
from dialo_intel.scheduler import RecordingPlanner, planner_loop
from dialo_intel.send_guard import bell_resender
from dialo_intel.service import DialoService
from dialo_intel.web_auth import auth_router, users_router
from dialo_intel.web_passwords import password_router
from dialo_intel.web_calendar import calendar_router
from dialo_intel.web_common import (HERE, LOCAL_HOSTS, SECURITY_HEADERS, Pages, go, make_templates,
                                    same_origin)
from dialo_intel.web_connections import connections_router
from dialo_intel.web_live import live_router
from dialo_intel.web_live_feed import live_feed_router
from dialo_intel.web_profile import profile_router
from dialo_intel.web_meeting_tools import meeting_tools_router
from dialo_intel.web_meetings import MeetingAccess, clean_meeting_url, meetings_router
from dialo_intel.web_accounts import accounts_router
from dialo_intel.web_analytics import analytics_router
from dialo_intel.web_fields import fields_router
from dialo_intel.web_home import home_router
from dialo_intel.web_workspace import workspace_router
from dialo_intel.web_notify import notify_router
from dialo_intel.web_chat import chat_router
from dialo_intel.web_routines import build_runner, routines_router
from dialo_intel.routines import routines_loop
from dialo_intel.web_live_notes import build_live_notes_runner, live_notes_router
from dialo_intel.web_ai_settings import ai_settings_router
from dialo_intel.web_health import health_router
from dialo_intel.web_mcp import mcp_router
from dialo_intel.web_share import share_router
from dialo_intel.web_meeting_extras import meeting_extras_router
from dialo_intel.web_palette import palette_router
from dialo_intel.web_settings_hub import settings_hub_router
from dialo_intel.web_dictate import dictate_router
from dialo_intel.skills_store import SkillStore
from dialo_intel.web_skills import skills_router
from dialo_intel.web_comments import comments_router
from dialo_intel.web_notifications import build_notifier, notifications_router
from dialo_intel.web_week_story import week_story_router
from dialo_intel.web_writing import writing_router

__all__ = ["create_app", "clean_meeting_url"]
log = logging.getLogger("dialo.web")
BRAND_SVG = HERE.parents[2] / "brand" / "svg"          # dialo/brand/svg in the repo
STATIC = HERE / "static"
PUBLIC_PATHS = {"/login", "/healthz", "/favicon.ico", "/set-password", "/auth/microsoft/start",
                "/auth/microsoft/callback", "/auth/microsoft/setup"}
STATIC_PREFIXES = ("/brand/", "/static/")
PUBLIC_PREFIXES = ("/s/",)     # share links open without a session; the share routes check everything themselves


def _auto_analyze_loop(service: DialoService, accounts: Accounts, every_s: int, done: threading.Event) -> None:
    while not done.wait(every_s):
        try:
            service.analyze_pending(accounts.active_engines())
        except Exception as error:   # the loop must survive a stack restart
            log.warning("auto-analysis pass failed: %s", error, exc_info=True)


def _signed_out_response(request: Request) -> Response:
    if request.method == "GET":
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse("/login?" + urlencode({"next": target}), status_code=303)
    return go("/login", error="Your session ended. Sign in again.")


SLOW = SlowRequests()           # logs where every thread is when a request hangs (one per process)

def _lifespan(service: DialoService, accounts: Accounts, settings: Settings, planner: RecordingPlanner,
              routine_runner, live_runner):
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        loop_done = threading.Event()
        threading.Thread(target=SLOW.run, args=(loop_done,), daemon=True, name="dialo-slow-requests").start()
        if settings.auto_analyze:      # background work runs only in the real server (tests switch it off)
            threading.Thread(target=_auto_analyze_loop,
                             args=(service, accounts, settings.auto_analyze_every_s, loop_done),
                             daemon=True, name="dialo-auto-analyze").start()
            threading.Thread(target=routines_loop, args=(routine_runner, 60, loop_done),
                             daemon=True, name="dialo-routines").start()
            live_runner.resume()
        if settings.plan_recordings:
            threading.Thread(target=planner_loop, args=(planner, settings.plan_every_s, loop_done),
                             daemon=True, name="dialo-recording-planner").start()
        else:       # the planner was switched off: give recording back to the engine's own auto-join (once)
            threading.Thread(target=planner.hand_back, daemon=True, name="dialo-planner-handback").start()
        yield
        loop_done.set()
        live_runner.stop_all()

    return lifespan


def _install_guard(app: FastAPI, accounts: Accounts, settings: Settings) -> None:
    @app.middleware("http")
    async def guard(request: Request, call_next):
        if request.method == "POST" and not same_origin(request, settings):
            return JSONResponse({"error": "Cross-site request refused"}, status_code=403)
        path = request.url.path
        static = path.startswith(STATIC_PREFIXES)
        token = request.cookies.get(settings.session_cookie, "")
        request.state.user = None if static or not token else await run_in_threadpool(accounts.user_for_session, token)
        if request.state.user is None and not static and path not in PUBLIC_PATHS and not path.startswith(PUBLIC_PREFIXES):
            response = _signed_out_response(request)
        else:
            watched = None if static else SLOW.start(request.method, path)
            try:
                response = await call_next(request)
            finally:
                SLOW.end(watched)
        response.headers.update(SECURITY_HEADERS)
        if not static:
            response.headers["Cache-Control"] = "no-store"      # pages hold personal meeting data
        return response


def _install_error_pages(app: FastAPI, page: Pages) -> None:
    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, error: StarletteHTTPException):
        if error.status_code == 401:
            return _signed_out_response(request)
        problem = error.detail if error.status_code == 403 else "That page doesn't exist."
        return page(request, "error.html", status_code=error.status_code, problem=problem)

    @app.exception_handler(PermissionDenied)
    async def denied(request: Request, error: PermissionDenied):
        return page(request, "error.html", status_code=403, problem=str(error))


def create_app(service: DialoService, accounts: Accounts, settings: Settings,
               planner: RecordingPlanner | None = None) -> FastAPI:
    planner = planner or RecordingPlanner(accounts, PlanStore(settings.data_dir / "dialo.db"), settings)
    access = MeetingAccess(service, accounts)
    routine_runner = build_runner(service, accounts, settings, access)
    live_runner = build_live_notes_runner(service, accounts, settings)
    app = FastAPI(title="Dialo", lifespan=_lifespan(service, accounts, settings, planner, routine_runner, live_runner),
                  docs_url=None, redoc_url=None, openapi_url=None)
    # DNS-rebinding guard: a page that rebinds its own domain to 127.0.0.1 is refused by Host
    hosts = sorted({*LOCAL_HOSTS, *([settings.public_host] if settings.public_host else [])})
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)
    page = Pages(make_templates())
    if BRAND_SVG.exists():
        app.mount("/brand", StaticFiles(directory=str(BRAND_SVG)), name="brand")
    app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")
    _install_guard(app, accounts, settings)
    _install_error_pages(app, page)

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return RedirectResponse("/brand/dialo-icon-small.svg", status_code=301)

    app.include_router(auth_router(accounts, settings, page))
    app.include_router(users_router(accounts, page, settings))
    app.include_router(password_router(accounts, settings, page))
    app.include_router(calendar_router(accounts, settings, page, planner))
    app.include_router(connections_router(accounts, settings, page))
    app.include_router(profile_router(accounts, page))
    app.include_router(live_router(accounts, page))
    notifier = build_notifier(service, accounts, settings, access)     # the bell: mentions, comments, shares, reports
    app.include_router(notifications_router(service, accounts, settings, page, access, notifier))
    app.include_router(comments_router(service, accounts, settings, page, access, notifier))
    skills = SkillStore(settings.data_dir / "dialo.db")      # "/" skills: their page, and the Ask boxes
    app.include_router(skills_router(service, accounts, settings, page, access, skills))
    app.include_router(meeting_tools_router(service, accounts, page, access, skills=skills))
    resender = bell_resender(settings.data_dir)     # one per app, so "one resend per meeting" spans every send route
    for feature in (accounts_router, analytics_router, notify_router, fields_router, workspace_router, chat_router,
                    ai_settings_router, mcp_router, share_router, partial(meeting_extras_router, resender=resender),
                    palette_router, dictate_router, settings_hub_router, writing_router, week_story_router):
        app.include_router(feature(service, accounts, settings, page, access))
    app.include_router(routines_router(service, accounts, settings, page, access, routine_runner))
    app.include_router(live_notes_router(service, accounts, settings, page, access, live_runner))
    app.include_router(health_router(service, accounts, settings, page, access, planner=planner))
    app.include_router(home_router(service, accounts, settings, page, access, planner))
    app.include_router(live_feed_router(access))             # the transcript in real time while live
    app.include_router(meetings_router(service, accounts, settings, page, access, planner, resender=resender))
    return app
