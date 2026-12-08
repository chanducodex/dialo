"""Passwords in the browser: set one with a one-time link, and change your own.

Set-password links carry their token in the URL, so the access log line for that request has the
token replaced with "…" (the link is single-use and expires, but logs outlive both).
"""
from __future__ import annotations

import logging
import re
from html import escape

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from dialo_intel.accounts import Accounts, SignInError
from dialo_intel.config import Settings
from dialo_intel.web_common import Pages, current_user, go

log = logging.getLogger("dialo.auth")
TOKEN_IN_PATH = re.compile(r"(token=)[^&\s\"]+")


class HideLinkTokens(logging.Filter):
    """Blank set-password tokens out of access log lines."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.args and isinstance(record.args, tuple):
            record.args = tuple(TOKEN_IN_PATH.sub(r"\1…", a) if isinstance(a, str) else a for a in record.args)
        if isinstance(record.msg, str):
            record.msg = TOKEN_IN_PATH.sub(r"\1…", record.msg)
        return True


def hide_link_tokens() -> None:
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, HideLinkTokens) for f in access.filters):
        access.addFilter(HideLinkTokens())


def link_url(settings: Settings | None, token: str) -> str:
    base = settings.public_url if settings is not None else ""
    return f"{base}/set-password?token={token}"


ADMIN_ADDED = "A Dialo admin set up your account."


def mail_link(settings: Settings, address: str, url: str, reason: str = ADMIN_ADDED) -> bool:
    """Email the link when Dialo's mail is set up; False (and nothing sent) otherwise or on failure.
    `reason` opens the email: why this address got a link."""
    from dialo_intel.mailer import GraphMailer, MailError, load_mail_config
    from dialo_intel.notify import Email
    config = load_mail_config()
    if not config.configured:
        return False
    html = (f"<p>{escape(reason)} Choose your password here (the link works once, "
            f"for 24 hours):</p><p><a href=\"{escape(url, quote=True)}\">Set my Dialo password</a></p>"
            f"<p>You can also sign in with your Microsoft work account.</p>")
    text = f"{reason} Choose your Dialo password (the link works once, for 24 hours): {url}"
    try:
        GraphMailer(config).send(Email(kind="password-link", key=f"password-link:{address}", to=(address,),
                                       subject="Set your Dialo password", html=html, text=text), [address])
    except MailError as error:
        log.warning("set-password email not sent: %s", error.__class__.__name__)
        return False
    return True


def password_router(accounts: Accounts, settings: Settings, page: Pages) -> APIRouter:
    router = APIRouter()
    hide_link_tokens()

    def set_page(request: Request, token: str, error: str = "", status_code: int = 200):
        owner = accounts.link_owner(token)
        extra = {"error": error} if error else {}
        return page(request, "set_password.html", status_code=status_code if owner else 400, token=token,
                    owner=owner, **extra)

    @router.get("/set-password", response_class=HTMLResponse)
    def set_form(request: Request, token: str = ""):
        return set_page(request, token[:200])

    @router.post("/set-password")
    def set_password(request: Request, token: str = Form(""), password: str = Form(""), confirm: str = Form("")):
        token = token[:200]
        if password != confirm:
            return set_page(request, token, "The two passwords don't match.", 400)
        try:
            _user, session = accounts.set_password_with_link(token, password)
        except SignInError as error:
            return set_page(request, token, str(error), 400)
        previous = request.cookies.get(settings.session_cookie)
        if previous:
            accounts.sign_out(previous)
        response = go("/home", message="Your password is set. You're signed in.")
        response.set_cookie(settings.session_cookie, session, max_age=settings.session_days * 86400, httponly=True,
                            samesite="lax", secure=settings.cookie_secure, path="/")
        return response

    @router.get("/account/password", response_class=HTMLResponse)
    def change_form(request: Request):
        user = current_user(request)
        return page(request, "change_password.html", has_password=accounts.users.has_password(user.id))

    @router.post("/account/password")
    def change(request: Request, current: str = Form(""), password: str = Form(""), confirm: str = Form("")):
        user = current_user(request)
        if password != confirm:
            return go("/account/password", error="The two new passwords don't match.")
        try:
            accounts.change_password(user, current, password, keep_session=request.cookies.get(settings.session_cookie, ""))
        except SignInError as error:
            return go("/account/password", error=str(error))
        return go("/account/password", message="Password changed. You're signed out everywhere else.")

    return router

