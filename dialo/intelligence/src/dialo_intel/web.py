"""Dialo web app (local only): meetings, AI meeting reports, HubSpot sync and the weekly digest."""
from __future__ import annotations

import json
import logging
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlencode, urlparse, urlunparse

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.trustedhost import TrustedHostMiddleware

from dialo_intel.config import Settings
from dialo_intel.digest import build_digest
from dialo_intel.hubspot import valid_deal_id
from dialo_intel.service import DialoService, is_settled
from dialo_intel.transcript import render_for_prompt
from dialo_intel.engine_client import EngineError, meeting_ref

log = logging.getLogger("dialo.web")
HERE = Path(__file__).parent
BRAND_SVG = HERE.parents[2] / "brand" / "svg"          # dialo/brand/svg in the repo
ALLOWED_MEETING_HOSTS = ("teams.microsoft.com", "teams.live.com", "teams.cloud.microsoft", "meet.google.com", "zoom.us")
MAX_TRANSCRIPT_LINES_ON_PAGE = 1500
LIVE_STATES = {"requested", "joining", "awaiting_admission", "active", "stopping"}
SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'; default-src 'self'; img-src 'self' data:; "
                               "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'",
    "X-Content-Type-Options": "nosniff",
}


def _go(path: str, message: str = "", error: str = "", anchor: str = "") -> RedirectResponse:
    """Redirect after a form post, with an URL-encoded banner message."""
    query = urlencode({k: v for k, v in (("message", message), ("error", error)) if v})
    return RedirectResponse(f"{path}{'?' + query if query else ''}{anchor}", status_code=303)


def _same_origin(request: Request, settings: Settings) -> bool:
    """Block cross-site form posts: the browser's Origin (or Referer) must be this app."""
    source = request.headers.get("origin") or request.headers.get("referer") or ""
    host = urlparse(source).netloc
    return host in {f"{settings.host}:{settings.port}", f"localhost:{settings.port}", f"127.0.0.1:{settings.port}"}


def clean_meeting_url(url: str) -> str | None:
    """The meeting link rebuilt from its parsed parts, or None unless it is a plain https link to
    Teams, Google Meet or Zoom (no credentials, ports or backslash tricks)."""
    raw = url.strip()
    if not raw or "\\" in raw or any(ch.isspace() for ch in raw):
        return None
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if (parsed.scheme != "https" or "@" in parsed.netloc or parsed.port is not None
            or not any(host == h or host.endswith("." + h) for h in ALLOWED_MEETING_HOSTS)):
        return None
    return urlunparse(("https", host, parsed.path, "", parsed.query, ""))


def _auto_analyze_loop(service: DialoService, every_s: int, stop: threading.Event) -> None:
    while not stop.wait(every_s):
        try:
            service.analyze_pending()
        except Exception as error:   # the loop must survive a stack restart
            log.warning("auto-analysis pass failed: %s", error)


def create_app(service: DialoService, settings: Settings) -> FastAPI:
    stop = threading.Event()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if settings.auto_analyze:
            threading.Thread(target=_auto_analyze_loop, args=(service, settings.auto_analyze_every_s, stop),
                             daemon=True, name="dialo-auto-analyze").start()
        yield
        stop.set()

    app = FastAPI(title="Dialo", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    # DNS-rebinding guard: a page that rebinds its own domain to 127.0.0.1 is refused by Host
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    templates.env.filters["pretty"] = lambda value: json.dumps(value, indent=2, ensure_ascii=False)
    # times are stored in UTC; show them in this laptop's own time zone
    templates.env.filters["local"] = lambda dt, fmt="%d %b %Y, %H:%M": dt.astimezone().strftime(fmt) if dt else "—"
    if BRAND_SVG.exists():
        app.mount("/brand", StaticFiles(directory=str(BRAND_SVG)), name="brand")

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if request.method == "POST" and not _same_origin(request, settings):
            return JSONResponse({"error": "Cross-site request refused"}, status_code=403)
        response = await call_next(request)
        response.headers.update(SECURITY_HEADERS)
        return response

    def page(request: Request, name: str, **context) -> HTMLResponse:
        context.setdefault("message", request.query_params.get("message", "")[:300])
        context.setdefault("error", request.query_params.get("error", "")[:300])
        return templates.TemplateResponse(request, name, context)

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        rows, problem = [], ""
        try:
            rows = service.engine.meetings(limit=50)
        except EngineError as error:
            problem = str(error)
        analyses = {str(a.meeting.meeting_id): a for a in service.store.all()}
        meetings = [{"row": r, "ref": meeting_ref(r), "analysis": analyses.get(str(r.get("id"))),
                     "busy": service.is_busy(int(r["id"])) if r.get("id") is not None else False}
                    for r in rows if r.get("id") is not None]
        return page(request, "index.html", meetings=meetings, problem=problem, bot_name=settings.bot_name,
                    hubspot_live=bool(settings.hubspot_token))

    @app.post("/join")
    def join(meeting_url: str = Form(...)):
        url = clean_meeting_url(meeting_url)
        if url is None:
            return _go("/", error="That is not a Teams, Google Meet or Zoom meeting link.")
        try:
            service.engine.send_bot(url, settings.bot_name)
        except EngineError as error:
            return _go("/", error=str(error))
        return _go("/", message=f"{settings.bot_name} is on its way. Admit it from the lobby.")

    @app.get("/meetings/{meeting_id}", response_class=HTMLResponse)
    def meeting(request: Request, meeting_id: int):
        try:
            row = service.engine.meeting(meeting_id)
            ref = meeting_ref(row)
            source, lines = service.transcript(meeting_id, settled=is_settled(row))
        except EngineError as error:
            return page(request, "error.html", problem=str(error))
        shown = lines[:MAX_TRANSCRIPT_LINES_ON_PAGE]
        try:
            recording = service.engine.recording_for(meeting_id)
        except EngineError:
            recording = None
        status = (row.get("status") or "").lower()
        return page(request, "meeting.html", ref=ref, stored=service.store.get(meeting_id), source=source,
                    status=status, live=status in LIVE_STATES, recording=recording,
                    lines=lines, transcript_text=render_for_prompt(shown), transcript_cut=len(lines) > len(shown),
                    busy=service.is_busy(meeting_id), failure=service.last_error.get(meeting_id, ""),
                    sync=service.store.last_sync(meeting_id), hubspot_live=bool(settings.hubspot_token))

    @app.get("/meetings/{meeting_id}/recording")
    def recording(request: Request, meeting_id: int):
        try:
            found = service.engine.recording_for(meeting_id)
            if not found:
                return Response("No recording for this meeting.", status_code=404)
            status, headers, body = service.engine.media(found["id"], found["media_id"], request.headers.get("range"))
        except EngineError as error:
            return Response(str(error), status_code=502)
        return StreamingResponse(body, status_code=status, headers=headers,
                                 media_type=headers.get("content-type", "audio/webm"))

    @app.post("/meetings/{meeting_id}/stop")
    def stop(meeting_id: int):
        try:
            ref = meeting_ref(service.engine.meeting(meeting_id))
            service.engine.stop_bot(ref.platform, ref.native_id)
        except EngineError as error:
            return _go(f"/meetings/{meeting_id}", error=str(error))
        return _go(f"/meetings/{meeting_id}", message=f"{settings.bot_name} is leaving the meeting.")

    @app.post("/meetings/{meeting_id}/analyze")
    def analyze(meeting_id: int):
        if service.is_busy(meeting_id):
            return _go(f"/meetings/{meeting_id}", message="Already analysing this meeting.")
        service.analyze_in_background(meeting_id)
        return _go(f"/meetings/{meeting_id}", message="Analysing with Claude: this takes about a minute.")

    @app.post("/meetings/{meeting_id}/hubspot")
    def hubspot(meeting_id: int, deal_id: str = Form(""), action: str = Form("preview")):
        live = action == "send"
        if live and not settings.hubspot_token:
            return _go(f"/meetings/{meeting_id}", error="Set HUBSPOT_TOKEN to send to HubSpot.")
        deal = deal_id.strip()
        if deal and not valid_deal_id(deal):
            return _go(f"/meetings/{meeting_id}", error="The HubSpot deal ID is digits only.")
        try:
            outcome = service.hubspot(meeting_id, deal or None, live)
        except (RuntimeError, ValueError) as error:
            return _go(f"/meetings/{meeting_id}", error=str(error), anchor="#hubspot")
        failed = live and any(not r.get("ok") for r in outcome["results"] or [])
        note = ("HubSpot rejected a step; see below." if failed else
                "Sent to HubSpot." if live else "Preview ready: nothing was sent.")
        return _go(f"/meetings/{meeting_id}", message=note, anchor="#hubspot")

    @app.post("/hubspot/setup")
    def hubspot_setup():
        try:
            results = service.hubspot_setup()
        except RuntimeError as error:
            return _go("/", error=str(error))
        failed = [r for r in results if not r.get("ok")]
        return _go("/", error="HubSpot setup failed; see the Dialo log.") if failed else \
            _go("/", message="Dialo fields are set up in HubSpot.")

    @app.get("/digest", response_class=HTMLResponse)
    def digest(request: Request):
        return page(request, "digest.html", digest=build_digest(service.store.all()))

    return app
