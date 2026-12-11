"""The engine's admin API: find or create a person's engine account and issue its API keys.

This is the same sign-in the engine's own screens use: an email resolves to one engine account
(case-folded, oldest wins), and each Dialo user gets a personal engine key, so the engine itself
keeps every person's meetings, transcripts and recordings apart.
"""
from __future__ import annotations

import logging
import httpx

from dialo_intel import error_text
from dialo_intel.log_redact import endpoint

log = logging.getLogger("dialo.engine_admin")
DIALO_KEY_SCOPES = "bot,tx"          # send/stop bots, read meetings, transcripts and recordings


class EngineAdminError(RuntimeError):
    pass


class EngineAdmin:
    def __init__(self, base_url: str, admin_key: str, client: httpx.Client | None = None) -> None:
        self._client = client or httpx.Client(base_url=base_url, timeout=15,
                                              headers={"X-Admin-API-Key": admin_key})

    def _call(self, method: str, path: str, **kwargs) -> httpx.Response:
        try:
            response = self._client.request(method, path, **kwargs)
        except httpx.HTTPError as error:
            log.warning("account service %s %s: %s", method, endpoint(path), error.__class__.__name__)
            raise EngineAdminError(error_text.ACCOUNTS_DOWN) from error
        if response.status_code in (401, 403):
            log.warning("account service %s %s -> %s", method, endpoint(path), response.status_code)
            raise EngineAdminError(error_text.ACCOUNTS_KEY_REFUSED)
        return response

    @staticmethod
    def _json(response: httpx.Response, what: str) -> dict:
        if response.status_code >= 400:
            log.warning("%s -> %s", what, response.status_code)
            raise EngineAdminError(error_text.accounts_failed(what))
        try:
            return dict(response.json())
        except ValueError as error:
            raise EngineAdminError(error_text.accounts_failed(what, unreadable=True)) from error

    def create_user(self, email: str, name: str | None = None) -> dict:
        """Find-or-create: the engine answers 200 with the existing account instead of a duplicate."""
        body = {"email": email, **({"name": name} if name else {})}
        account = self._json(self._call("POST", "/admin/users", json=body), "create the account")
        if not isinstance(account.get("id"), int):
            raise EngineAdminError("Dialo's account service returned an account without an id.")
        return account

    def create_new_user(self, email: str) -> dict | None:
        """A brand-new account, or None when the email already had one (the engine answers 201 only for a new
        account). For an address nobody has proven yet: it must never be handed someone's existing meetings."""
        response = self._call("POST", "/admin/users", json={"email": email})
        account = self._json(response, "create the account")
        if not isinstance(account.get("id"), int):
            raise EngineAdminError("Dialo's account service returned an account without an id.")
        return account if response.status_code == 201 else None

    def user(self, user_id: int) -> dict | None:
        response = self._call("GET", f"/admin/users/{int(user_id)}")
        return None if response.status_code == 404 else self._json(response, "read the account")

    def set_bot_limit(self, user_id: int, limit: int) -> dict:
        response = self._call("PATCH", f"/admin/users/{int(user_id)}", json={"max_concurrent_bots": int(limit)})
        return self._json(response, "change the notetaker limit")

    def issue_key(self, user_id: int, name: str = "dialo", expires_in_s: int | None = None) -> dict:
        """A new personal engine key: {id, token}. The token is shown once; Dialo keeps it."""
        params = {"scopes": DIALO_KEY_SCOPES, "name": name,
                  **({"expires_in": int(expires_in_s)} if expires_in_s else {})}
        response = self._call("POST", f"/admin/users/{int(user_id)}/tokens", params=params)
        payload = self._json(response, "issue a key")
        if not isinstance(payload.get("id"), int) or not payload.get("token"):
            raise EngineAdminError("Dialo's account service returned a key without an id.")
        return {"id": payload["id"], "token": str(payload["token"])}

    def keys(self, user_id: int) -> list[dict]:
        """The account's keys: metadata only, never the secret values."""
        response = self._call("GET", f"/admin/users/{int(user_id)}/tokens")
        if response.status_code >= 400:
            self._json(response, "list keys")
        try:
            rows = response.json()
        except ValueError as error:
            raise EngineAdminError(error_text.accounts_failed("list keys", unreadable=True)) from error
        return [dict(r) for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

    def revoke_key(self, key_id: int) -> None:
        response = self._call("DELETE", f"/admin/tokens/{int(key_id)}")
        if response.status_code not in (204, 404):          # already gone is fine
            self._json(response, "revoke the key")
