"""Dialo web app: the frame (sessions, security headers, error pages) around the page routers.

Every page except sign-in needs a session. Dialo listens on this machine only; open it at
http://dialo.localhost:3220 so its session cookie isn't shared with other local apps.
"""
from __future__ import annotations

import logging
import threading
from contextlib import asynccontextmanager
from urllib.parse import urlencode

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from dialo_intel.accounts import Accounts, PermissionDenied
from dialo_intel.config import Settings
from dialo_intel.plan_store import PlanStore
from dialo_intel.scheduler import RecordingPlanner, planner_loop
from dialo_intel.service import DialoService
from dialo_intel.web_auth import auth_router, users_router
from dialo_intel.web_calendar import calendar_router
from dialo_intel.web_common import (HERE, LOCAL_HOSTS, SECURITY_HEADERS, SESSION_COOKIE, Pages, go, make_templates,
                                    same_origin)
from dialo_intel.web_connections import connections_router
from dialo_intel.web_live import live_router
from dialo_intel.web_profile import profile_router
from dialo_intel.web_meeting_tools import meeting_tools_router
from dialo_intel.web_meetings import MeetingAccess, clean_meeting_url, meetings_router

__all__ = ["create_app", "clean_meeting_url"]
log = logging.getLogger("dialo.web")
BRAND_SVG = HERE.parents[2] / "brand" / "svg"          # dialo/brand/svg in the repo
STATIC = HERE / "static"
PUBLIC_PATHS = {"/login", "/healthz", "/favicon.ico"}
STATIC_PREFIXES = ("/brand/", "/static/")


def _auto_analyze_loop(service: DialoService, accounts: Accounts, every_s: int, done: threading.Event) -> None:
    while not done.wait(every_s):
        try:
            service.analyze_pending(accounts.active_engines())
        except Exception as error:   # the loop must survive a stack restart
            log.warning("auto-analysis pass failed: %s", error)


def _signed_out_response(request: Request) -> Response:
    if request.method == "GET":
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse("/login?" + urlencode({"next": target}), status_code=303)
    return go("/login", error="Your session ended. Sign in again.")


def _lifespan(service: DialoService, accounts: Accounts, settings: Settings, planner: RecordingPlanner):
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        loop_done = threading.Event()
        if settings.auto_analyze:
            threading.Thread(target=_auto_analyze_loop,
                             args=(service, accounts, settings.auto_analyze_every_s, loop_done),
                             daemon=True, name="dialo-auto-analyze").start()
        if settings.plan_recordings:
            threading.Thread(target=planner_loop, args=(planner, settings.plan_every_s, loop_done),
                             daemon=True, name="dialo-recording-planner").start()
        yield
        loop_done.set()

    return lifespan


def _install_guard(app: FastAPI, accounts: Accounts, settings: Settings) -> None:
    @app.middleware("http")
    async def guard(request: Request, call_next):
        if request.method == "POST" and not same_origin(request, settings):
            return JSONResponse({"error": "Cross-site request refused"}, status_code=403)
        path = request.url.path
        static = path.startswith(STATIC_PREFIXES)
        token = request.cookies.get(SESSION_COOKIE, "")
        request.state.user = None if static or not token else await run_in_threadpool(accounts.user_for_session, token)
        if request.state.user is None and not static and path not in PUBLIC_PATHS:
            response = _signed_out_response(request)
        else:
            response = await call_next(request)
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
    app = FastAPI(title="Dialo", lifespan=_lifespan(service, accounts, settings, planner),
                  docs_url=None, redoc_url=None, openapi_url=None)
    # DNS-rebinding guard: a page that rebinds its own domain to 127.0.0.1 is refused by Host
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(LOCAL_HOSTS))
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
    app.include_router(users_router(accounts, page))
    app.include_router(calendar_router(accounts, settings, page, planner))
    app.include_router(connections_router(accounts, settings, page))
    app.include_router(profile_router(accounts, page))
    app.include_router(live_router(accounts, page))
    access = MeetingAccess(service, accounts)
    app.include_router(meeting_tools_router(service, accounts, page, access))
    app.include_router(meetings_router(service, accounts, settings, page, access, planner))
    return app
