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

from dialo_intel import meeting_view as view
from dialo_intel.config import Settings
from dialo_intel.users import User

HERE = Path(__file__).parent
SESSION_COOKIE = "dialo_session"
LOCAL_HOSTS = ("127.0.0.1", "localhost", "dialo.localhost")
SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'; default-src 'self'; img-src 'self' data:; "
                               "style-src 'self' 'unsafe-inline'; script-src 'self'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}
# The side menu: (path, label, icon, permission needed). Every signed-in page shows the same one.
MENU = (
    ("/", "Meetings", "meetings", None),
    ("/ask", "Ask AI", "ask", None),
    ("/calendar", "Calendar", "calendar", "calendar.own"),
    ("/digest", "Weekly digest", "digest", None),
    ("/connections", "Connections", "connections", None),
    ("/admin/users", "Users", "users", "users.manage"),
    ("/admin/live", "Live notetakers", "live", "users.manage"),
)
_BANNER_KEY = secrets.token_bytes(32)          # per process: old banner links simply stop showing


def _banner_sig(message: str, error: str) -> str:
    return hmac.new(_BANNER_KEY, f"{message}\x00{error}".encode("utf-8"), hashlib.sha256).hexdigest()[:24]


def go(path: str, message: str = "", error: str = "", anchor: str = "") -> RedirectResponse:
    """Redirect after a form post with a banner. The banner is signed, so a crafted link can't make
    Dialo show text it never wrote."""
    pairs = [(k, v) for k, v in (("message", message), ("error", error)) if v]
    if pairs:
        pairs.append(("sig", _banner_sig(message, error)))
    query = urlencode(pairs)
    return RedirectResponse(f"{path}{'?' + query if query else ''}{anchor}", status_code=303)


def banners(request: Request) -> tuple[str, str]:
    message = request.query_params.get("message", "")[:300]
    error = request.query_params.get("error", "")[:300]
    if (message or error) and hmac.compare_digest(request.query_params.get("sig", ""), _banner_sig(message, error)):
        return message, error
    return "", ""


def same_origin(request: Request, settings: Settings) -> bool:
    """Block cross-site form posts: the browser's Origin (or Referer) must be this app."""
    source = request.headers.get("origin") or request.headers.get("referer") or ""
    return urlparse(source).netloc in {f"{host}:{settings.port}" for host in (settings.host, *LOCAL_HOSTS)}


def safe_next(value: str | None) -> str:
    """Only same-site paths survive the sign-in round trip (no //host or /\\host open redirects)."""
    path = (value or "").strip()
    if not path.startswith("/") or path.startswith("//") or "\\" in path or any(ch.isspace() for ch in path):
        return "/"
    return path[:500]


def _is_here(path: str, item: str) -> bool:
    if item == "/":
        return path == "/" or path.startswith("/meetings")
    return path == item or path.startswith(item + "/") or path.startswith(item + "?")


def initials(user: User | None) -> str:
    if user is None:
        return ""
    parts = [p for p in user.display_name.replace(".", " ").replace("_", " ").split() if p]
    return ("".join(p[0] for p in parts[:2]) or user.email[:1]).upper()


def make_templates() -> Jinja2Templates:
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    templates.env.filters["pretty"] = lambda value: json.dumps(value, indent=2, ensure_ascii=False)
    # times are stored in UTC; show them in this machine's own time zone
    templates.env.filters["local"] = lambda dt, fmt="%d %b %Y, %H:%M": dt.astimezone().strftime(fmt) if dt else "—"
    templates.env.globals["initials"] = initials
    templates.env.filters["ago"] = view.ago
    templates.env.globals.update(duration=view.duration, status_label=view.status_label, status_tone=view.status_tone)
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
        menu = [{"path": p, "label": label, "icon": icon, "on": _is_here(request.url.path, p)}
                for p, label, icon, need in MENU if user is not None and (need is None or user.can(need))]
        context = {"message": message, "error": error, "user": user, "menu": menu, **context}
        return self.templates.TemplateResponse(request, name, context, status_code=status_code)
