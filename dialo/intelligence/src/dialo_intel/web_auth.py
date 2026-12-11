"""Sign-in (email + password, and Microsoft when it's set up), sign-out, and the Users admin page."""
from __future__ import annotations

import logging

import anyio
from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from dialo_intel.account_auth import ASK_FOR_ACCESS, SignUpNeeded, SignUpRefused
from dialo_intel.accounts import AccountError, Accounts, PermissionDenied, SignInError
from dialo_intel.config import Settings
from dialo_intel.engine_admin import EngineAdminError
from dialo_intel.login_limiter import LoginLimiter  # noqa: F401 (re-exported)
from dialo_intel.ms_auth import FlowStore, MicrosoftSignIn, MicrosoftSignInError
from dialo_intel.users import ROLE_LABELS, ROLES
from dialo_intel.web_common import Pages, go, require, safe_next
from dialo_intel.web_login_code import code_routes
from dialo_intel.web_passwords import link_url, mail_link

FAILED_PER_EMAIL = 10               # failed sign-ins per email from one client address, per window
FAILED_PER_ADDRESS = 100            # failed sign-ins per client address, per window: a whole office shares one
MICROSOFT_STARTS = 300              # Microsoft sign-ins started per client address, per window
LOGIN_WINDOW_S = 300
FLOW_COOKIE_AGE_S = 600
TOO_MANY = "Too many sign-in attempts. Wait a few minutes."
SIGNED_UP = ("Someone, hopefully you, asked to join Dialo with this address. If it wasn't you, ignore this email: "
             "without this link nobody can choose a password for it.")
MAIL_FAILED = "Dialo couldn't send the email. Ask a Dialo admin for a set-password link."
PAUSE = anyio.sleep                 # how a slowed sign-in waits: without holding a worker thread
log = logging.getLogger("dialo.auth")


def mail_ready() -> bool:
    """Whether Dialo can send email. Open sign-up needs it: its set-password link must reach the mailbox."""
    from dialo_intel.mailer import load_mail_config
    return load_mail_config().configured


class SignInGuard:
    """Separate buckets: failed sign-ins per client address and per (address, email) pair (a success never counts,
    so colleagues behind one office address don't use each other's allowance up, and failures sent from somewhere
    else never block a person's own address), and Microsoft sign-ins started per address. Failures per email from
    every address only slow that email down (passwords.delay_s)."""

    def __init__(self) -> None:
        self.addresses, self.pairs = LoginLimiter(FAILED_PER_ADDRESS), LoginLimiter(FAILED_PER_EMAIL)
        self.starts = LoginLimiter(MICROSOFT_STARTS)

    def blocked(self, client: str, email: str = "") -> bool:
        return self.addresses.blocked(client) or (bool(email) and self.pairs.blocked(f"{client} {email}"))

    def failed(self, client: str, email: str = "") -> None:
        self.addresses.failed(client)
        if email:
            self.pairs.failed(f"{client} {email}")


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
                    code_ready=mail_ready() and not accounts.needs_setup(),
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
    async def login(request: Request, email: str = Form(""), password: str = Form(""), setup_code: str = Form(""),
                    next_path: str = Form("/", alias="next")):
        target, client, who = safe_next(next_path), _client(request), email.strip().lower()[:254]
        if guard.blocked(client, who):                     # the page reads the database: off the event loop
            return await run_in_threadpool(login_page, request, TOO_MANY, target, 429)
        delay = await run_in_threadpool(accounts.passwords.delay_s, who)      # many recent failures: slower
        if delay:
            await PAUSE(delay)
        return await run_in_threadpool(attempt, request, email, password, setup_code, target, client, who)

    def attempt(request: Request, email: str, password: str, setup_code: str, target: str, client: str, who: str):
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

    code_routes(router, accounts, settings, guard, login_page, signed_in, page, lambda: mail_ready())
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
    microsoft = settings is not None and settings.microsoft_configured     # Microsoft sign-in is offered
    def users_page(request: Request, actor, **extra):
        return page(request, "users.html", people=accounts.directory(actor), audit=accounts.audit(actor, 30),
                    roles=ROLES, role_labels=ROLE_LABELS, me=actor,
                    has_password={u.id: accounts.users.has_password(u.id) for u in accounts.users.all()},
                    microsoft=microsoft, **extra)

    def act(request: Request, action) -> RedirectResponse:
        actor = require(request, "users.manage")
        try:
            note = action(actor)
        except (AccountError, PermissionDenied, EngineAdminError) as error:
            return go("/admin/users", error=str(error))
        return go("/admin/users", message=note)

    def with_link(request: Request, actor, target, token: str, note: str, reset: bool = False):
        """Show a set-password link once, on this response only (never in a URL or log)."""
        url = link_url(settings, token)
        emailed = mail_link(settings, target.email, url, reset=reset) if settings is not None else False
        accounts.users.log(actor.email, "emailed the set-password link" if emailed
                           else "couldn't email the set-password link", target.email)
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
        also = " They can also sign in with Microsoft." if microsoft else ""
        return with_link(request, actor, target, token, f"Added {target.email}. Their set-password link is below.{also}")

    @router.post("/{user_id}/password-link")
    def password_link(request: Request, user_id: int):
        actor = require(request, "users.manage")
        try:
            target, token = accounts.password_link(actor, user_id)
        except (AccountError, PermissionDenied) as error:
            return go("/admin/users", error=str(error))
        return with_link(request, actor, target, token, f"A new set-password link for {target.email} is below. "
                                                         "Their earlier links no longer work.", reset=True)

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
            return f"Notetaker limit set to {limit}."
        return act(request, run)

    return router
