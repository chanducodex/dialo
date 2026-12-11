"""Sign in with a one-time code emailed to you: ask for it on the sign-in page, then enter it (no scripts needed).

Asking for a code gives the same answer whether or not the address has an account, takes the same work, and
sends the email after the answer, so neither the words nor the timing give accounts away. Only existing, active
people can sign in this way. Asking is limited per email and per client address; a wrong code counts against
the same failure limits as a wrong password. When Dialo's mail isn't set up it says so instead of pretending.

Every ask gives the browser a new random value in an HttpOnly cookie (scoped to /login, living as long as a code),
and the code works only when entered with that cookie: a code read from someone's inbox can't be used anywhere
but the browser that asked for it.
"""
from __future__ import annotations

import secrets
from urllib.parse import quote

from fastapi import BackgroundTasks, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from dialo_intel.account_basics import normalise_email
from dialo_intel.accounts import Accounts, SignInError
from dialo_intel.config import Settings
from dialo_intel.engine_admin import EngineAdminError
from dialo_intel.login_code_email import MINUTES, send_code_email
from dialo_intel.login_limiter import LoginLimiter
from dialo_intel.web_common import Pages, go, safe_next

ASKS_PER_EMAIL = 5                    # codes asked for per email, per window
ASKS_PER_ADDRESS = 30                 # codes asked for per client address, per window
ASK_WINDOW_S = 900
SENT = (f"If that email belongs to a Dialo account, a 6-digit code is on its way. "
        f"It works once, in this browser, for {MINUTES} minutes.")
NOT_SET_UP = "Email is not set up yet, so Dialo can't send sign-in codes. Sign in with your password instead."
FIRST_RUN = "Dialo has no accounts yet: the first sign-in uses a password and the setup code."
TOO_MANY = "Too many sign-in attempts. Wait a few minutes."
NEED_EMAIL = "Enter a valid work email."
NO_BROWSER = "-"                       # stands in for a missing cookie (asking always sets a longer random one)


class CodeAskGuard:
    """How often codes may be asked for: per email and per client address (every ask counts, account or not)."""

    def __init__(self) -> None:
        self.emails = LoginLimiter(ASKS_PER_EMAIL, ASK_WINDOW_S)
        self.addresses = LoginLimiter(ASKS_PER_ADDRESS, ASK_WINDOW_S)

    def allow(self, client: str, email: str) -> bool:
        if self.addresses.blocked(client) or self.emails.blocked(email):
            return False
        return self.addresses.allow(client) and self.emails.allow(email)


def _client(request: Request) -> str:
    return request.client.host if request.client else "?"


def code_routes(router, accounts: Accounts, settings: Settings, guard, login_page, signed_in, page: Pages,
                ready) -> None:
    """Add the code sign-in routes to the sign-in router. `guard` is the sign-in failure guard, `ready()` says
    whether mail is set up, `login_page` and `signed_in` are the sign-in router's own."""
    asks = CodeAskGuard()
    remembered = f"{settings.session_cookie}_code"          # the email just asked about, to fill the next form
    bound = f"{settings.session_cookie}_code_key"           # the value this browser's code is bound to

    def code_page(request: Request, email: str = "", target: str = "/home", error: str = "", status_code: int = 200):
        extra = {"error": error} if error else {}
        return page(request, "login_code.html", status_code=status_code, email=email, next_path=target, **extra)

    @router.get("/login/code", response_class=HTMLResponse)
    def code_form(request: Request):
        target = safe_next(request.query_params.get("next"))
        if getattr(request.state, "user", None) is not None:
            return RedirectResponse(target, status_code=303)
        if accounts.needs_setup():
            return login_page(request, FIRST_RUN, target, 400)
        if not ready():
            return login_page(request, NOT_SET_UP, target, 503)
        return code_page(request, request.cookies.get(remembered, "")[:254], target)

    @router.post("/login/code/send")
    def send(request: Request, background: BackgroundTasks, email: str = Form(""),
             next_path: str = Form("/", alias="next")):
        target = safe_next(next_path)
        if accounts.needs_setup():
            return login_page(request, FIRST_RUN, target, 400)
        if not ready():
            return login_page(request, NOT_SET_UP, target, 503)
        address = normalise_email(email)
        if address is None:
            return login_page(request, NEED_EMAIL, target, 400)
        if not asks.allow(_client(request), address):
            return login_page(request, TOO_MANY, target, 429)
        browser = secrets.token_urlsafe(24)                  # for every ask, account or not
        issued = accounts.issue_sign_in_code(address, browser=browser)
        if issued is not None:                               # after the answer: sending time must not show who exists
            background.add_task(send_code_email, settings, issued[0].email, issued[1])
        response = go(f"/login/code?next={quote(target, safe='')}", message=SENT)
        for name, value in ((remembered, address), (bound, browser)):
            response.set_cookie(name, value, max_age=MINUTES * 60, httponly=True, samesite="lax",
                                secure=settings.cookie_secure, path="/login")
        return response

    @router.post("/login/code")
    def verify(request: Request, email: str = Form(""), code: str = Form(""),
               next_path: str = Form("/", alias="next")):
        target, client, who = safe_next(next_path), _client(request), email.strip().lower()[:254]
        if guard.blocked(client, who):
            return code_page(request, who, target, TOO_MANY, 429)
        try:
            # a browser without the cookie never matches, not even a code bound to no browser
            browser = request.cookies.get(bound, "")[:100] or NO_BROWSER
            _user, token = accounts.sign_in_with_code(email, code, browser=browser)
        except SignInError as error:
            guard.failed(client, who)
            return code_page(request, who, target, str(error), 400)
        except EngineAdminError as error:
            return code_page(request, who, target, str(error), 503)
        response = signed_in(request, token, target)
        for name in (remembered, bound):
            response.delete_cookie(name, path="/login")
        return response
