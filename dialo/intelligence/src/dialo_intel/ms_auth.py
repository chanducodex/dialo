"""Sign in with Microsoft (Entra ID): OpenID Connect authorization code flow with PKCE, state and nonce.

MSAL builds the request and redeems the code. The pending flow (PKCE verifier, state, nonce) never
leaves the server: it is stored under the hash of a random cookie value, expires after 10 minutes and
is used once. After the code is redeemed Dialo checks the ID token itself as well: this tenant, this
app, Microsoft's issuer for this tenant, not expired, and an object id (oid) to bind the account to.
"""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
import sqlite3
import threading
import time
import warnings
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from dialo_intel.config import Settings

log = logging.getLogger("dialo.auth")
LOGIN = "https://login.microsoftonline.com"
FLOW_TTL = timedelta(minutes=10)
SCOPES: list[str] = []          # sign-in only: MSAL adds openid, profile and offline_access itself
CLOCK_SKEW_S = 300
# Microsoft answers with a query-string redirect, not a form POST: the flow cookie is SameSite=Lax, which a
# cross-site POST wouldn't carry. The code is single-use and bound to the PKCE verifier and state, which
# stay on the server, so MSAL's general advice to prefer form_post doesn't apply here.
warnings.filterwarnings("ignore", message="response_mode='form_post' is recommended", category=UserWarning)


class MicrosoftSignInError(RuntimeError):
    """A reason the person can read on the sign-in page (never a token, claim or secret)."""


@dataclass(frozen=True)
class MicrosoftIdentity:
    email: str
    oid: str
    name: str


SCHEMA = """
CREATE TABLE IF NOT EXISTS auth_flows (
    token_hash TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
"""


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class FlowStore:
    """Pending sign-ins (the MSAL flow, or a Microsoft identity waiting for the setup code)."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=10)
        with self._db:
            self._db.executescript(SCHEMA)

    def put(self, kind: str, payload: dict, ttl: timedelta = FLOW_TTL) -> str:
        token, now = secrets.token_urlsafe(32), datetime.now(timezone.utc)
        with self._lock, self._db:
            self._db.execute("DELETE FROM auth_flows WHERE expires_at < ?", (now.isoformat(),))
            self._db.execute("INSERT INTO auth_flows VALUES (?, ?, ?, ?)",
                             (_sha(token), kind, json.dumps(payload), (now + ttl).isoformat()))
        return token

    def take(self, kind: str, token: str) -> dict | None:
        """The payload, once: a second take, an expired flow or the wrong kind gives None."""
        if not token or len(token) > 200:
            return None
        with self._lock, self._db:
            row = self._db.execute("SELECT kind, payload, expires_at FROM auth_flows WHERE token_hash = ?",
                                   (_sha(token),)).fetchone()
            if row is None:
                return None
            self._db.execute("DELETE FROM auth_flows WHERE token_hash = ?", (_sha(token),))
        stored_kind, payload, expires_at = row
        if stored_kind != kind or datetime.fromisoformat(expires_at) <= datetime.now(timezone.utc):
            return None
        return json.loads(payload)


def _default_app(settings: Settings):
    import msal                                   # imported lazily: only when Microsoft is configured
    return msal.ConfidentialClientApplication(settings.ms_client_id, client_credential=settings.ms_client_secret,
                                              authority=f"{LOGIN}/{settings.ms_tenant_id}")


class MicrosoftSignIn:
    def __init__(self, settings: Settings, flows: FlowStore,
                 app_factory: Callable[[Settings], Any] | None = None) -> None:
        self.settings, self.flows = settings, flows
        self._factory = app_factory or (lambda s: _default_app(s))      # looked up when first needed
        self._app, self._lock = None, threading.Lock()

    @property
    def redirect_uri(self) -> str:
        return f"{self.settings.public_url}/auth/microsoft/callback"

    @property
    def logout_url(self) -> str:
        back = quote(f"{self.settings.public_url}/login", safe="")
        return f"{LOGIN}/{self.settings.ms_tenant_id}/oauth2/v2.0/logout?post_logout_redirect_uri={back}"

    def _msal(self):
        with self._lock:
            if self._app is None:
                self._app = self._factory(self.settings)
            return self._app

    def start(self, next_path: str) -> tuple[str, str]:
        """(Microsoft's sign-in URL, the flow cookie value)."""
        flow = self._msal().initiate_auth_code_flow(SCOPES, redirect_uri=self.redirect_uri, prompt="select_account",
                                                    response_mode="query")
        return flow["auth_uri"], self.flows.put("flow", {"flow": flow, "next": next_path})

    def finish(self, flow_token: str, params: dict[str, str]) -> tuple[MicrosoftIdentity, str]:
        """Redeem Microsoft's answer: (who signed in, where to go next)."""
        pending = self.flows.take("flow", flow_token)
        if pending is None:
            raise MicrosoftSignInError("That sign-in took too long or was already used. Start again.")
        if params.get("error"):
            raise MicrosoftSignInError("Microsoft didn't complete the sign-in. Start again.")
        try:
            result = self._msal().acquire_token_by_auth_code_flow(pending["flow"], params)
        except ValueError as error:                # state mismatch, nonce mismatch, missing code
            log.warning("microsoft sign-in failed: %s", error.__class__.__name__)
            raise MicrosoftSignInError("That sign-in didn't match. Start again.") from error
        if not isinstance(result, dict) or "error" in result or not result.get("id_token_claims"):
            log.warning("microsoft sign-in failed: token endpoint refused (%s)",
                        str((result or {}).get("error", "no id token"))[:60])
            raise MicrosoftSignInError("Microsoft didn't complete the sign-in. Start again.")
        return self.identity(result["id_token_claims"]), str(pending.get("next") or "")

    def identity(self, claims: dict, now: float | None = None) -> MicrosoftIdentity:
        """Check the ID token's claims belong to this tenant and app, and read who it is."""
        tenant, now = self.settings.ms_tenant_id.lower(), time.time() if now is None else now
        checks = (str(claims.get("tid", "")).lower() == tenant,
                  claims.get("aud") == self.settings.ms_client_id,
                  str(claims.get("iss", "")).lower() == f"{LOGIN}/{tenant}/v2.0",
                  float(claims.get("exp") or 0) + CLOCK_SKEW_S > now)
        if not all(checks):
            log.warning("microsoft sign-in failed: id token for another tenant, app or time")
            raise MicrosoftSignInError("That Microsoft account isn't from your organisation's directory.")
        email = str(claims.get("preferred_username") or claims.get("email") or claims.get("upn") or "").strip().lower()
        oid = str(claims.get("oid") or "").strip()
        if not email or "@" not in email or not oid:
            raise MicrosoftSignInError("Microsoft didn't say which work account signed in.")
        return MicrosoftIdentity(email=email, oid=oid, name=str(claims.get("name") or "")[:120])
