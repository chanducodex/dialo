"""Shared web helpers: the app's menu, signed banner messages, the same-origin check, templates and
security headers."""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from pathlib import Path
from urllib.parse import urlencode, urlparse

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from jinja2 import pass_context

from dialo_intel import meeting_view as view
from dialo_intel.chat_view import answer_html, seconds_at
from dialo_intel.engine_client import platform_name
from dialo_intel.config import Settings
from dialo_intel.user_tz import format_local, request_zone, server_zone
from dialo_intel.users import User

HERE = Path(__file__).parent
BRAND_DIR = HERE.parents[2] / "brand" / "svg"          # dialo/brand/svg, served at /brand
SESSION_COOKIE = "dialo_session"
LOCAL_HOSTS = ("127.0.0.1", "localhost", "dialo.localhost")
SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'; default-src 'self'; img-src 'self' data:; "
                               "style-src 'self' 'unsafe-inline'; script-src 'self'; form-action 'self'; "
                               "base-uri 'none'; object-src 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Permissions-Policy": "microphone=(self), camera=(), geolocation=()",      # dictation needs the microphone
}
# The side menu, the same on every signed-in page: (path, label, icon, permission needed, section).
# Section "" is the everyday menu; "More" is the group of occasional tools, folded until opened; "Settings" is the one
# entry for the Settings hub, which links every settings page (SETTINGS below).
MENU = (
    ("/home", "Home", "home", None, ""),
    ("/", "Meetings", "meetings", None, ""),
    ("/chat", "Dialo AI", "ask", None, ""),
    ("/accounts", "Accounts", "accounts", None, ""),
    ("/analytics", "Dashboard", "analytics", None, ""),
    ("/calendar", "Calendar", "calendar", "calendar.own", "More"),
    ("/digest", "Weekly digest", "digest", None, "More"),
    ("/routines", "Routines", "routines", None, "More"),
    ("/workspace", "Workspace", "workspace", None, "More"),
    ("/skills", "Skills", "skills", None, "More"),
    ("/emails", "Emails", "mail", None, "More"),
    ("/playlists", "Playlists", "play", None, "More"),
    ("/settings", "Settings", "settings", None, "Settings"),
)
# Pages that belong to a menu entry without a menu line of their own: the entry is marked while they are open.
MENU_ALSO = {
    "/": ("/search", "/plan"),
    "/chat": ("/ask",),
    "/settings": ("/connections", "/admin", "/profile", "/account/password"),
}
HUBS = ("/settings",)          # entries whose pages show "Settings / page" in the header
# The Settings hub: (path, label, icon, permission needed, group, what it is for). A card shows only to people who
# hold the permission its page checks, so admins see the Admin group and nobody else does.
SETTINGS = (
    ("/profile", "Profile", "user", None, "personal", "Your name, notetaker limit and webhook"),
    ("/connections", "Connections", "connections", None, "personal",
     "Notetaker, calendar, email, Dialo AI, dictation, HubSpot and sign-in, and how each is doing"),
    ("/calendar", "Calendar and recording rule", "calendar", "calendar.own", "personal",
     "Your calendars, and which meetings the notetaker joins"),
    ("/emails#preferences", "Emails you receive", "mail", None, "personal",
     "Recaps, notes before customer calls, weekly emails, and your follow-up template"),
    ("/settings/mcp", "MCP", "mcp", None, "personal", "Use your meetings from Claude, Cursor or VS Code"),
    ("/admin/users", "Users", "users", "users.manage", "admin", "Invite people, set roles and notetaker limits"),
    ("/admin/live", "Live notetakers", "live", "users.manage", "admin", "Every notetaker in a meeting right now"),
    ("/settings/context", "Company context", "file", "users.manage", "admin",
     "What you sell, your meeting types and what their notes cover, and names transcription should know"),
    ("/settings/fields", "AI fields", "fields", "users.manage", "admin",
     "What the AI pulls from every meeting, and the HubSpot property each answer fills"),
    ("/settings/trackers", "Trackers", "filter", "users.manage", "admin",
     "Competitors, pricing and objections to follow across calls, alerts and live cue cards"),
    ("/settings/ai", "AI models", "ai", "users.manage", "admin", "Which Claude model does each job, and its time limit"),
    ("/admin/health", "System health", "health", "users.manage", "admin",
     "Meeting engine, background work, disk space and calendar sync"),
    ("/admin/audit", "Audit log", "history", "users.manage", "admin", "Who opened, played, exported, shared or changed what"),
    ("/settings/alerts", "Deal warnings and Teams", "bell", "users.manage", "admin",
     "Warnings when a deal turns risky, and recaps and warnings posted to a Teams channel"),
    ("/settings/recording-policy", "Recording policy", "video-off", "users.manage", "admin",
     "Which meetings are recorded, which never are, and the notice guests get"),
    ("/settings/retention", "Data retention", "clock", "users.manage", "admin",
     "How long recordings, transcripts and notes are kept, and legal holds"),
)
SETTINGS_GROUPS = (("personal", "Your settings"), ("admin", "Admin"))
_BANNER_KEY = secrets.token_bytes(32)          # per process: old banner links simply stop showing


def _banner_sig(message: str, error: str) -> str:
    return hmac.new(_BANNER_KEY, f"{message}\x00{error}".encode("utf-8"), hashlib.sha256).hexdigest()[:24]


async def relay_bytes(body):
    """Stream a (blocking) byte iterator to the browser, then close it, always: when the response ends and when the
    viewer goes away part-way (browsers drop range requests all the time while a video plays). Reading and closing
    run in worker threads; the close is shielded so a cancelled response still hands its connection back."""
    import anyio
    from starlette.concurrency import run_in_threadpool

    chunks = iter(body)
    try:
        while True:
            chunk = await run_in_threadpool(next, chunks, None)
            if chunk is None:
                break
            yield chunk
    finally:
        closing = getattr(body, "close", None)
        if closing is not None:
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(closing)


def go(path: str, message: str = "", error: str = "", anchor: str = "") -> RedirectResponse:
    """Redirect after a form post with a banner. The banner is signed, so a crafted link can't make
    Dialo show text it never wrote."""
    pairs = [(k, v) for k, v in (("message", message), ("error", error)) if v]
    if pairs:
        pairs.append(("sig", _banner_sig(message, error)))
    query = urlencode(pairs)
    joiner = "&" if "?" in path else "?"          # a path that already has a query keeps it
    return RedirectResponse(f"{path}{joiner + query if query else ''}{anchor}", status_code=303)


def banners(request: Request) -> tuple[str, str]:
    message = request.query_params.get("message", "")[:300]
    error = request.query_params.get("error", "")[:300]
    if (message or error) and hmac.compare_digest(request.query_params.get("sig", ""), _banner_sig(message, error)):
        return message, error
    return "", ""


def same_origin(request: Request, settings: Settings) -> bool:
    """Block cross-site form posts: the browser's Origin (or Referer) must be this app."""
    source = request.headers.get("origin") or request.headers.get("referer") or ""
    allowed = {f"{host}:{settings.port}" for host in (settings.host, *LOCAL_HOSTS)} | {settings.public_origin}
    return urlparse(source).netloc.lower() in allowed


HOME = "/home"                 # where people land after signing in


def safe_next(value: str | None) -> str:
    """Only same-site paths survive the sign-in round trip (no //host or /\\host open redirects)."""
    path = (value or "").strip()
    if not path.startswith("/") or path.startswith("//") or "\\" in path or any(ch.isspace() for ch in path):
        return HOME
    return HOME if path == "/" else path[:500]


def _under(path: str, item: str) -> bool:
    return path == item or path.startswith(item + "/") or path.startswith(item + "?")


def _is_here(path: str, item: str) -> bool:
    if item == "/" and (path == "/" or path.startswith("/meetings")):
        return True
    return (item != "/" and _under(path, item)) or any(_under(path, also) for also in MENU_ALSO.get(item, ()))


def settings_items(user: User) -> list[dict]:
    """The Settings hub's cards this person may open, in hub order."""
    items = []
    for path, label, icon, need, group, about in SETTINGS:
        if need is not None and not user.can(need):
            continue
        if path == "/profile" and user.can("users.manage"):          # API keys are on Profile, for admins
            label, about = "Profile and API keys", about + ", and API keys for scripts and MCP"
        items.append({"path": path, "label": label, "icon": icon, "group": group, "about": about})
    return items


def settings_groups(user: User) -> list[dict]:
    items = settings_items(user)
    groups = [{"key": key, "title": title, "cards": [i for i in items if i["group"] == key]}
              for key, title in SETTINGS_GROUPS]
    return [g for g in groups if g["cards"]]


def initials(user: User | None) -> str:
    if user is None:
        return ""
    parts = [p for p in user.display_name.replace(".", " ").replace("_", " ").split() if p]
    return ("".join(p[0] for p in parts[:2]) or user.email[:1]).upper()


def asset_version(folders: tuple[Path, ...] = (HERE / "static", BRAND_DIR)) -> str:
    """A short fingerprint of the CSS, JS and brand files (name, size, modified time). Asset links carry it as
    ?v=..., so a browser fetches the new files after every update instead of a stale cached copy."""
    digest = hashlib.sha1()
    for folder in folders:
        if not folder.exists():
            continue
        for path in sorted(p for p in folder.rglob("*") if p.is_file()):
            stat = path.stat()
            digest.update(f"{path.relative_to(folder)}:{stat.st_size}:{stat.st_mtime_ns}".encode("utf-8"))
    return digest.hexdigest()[:10]


@pass_context
def local_time(context, value, fmt: str = "%d %b %Y, %H:%M", missing: str = "—") -> str:
    """A stored time (UTC) in the reader's own time zone, for templates: {{ when|local("%H:%M") }}."""
    request = context.get("request")
    return format_local(value, request_zone(request) if request is not None else server_zone(), fmt, missing)


def reader_dated(title_of):
    """A meeting-title helper for templates (`title_of(item, tz)`) that dates an untitled meeting in the reader's
    own time zone, as |local shows times."""
    @pass_context
    def title(context, item) -> str:
        request = context.get("request")
        return title_of(item, request_zone(request) if request is not None else server_zone())
    return title


def score_tone(score) -> str:
    """The one colour scale for every lead score pill: hot from 70, warn from 40, bad below."""
    try:
        value = float(score)
    except (TypeError, ValueError):
        return ""
    return "hot" if value >= 70 else "warn" if value >= 40 else "bad"


def make_templates() -> Jinja2Templates:
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    templates.env.globals["asset_v"] = asset_version()      # computed once, when the app starts
    templates.env.filters["pretty"] = lambda value: json.dumps(value, indent=2, ensure_ascii=False)
    templates.env.filters["local"] = local_time
    templates.env.globals["initials"] = initials
    templates.env.filters["ago"] = view.ago
    templates.env.filters["platform_name"] = platform_name      # "google_meet" -> "Google Meet"
    # a Claude answer as safe, formatted HTML, and "[03:12]" -> 192 for links to the moment (globals, so a template
    # can check `is defined` and still render on a server started before they existed)
    templates.env.globals.update(answer_html=answer_html, seconds_at=seconds_at)
    templates.env.globals.update(duration=view.duration, status_label=view.status_label, status_tone=view.status_tone,
                                 minutes_since=view.minutes_since, meeting_title=reader_dated(view.stored_title))
    templates.env.globals["ref_title"] = reader_dated(view.ref_title)    # a MeetingRef's title, never the engine's id
    templates.env.globals["row_title"] = reader_dated(lambda row, tz: view.row_title(row, None, tz))   # an engine row's
    templates.env.globals["score_tone"] = score_tone
    return templates


def current_user(request: Request) -> User:
    user = getattr(request.state, "user", None)
    if user is None:
        raise HTTPException(status_code=401)
    return user


def require(request: Request, permission: str) -> User:
    user = current_user(request)
    if not user.can(permission):
        raise HTTPException(status_code=403, detail="You don't have access to that.")
    return user


class Pages:
    """Render a template inside the app's frame: side menu, header with the signed-in person, banners."""

    def __init__(self, templates: Jinja2Templates) -> None:
        self.templates = templates

    def __call__(self, request: Request, name: str, status_code: int = 200, **context) -> HTMLResponse:
        message, error = banners(request)
        user = getattr(request.state, "user", None)
        here = request.url.path
        menu = [{"path": p, "label": label, "icon": icon, "section": section, "on": _is_here(here, p),
                 "crumb": p in HUBS and here != p and _is_here(here, p)}
                for p, label, icon, need, section in MENU if user is not None and (need is None or user.can(need))]
        context = {"message": message, "error": error, "user": user, "menu": menu,
                   "settings_pages": settings_items(user) if user is not None else [], **context}
        return self.templates.TemplateResponse(request, name, context, status_code=status_code)
