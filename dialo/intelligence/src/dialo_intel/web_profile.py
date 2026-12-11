"""Profile: your name, your bot limit, your signed-in sessions (and signing out the others), your webhook (events, a
test delivery, the signing secret and the delivery log) and, for admins, personal API keys. Each person's own, never
anyone else's."""
from __future__ import annotations

import secrets
import threading
import time
from urllib.parse import urlparse

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from dialo_intel.account_sessions import idle_words
from dialo_intel.accounts import API_KEY_PREFIX, Accounts
from dialo_intel.engine_admin import EngineAdminError
from dialo_intel.engine_client import EngineError
from dialo_intel.public_hosts import is_public_host
from dialo_intel.web_common import Pages, current_user, go, require
from dialo_intel.webhook_test import EVENTS, enabled_events, events_from_form, send_test as send_webhook_test

MAX_NAME = 80
MAX_KEYS = 10
MAX_WEBHOOK_URL = 500
DELIVERIES_SHOWN = 15
TEST_GAP_S = 5.0                       # one test delivery per person every few seconds
OUTCOME_TONES = {"delivered": "good", "failed": "bad", "blocked": "bad", "queued": "warn", "suppressed": ""}


API_KEY_DAYS = 365


def clean_webhook_url(raw: str) -> str | None:
    url = (raw or "").strip()
    if not url or len(url) > MAX_WEBHOOK_URL or any(ch.isspace() for ch in url) or "\\" in url:
        return None
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or "@" in parsed.netloc:
        return None
    return url if is_public_host(parsed.hostname) else None


def name_taken(accounts: Accounts, user, wanted: str) -> bool:
    """Whether anyone else already shows as `wanted` (in any case). Display names are unique, so nobody can take
    a colleague's name and with it their @mentions."""
    key = wanted.casefold()
    return any(other.id != user.id and other.display_name.casefold() == key for other in accounts.users.all())


class _Throttle:
    def __init__(self) -> None:
        self._last, self._lock = {}, threading.Lock()

    def allow(self, key: int) -> bool:
        now, gap = time.monotonic(), TEST_GAP_S
        with self._lock:
            if key in self._last and now - self._last[key] < gap:
                return False
            self._last = {**self._last, key: now}
            return True


def profile_router(accounts: Accounts, page: Pages) -> APIRouter:
    router = APIRouter(prefix="/profile")
    tests = _Throttle()

    def api_keys(user) -> list[dict]:
        if not user.can("users.manage"):
            return []
        return [k for k in accounts.admin.keys(user.engine_user_id) if str(k.get("name") or "").startswith(API_KEY_PREFIX)]

    def bot_limit(user) -> int | None:
        try:
            return (accounts.admin.user(user.engine_user_id) or {}).get("max_concurrent_bots")
        except EngineAdminError:
            return None

    def render(request: Request, new_key: str = "", new_secret: str = "", status_code: int = 200, **extra):
        user = current_user(request)
        engine, problems = accounts.engine_for(user), []
        try:
            keys = api_keys(user)
        except EngineAdminError as error:
            keys, problems = [], [str(error)]
        try:
            webhook, deliveries = engine.webhook(), engine.webhook_deliveries(DELIVERIES_SHOWN)
        except EngineError as error:
            webhook, deliveries, problems = {}, [], [*problems, str(error)]
        return page(request, "profile.html", status_code=status_code, keys=keys, new_key=new_key, webhook=webhook,
                    deliveries=deliveries, problems=problems, key_prefix=API_KEY_PREFIX, new_secret=new_secret,
                    events=EVENTS, chosen=enabled_events(webhook.get("webhook_events")), tones=OUTCOME_TONES,
                    bot_limit=bot_limit(user),
                    sessions=accounts.sessions_of(user, request.cookies.get(accounts.settings.session_cookie, "")),
                    sessions_idle=idle_words(accounts.settings.session_idle_hours), **extra)

    @router.get("", response_class=HTMLResponse)
    def profile(request: Request):
        return render(request)

    @router.post("/sessions/sign-out-others")
    def sign_out_others(request: Request):
        user = current_user(request)
        ended = accounts.sign_out_others(user, request.cookies.get(accounts.settings.session_cookie, ""))
        return go("/profile", message=f"Signed out of {ended} other session{'' if ended == 1 else 's'}."
                  if ended else "No other sessions were signed in.", anchor="#sessions")

    @router.post("/name")
    def rename(request: Request, name: str = Form("")):
        user, clean = current_user(request), " ".join(name.split())[:MAX_NAME]
        if name_taken(accounts, user, clean or user.email.split("@")[0]):
            return go("/profile", error="Someone at Dialo already uses that name. Add a surname or an initial.")
        accounts.users.update(user.id, name=clean or None)
        return go("/profile", message="Your name is saved.")

    @router.post("/keys")
    def create_key(request: Request, label: str = Form("")):
        user, clean = require(request, "users.manage"), " ".join(label.split())[:40] or "API key"
        try:
            if len(api_keys(user)) >= MAX_KEYS:
                return go("/profile", error=f"You can have at most {MAX_KEYS} API keys. Revoke one first.")
            key = accounts.admin.issue_key(user.engine_user_id, name=API_KEY_PREFIX + clean,
                                           expires_in_s=API_KEY_DAYS * 86_400)
        except EngineAdminError as error:
            return go("/profile", error=str(error))
        accounts.users.log(user.email, "created an API key", user.email, clean)
        # shown once, in this response only: a secret never goes into a redirect URL
        return render(request, new_key=key["token"], message="Copy the key now: Dialo won't show it again.")

    @router.post("/keys/{key_id}/revoke")
    def revoke_key(request: Request, key_id: int):
        user = require(request, "users.manage")
        try:
            mine = {int(k["id"]) for k in api_keys(user)}
            if key_id not in mine:
                return go("/profile", error="That key isn't one of yours.")
            accounts.admin.revoke_key(key_id)
        except EngineAdminError as error:
            return go("/profile", error=str(error))
        accounts.users.log(user.email, "revoked an API key", user.email, str(key_id))
        return go("/profile", message="The key is revoked.")

    @router.post("/webhook")
    def webhook(request: Request, url: str = Form(""), secret: str = Form(""), events: list[str] = Form([]),
                events_shown: str = Form("")):
        user = current_user(request)
        clean = clean_webhook_url(url) if url.strip() else ""
        if clean is None:
            return go("/profile", error="The webhook must be an https link to a public address.")
        if len(secret.strip()) > 200:
            return go("/profile", error="The signing secret can be at most 200 characters.")
        chosen = events_from_form(events) if events_shown else None      # a form without the boxes keeps them
        try:
            accounts.engine_for(user).save_webhook(clean, secret=secret.strip() or None, events=chosen)
        except EngineError as error:
            return go("/profile", error=str(error))
        return go("/profile", message="Webhook saved." if clean else "Webhook removed.")

    def _saved_link(user) -> str:
        return str((accounts.engine_for(user).webhook() or {}).get("webhook_url") or "")

    @router.post("/webhook/rotate")
    def rotate_secret(request: Request):
        user = current_user(request)
        try:
            link = _saved_link(user)
            if not link:
                return go("/profile", error="Save a webhook link first.")
            fresh = secrets.token_urlsafe(32)
            accounts.engine_for(user).save_webhook(link, secret=fresh)
        except EngineError as error:
            return go("/profile", error=str(error))
        accounts.users.log(user.email, "rotated the webhook secret", user.email)
        # shown once, in this response only, like an API key
        return render(request, new_secret=fresh,
                      message="Copy the new signing secret now: Dialo won't show it again. Update your receiver.")

    @router.post("/webhook/test")
    def test_webhook(request: Request):
        user = current_user(request)
        try:
            link = _saved_link(user)
        except EngineError as error:
            return go("/profile", error=str(error))
        if not link:
            return go("/profile", error="Save a webhook link first.")
        if not tests.allow(user.id):
            return go("/profile", error="Wait a few seconds between tests.")
        result = send_webhook_test(link)
        if result.ok:
            return go("/profile", message=f"Test delivered in {result.elapsed_ms} ms: {result.message}")
        return go("/profile", error=f"The test wasn't delivered: {result.message}")

    return router
