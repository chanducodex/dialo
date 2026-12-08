"""Sign-in (email + password, and Microsoft when it's set up), sign-out, and the Users admin page."""
from __future__ import annotations

import logging
import threading
import time
from collections import defaultdict, deque

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from dialo_intel.account_auth import ASK_FOR_ACCESS, SignUpNeeded, SignUpRefused
from dialo_intel.accounts import AccountError, Accounts, PermissionDenied, SignInError
from dialo_intel.config import Settings
from dialo_intel.engine_admin import EngineAdminError
from dialo_intel.ms_auth import FlowStore, MicrosoftSignIn, MicrosoftSignInError
from dialo_intel.users import ROLE_LABELS, ROLES
from dialo_intel.web_common import Pages, go, require, safe_next
from dialo_intel.web_passwords import link_url, mail_link

FAILED_PER_EMAIL = 10               # failed sign-ins per email, per window (passwords.py also locks the email)
FAILED_PER_ADDRESS = 100            # failed sign-ins per client address, per window: a whole office shares one
MICROSOFT_STARTS = 300              # Microsoft sign-ins started per client address, per window
LOGIN_WINDOW_S = 300
FLOW_COOKIE_AGE_S = 600
TOO_MANY = "Too many sign-in attempts. Wait a few minutes."
SIGNED_UP = ("Someone, hopefully you, asked to join Dialo with this address. If it wasn't you, ignore this email: "
             "without this link nobody can choose a password for it.")
MAIL_FAILED = "Dialo couldn't send the email. Ask a Dialo admin for a set-password link."
log = logging.getLogger("dialo.auth")


def mail_ready() -> bool:
    """Whether Dialo can send email. Open sign-up needs it: its set-password link must reach the mailbox."""
    from dialo_intel.mailer import load_mail_config
    return load_mail_config().configured


class LoginLimiter:
    """A sliding window per key: `failed` counts a failure, `blocked` reads, `allow` counts every request."""

    def __init__(self, attempts: int = FAILED_PER_EMAIL, window_s: int = LOGIN_WINDOW_S, max_keys: int = 5000) -> None:
        self.attempts, self.window_s, self.max_keys = attempts, window_s, max_keys
        self._seen: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, *keys: str, now: float | None = None) -> bool:
        """Count one attempt against every key; refuse (counting nothing) if any is spent."""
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

    def blocked(self, *keys: str, now: float | None = None) -> bool:
        """Whether any key has spent its window (reading never adds a key)."""
        now = time.monotonic() if now is None else now
        with self._lock:
            return any(len(self._window(key, now)) >= self.attempts for key in keys if key in self._seen)

    def failed(self, *keys: str, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        with self._lock:
            if len(self._seen) > self.max_keys:
                self._prune(now)
            for key in keys:
                self._window(key, now).append(now)

    def _window(self, key: str, now: float) -> deque:
        seen = self._seen[key]
        while seen and now - seen[0] > self.window_s:
            seen.popleft()
        return seen

    def _prune(self, now: float) -> None:
        self._seen = defaultdict(deque, {k: v for k, v in self._seen.items() if v and now - v[-1] <= self.window_s})


class SignInGuard:
    """Separate buckets: failed sign-ins per client address and per email (a success never counts, so colleagues
    behind one office address don't use each other's allowance up), and Microsoft sign-ins started per address."""

    def __init__(self) -> None:
        self.addresses, self.emails = LoginLimiter(FAILED_PER_ADDRESS), LoginLimiter(FAILED_PER_EMAIL)
        self.starts = LoginLimiter(MICROSOFT_STARTS)

    def blocked(self, client: str, email: str = "") -> bool:
        return self.addresses.blocked(client) or (bool(email) and self.emails.blocked(email))

    def failed(self, client: str, email: str = "") -> None:
        self.addresses.failed(client)
        if email:
            self.emails.failed(email)


def microsoft_for(settings: Settings) -> MicrosoftSignIn | None:
    return MicrosoftSignIn(settings, FlowStore(settings.data_dir / "dialo.db")) if settings.microsoft_configured else None


def _client(request: Request) -> str:
    return request.client.host if request.client else "?"


def auth_router(accounts: Accounts, settings: Settings, page: Pages,
                microsoft: MicrosoftSignIn | None = None) -> APIRouter:
    router = APIRouter()
    guard = SignInGuard()
    microsoft = microsoft or microsoft_for(settings)
    flow_cookie, pending_cookie = f"{settings.session_cookie}_ms", f"{settings.session_cookie}_setup"

    def login_page(request: Request, error: str = "", next_path: str = "/", status_code: int = 200,
                   message: str = ""):
        domains = ", ".join("@" + d for d in settings.allowed_email_domains)
        extra = {key: value for key, value in (("error", error), ("message", message)) if value}
        return page(request, "login.html", status_code=status_code, next_path=next_path, domains=domains,
                    open_signup=settings.allow_registrations, first_run=accounts.needs_setup(),
                    setup_code_path=str(accounts.setup_code_path), microsoft=microsoft is not None,
                    ms_logout_url=microsoft.logout_url if microsoft else "", **extra)

    def signed_in(request: Request, token: str, target: str) -> RedirectResponse:
        previous = request.cookies.get(settings.session_cookie)
        if previous:
            accounts.sign_out(previous)              # one browser, one session
        response = RedirectResponse(target, status_code=303)
        response.set_cookie(settings.session_cookie, token, max_age=settings.session_days * 86400, httponly=True,
                            samesite="lax", secure=settings.cookie_secure, path="/")
        return response

    @router.get("/login", response_class=HTMLResponse)
    def login_form(request: Request):
        if getattr(request.state, "user", None) is not None:
            return RedirectResponse(safe_next(request.query_params.get("next")), status_code=303)
        return login_page(request, next_path=safe_next(request.query_params.get("next")))

    @router.post("/login")
    def login(request: Request, email: str = Form(""), password: str = Form(""), setup_code: str = Form(""),
              next_path: str = Form("/", alias="next")):
        target, client, who = safe_next(next_path), _client(request), email.strip().lower()[:254]
        if guard.blocked(client, who):
            return login_page(request, TOO_MANY, target, 429)
        try:
            if accounts.needs_setup():
                _user, token = accounts.first_admin(email, password, setup_code)
            else:
                _user, token = accounts.sign_in_password(email, password)
        except SignUpNeeded as wanted:
            guard.failed(client, who)                # not a sign-in: sign-ups are bounded like failures
            return sign_up(request, wanted.email, target)
        except SignInError as error:
            guard.failed(client, who)
            return login_page(request, str(error), target, 400)
        except EngineAdminError as error:
            return login_page(request, str(error), target, 503)
        return signed_in(request, token, target)

    def sign_up(request: Request, email: str, target: str):
        """Open sign-up: the set-password link goes to the mailbox only, so no mail means no sign-up."""
        ask = ASK_FOR_ACCESS + (", or sign in with Microsoft." if microsoft is not None else ".")
        if not mail_ready():
            return login_page(request, ask, target, 400)
        try:
            user, token = accounts.sign_up(email)
        except SignUpRefused:
            return login_page(request, ask, target, 400)
        except SignInError as error:
            return login_page(request, str(error), target, 400)
        except EngineAdminError as error:
            return login_page(request, str(error), target, 503)
        if not mail_link(settings, user.email, link_url(settings, token), reason=SIGNED_UP):
            return login_page(request, MAIL_FAILED, target, 503)
        log.info("sign-up link emailed to %s", user.email)
        return login_page(request, next_path=target, message=f"Check your inbox: Dialo emailed {user.email} a link "
                                                             "to choose your password. It works once, for 24 hours.")

    @router.post("/logout")
    def logout(request: Request):
        accounts.sign_out(request.cookies.get(settings.session_cookie, ""))
        response = go("/login", message="You're signed out.")
        response.delete_cookie(settings.session_cookie, path="/")
        return response

    if microsoft is not None:
        _microsoft_routes(router, accounts, settings, microsoft, guard, login_page, signed_in,
                          flow_cookie, pending_cookie, page)
    return router


def _microsoft_routes(router, accounts, settings, microsoft, guard, login_page, signed_in,
                      flow_cookie, pending_cookie, page) -> None:
    def cookie(response, name: str, value: str) -> None:
        response.set_cookie(name, value, max_age=FLOW_COOKIE_AGE_S, httponly=True, samesite="lax",
                            secure=settings.cookie_secure, path="/auth/microsoft")

    def finish(request: Request, email: str, oid: str, target: str, setup_code: str = ""):
        try:
            _user, token = accounts.sign_in_microsoft(email, oid, setup_code)
        except SignInError as error:
            log.info("microsoft sign-in failed for %s", email)
            return login_page(request, str(error), target, 400)
        except EngineAdminError as error:
            return login_page(request, str(error), target, 503)
        log.info("microsoft sign-in ok for %s", email)
        return signed_in(request, token, target)

    @router.get("/auth/microsoft/start")
    def start(request: Request):
        target = safe_next(request.query_params.get("next"))
        if not guard.starts.allow(_client(request)):          # its own generous bucket: each start stores a flow
            return login_page(request, TOO_MANY, target, 429)
        auth_uri, flow_token = microsoft.start(target)
        response = RedirectResponse(auth_uri, status_code=303)
        cookie(response, flow_cookie, flow_token)
        return response

    @router.get("/auth/microsoft/callback")
    def callback(request: Request):
        params = {k: v for k, v in request.query_params.items() if len(v) <= 4096}
        try:
            identity, target = microsoft.finish(request.cookies.get(flow_cookie, ""), params)
        except MicrosoftSignInError as error:
            response = login_page(request, str(error), "/", 400)
            response.delete_cookie(flow_cookie, path="/auth/microsoft")
            return response
        target = safe_next(target)
        if accounts.needs_setup():                       # the first admin also needs the setup code
            token = microsoft.flows.put("pending", {"email": identity.email, "oid": identity.oid, "next": target})
            response = page(request, "ms_setup.html", email=identity.email,
                            setup_code_path=str(accounts.setup_code_path))
            cookie(response, pending_cookie, token)
        else:
            response = finish(request, identity.email, identity.oid, target)
        response.delete_cookie(flow_cookie, path="/auth/microsoft")
        return response

    @router.post("/auth/microsoft/setup")
    def setup(request: Request, setup_code: str = Form("")):
        pending = microsoft.flows.take("pending", request.cookies.get(pending_cookie, ""))
        if pending is None:
            return login_page(request, "That sign-in took too long. Start again.", "/", 400)
        client = _client(request)
        if guard.blocked(client, pending["email"]):
            return login_page(request, TOO_MANY, "/", 429)
        try:
            _user, token = accounts.sign_in_microsoft(pending["email"], pending["oid"], setup_code)
        except SignInError as error:
            guard.failed(client, pending["email"])                  # a wrong setup code
            if not accounts.needs_setup():
                return login_page(request, str(error), "/", 400)
            retry = microsoft.flows.put("pending", pending)          # a wrong code: let them try again
            response = page(request, "ms_setup.html", status_code=400, email=pending["email"],
                            setup_code_path=str(accounts.setup_code_path), error=str(error))
            cookie(response, pending_cookie, retry)
            return response
        except EngineAdminError as error:
            return login_page(request, str(error), "/", 503)
        log.info("microsoft sign-in ok for %s", pending["email"])
        response = signed_in(request, token, safe_next(pending["next"]))
        response.delete_cookie(pending_cookie, path="/auth/microsoft")
        return response


def users_router(accounts: Accounts, page: Pages, settings: Settings | None = None) -> APIRouter:
    router = APIRouter(prefix="/admin/users")

    def users_page(request: Request, actor, **extra):
        return page(request, "users.html", people=accounts.directory(actor), audit=accounts.audit(actor, 30),
                    roles=ROLES, role_labels=ROLE_LABELS, me=actor,
                    has_password={u.id: accounts.users.has_password(u.id) for u in accounts.users.all()}, **extra)

    def act(request: Request, action) -> RedirectResponse:
        actor = require(request, "users.manage")
        try:
            note = action(actor)
        except (AccountError, PermissionDenied, EngineAdminError) as error:
            return go("/admin/users", error=str(error))
        return go("/admin/users", message=note)

    def with_link(request: Request, actor, target, token: str, note: str):
        """Show a set-password link once, on this response only (never in a URL or log)."""
        url = link_url(settings, token)
        emailed = mail_link(settings, target.email, url) if settings is not None else False
        return users_page(request, actor, message=note, link={"email": target.email, "url": url, "emailed": emailed})

    @router.get("", response_class=HTMLResponse)
    def users(request: Request):
        return users_page(request, require(request, "users.manage"))

    @router.post("/invite")
    def invite(request: Request, email: str = Form(""), role: str = Form("member")):
        actor = require(request, "users.manage")
        try:
            added = accounts.invite(actor, email, role)
            target, token = accounts.password_link(actor, added.id)
        except (AccountError, PermissionDenied, EngineAdminError) as error:
            return go("/admin/users", error=str(error))
        return with_link(request, actor, target, token, f"Added {target.email}. Send them the link below to set "
                                                         "a password, or they can sign in with Microsoft.")

    @router.post("/{user_id}/password-link")
    def password_link(request: Request, user_id: int):
        actor = require(request, "users.manage")
        try:
            target, token = accounts.password_link(actor, user_id)
        except (AccountError, PermissionDenied) as error:
            return go("/admin/users", error=str(error))
        return with_link(request, actor, target, token, f"A new set-password link for {target.email} is below. "
                                                         "Their earlier links no longer work.")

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
