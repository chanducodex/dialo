"""Sign-in, sign-out and the Users admin page."""
from __future__ import annotations

import threading
import time
from collections import defaultdict, deque

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from dialo_intel.accounts import AccountError, Accounts, PermissionDenied, SignInError
from dialo_intel.config import Settings
from dialo_intel.engine_admin import EngineAdminError
from dialo_intel.users import ROLE_LABELS, ROLES
from dialo_intel.web_common import SESSION_COOKIE, Pages, go, require, safe_next

LOGIN_ATTEMPTS = 10                 # per address, per window
LOGIN_WINDOW_S = 300


class LoginLimiter:
    """A sliding window of sign-in attempts per client address."""

    def __init__(self, attempts: int = LOGIN_ATTEMPTS, window_s: int = LOGIN_WINDOW_S, max_keys: int = 5000) -> None:
        self.attempts, self.window_s, self.max_keys = attempts, window_s, max_keys
        self._seen: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, *keys: str, now: float | None = None) -> bool:
        """Count one attempt against every key (the client, the email); refuse if any is spent."""
        now = time.monotonic() if now is None else now
        with self._lock:
            if len(self._seen) > self.max_keys:
                self._prune(now)
            windows = [self._window(key, now) for key in keys]
            if any(len(w) >= self.attempts for w in windows):
                return False
            for window in windows:
                window.append(now)
            return True

    def _window(self, key: str, now: float) -> deque:
        seen = self._seen[key]
        while seen and now - seen[0] > self.window_s:
            seen.popleft()
        return seen

    def _prune(self, now: float) -> None:
        self._seen = defaultdict(deque, {k: v for k, v in self._seen.items() if v and now - v[-1] <= self.window_s})


def auth_router(accounts: Accounts, settings: Settings, page: Pages) -> APIRouter:
    router = APIRouter()
    limiter = LoginLimiter()

    def login_page(request: Request, error: str = "", next_path: str = "/", status_code: int = 200):
        domains = ", ".join("@" + d for d in settings.allowed_email_domains)
        extra = {"error": error} if error else {}
        return page(request, "login.html", status_code=status_code, next_path=next_path, domains=domains,
                    open_signup=settings.allow_registrations, first_run=accounts.needs_setup(),
                    setup_code_path=str(accounts.setup_code_path), **extra)

    @router.get("/login", response_class=HTMLResponse)
    def login_form(request: Request):
        if getattr(request.state, "user", None) is not None:
            return RedirectResponse(safe_next(request.query_params.get("next")), status_code=303)
        return login_page(request, next_path=safe_next(request.query_params.get("next")))

    @router.post("/login")
    def login(request: Request, email: str = Form(""), setup_code: str = Form(""),
              next_path: str = Form("/", alias="next")):
        target = safe_next(next_path)
        client = request.client.host if request.client else "?"
        if not limiter.allow(f"client:{client}", f"email:{email.strip().lower()[:254]}"):
            return login_page(request, "Too many sign-in attempts. Wait a few minutes.", target, 429)
        try:
            _user, token = accounts.sign_in(email, setup_code)
        except SignInError as error:
            return login_page(request, str(error), target, 400)
        except EngineAdminError as error:
            return login_page(request, str(error), target, 503)
        previous = request.cookies.get(SESSION_COOKIE)
        if previous:
            accounts.sign_out(previous)              # one browser, one session
        response = RedirectResponse(target, status_code=303)
        response.set_cookie(SESSION_COOKIE, token, max_age=settings.session_days * 86400, httponly=True,
                            samesite="lax", secure=settings.secure_cookies, path="/")
        return response

    @router.post("/logout")
    def logout(request: Request):
        accounts.sign_out(request.cookies.get(SESSION_COOKIE, ""))
        response = go("/login", message="You're signed out.")
        response.delete_cookie(SESSION_COOKIE, path="/")
        return response

    return router


def users_router(accounts: Accounts, page: Pages) -> APIRouter:
    router = APIRouter(prefix="/admin/users")

    def act(request: Request, action) -> RedirectResponse:
        actor = require(request, "users.manage")
        try:
            note = action(actor)
        except (AccountError, PermissionDenied, EngineAdminError) as error:
            return go("/admin/users", error=str(error))
        return go("/admin/users", message=note)

    @router.get("", response_class=HTMLResponse)
    def users(request: Request):
        actor = require(request, "users.manage")
        return page(request, "users.html", people=accounts.directory(actor), audit=accounts.audit(actor, 30),
                    roles=ROLES, role_labels=ROLE_LABELS, me=actor)

    @router.post("/invite")
    def invite(request: Request, email: str = Form(""), role: str = Form("member")):
        return act(request, lambda actor: f"Added {accounts.invite(actor, email, role).email}. "
                                          "They can sign in with that email now.")

    @router.post("/{user_id}/role")
    def role(request: Request, user_id: int, role: str = Form("")):
        return act(request, lambda actor: f"{accounts.set_role(actor, user_id, role).email} is now "
                                          f"{ROLE_LABELS.get(role, role)}.")

    @router.post("/{user_id}/active")
    def active(request: Request, user_id: int, active: str = Form("")):
        def run(actor):
            user = accounts.set_active(actor, user_id, active == "on")
            return f"{user.email} is turned {'on' if user.active else 'off'}."
        return act(request, run)

    @router.post("/{user_id}/bot-limit")
    def bot_limit(request: Request, user_id: int, limit: int = Form(...)):
        def run(actor):
            accounts.set_bot_limit(actor, user_id, limit)
            return f"Bot limit set to {limit}."
        return act(request, run)

    return router
