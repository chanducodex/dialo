"""Profile: your name, your personal API keys and your webhook (each person's own, never anyone else's)."""
from __future__ import annotations

import ipaddress
from urllib.parse import urlparse

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from dialo_intel.accounts import API_KEY_PREFIX, Accounts
from dialo_intel.engine_admin import EngineAdminError
from dialo_intel.engine_client import EngineError
from dialo_intel.web_common import Pages, current_user, go, require

MAX_NAME = 80
MAX_KEYS = 10
MAX_WEBHOOK_URL = 500


LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home", ".corp", ".intranet")
API_KEY_DAYS = 365


def _public_host(host: str) -> bool:
    """A name or address on the public internet: no IP literal that is private, loopback, link-local,
    shared or IPv4-mapped-private, and no local-only names."""
    name = host.strip("[]").lower().rstrip(".")
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        return "." in name and name != "localhost" and not name.endswith(LOCAL_SUFFIXES)
    mapped = getattr(address, "ipv4_mapped", None)
    return (mapped or address).is_global


def clean_webhook_url(raw: str) -> str | None:
    url = (raw or "").strip()
    if not url or len(url) > MAX_WEBHOOK_URL or any(ch.isspace() for ch in url) or "\\" in url:
        return None
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or "@" in parsed.netloc:
        return None
    return url if _public_host(parsed.hostname) else None


def profile_router(accounts: Accounts, page: Pages) -> APIRouter:
    router = APIRouter(prefix="/profile")

    def api_keys(user) -> list[dict]:
        if not user.can("users.manage"):
            return []
        return [k for k in accounts.admin.keys(user.engine_user_id) if str(k.get("name") or "").startswith(API_KEY_PREFIX)]

    def render(request: Request, new_key: str = "", status_code: int = 200, **extra):
        user = current_user(request)
        engine, problems = accounts.engine_for(user), []
        try:
            keys = api_keys(user)
        except EngineAdminError as error:
            keys, problems = [], [str(error)]
        try:
            webhook, deliveries = engine.webhook(), engine.webhook_deliveries(10)
        except EngineError as error:
            webhook, deliveries, problems = {}, [], [*problems, str(error)]
        return page(request, "profile.html", status_code=status_code, keys=keys, new_key=new_key, webhook=webhook,
                    deliveries=deliveries, problems=problems, key_prefix=API_KEY_PREFIX, **extra)

    @router.get("", response_class=HTMLResponse)
    def profile(request: Request):
        return render(request)

    @router.post("/name")
    def rename(request: Request, name: str = Form("")):
        user, clean = current_user(request), " ".join(name.split())[:MAX_NAME]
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
    def webhook(request: Request, url: str = Form(""), secret: str = Form("")):
        user = current_user(request)
        clean = clean_webhook_url(url) if url.strip() else ""
        if clean is None:
            return go("/profile", error="The webhook must be an https link to a public address.")
        if len(secret.strip()) > 200:
            return go("/profile", error="The signing secret can be at most 200 characters.")
        try:
            accounts.engine_for(user).set_webhook(clean, secret.strip() or None)
        except EngineError as error:
            return go("/profile", error=str(error))
        return go("/profile", message="Webhook saved." if clean else "Webhook removed.")

    return router
