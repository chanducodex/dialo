"""Send Dialo's emails through Microsoft Graph (an Entra app with the Mail.Send application permission) or,
with DIALO_MAIL_TRANSPORT=gmail, through the Gmail API (see `gmail_mailer`). `make_mailer` picks the transport.

Settings come from the environment or from an env file (`DIALO_GRAPH_ENV_FILE`), never from code:
- tenant, app and secret: DIALO_GRAPH_TENANT_ID / _CLIENT_ID / _CLIENT_SECRET. Inside the env file only,
  another app's names are read too when DIALO_MS_ENV_PREFIX names its prefix (OTHER reads OTHER_TENANT_ID,
  OTHER_CLIENT_ID, OTHER_CLIENT_SECRET); the Emails page then warns that they are borrowed
- DIALO_MAIL_SENDER: the mailbox Dialo sends as
- DIALO_MAIL_SENDER_NAME: the name emails show as From (default "Dialo by Atlas Systems"); DIALO_MAIL_REPLY_TO: a
  Reply-To address, only when set
- DIALO_MAIL_TRANSPORT: `graph` (the default) or `gmail`; Gmail's credentials are described in `gmail_mailer`
- DIALO_PUBLIC_URL: Dialo's address for links in emails; DIALO_EMAIL_LOGO_URL: an https logo image

Without all of them Dialo only previews emails. Mail.Send as an application can send as any mailbox in
the tenant, so Exchange admins should limit the app to Dialo's mailbox with an application access policy.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

import httpx

from dialo_intel.gmail_mailer import NOT_SET, GmailCredentials, GmailMailer, load_gmail_credentials
from dialo_intel.mail_common import EMAIL, MAX_RECIPIENTS, MailError, MailUncertain, clean_recipients, valid_address  # noqa: F401 (re-exported)
from dialo_intel.notify import Email

SENDER_NAME = "Dialo by Atlas Systems"
TRANSPORTS = {"graph": "Microsoft 365", "gmail": "Gmail"}
LOGIN = "https://login.microsoftonline.com"
GRAPH = "https://graph.microsoft.com/v1.0"
TENANT = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[a-z0-9.-]+\.[a-z]{2,}")
OWN_NAMES = {"tenant_id": "DIALO_GRAPH_TENANT_ID", "client_id": "DIALO_GRAPH_CLIENT_ID",
             "client_secret": "DIALO_GRAPH_CLIENT_SECRET"}
BORROWED_SUFFIXES = {"tenant_id": "TENANT_ID", "client_id": "CLIENT_ID", "client_secret": "CLIENT_SECRET"}


@dataclass(frozen=True)
class MailConfig:
    tenant_id: str = ""
    client_id: str = ""
    client_secret: str = field(default="", repr=False)
    sender: str = ""
    public_url: str = "http://dialo.localhost:3220"
    logo_url: str = ""
    borrowed: bool = False          # the credentials are another app's (DIALO_MS_ENV_PREFIX), not Dialo's own
    sender_name: str = SENDER_NAME  # the From name of emails that don't name a person ("Asha via Dialo")
    reply_to: str = ""              # a Reply-To address, only when configured
    transport: str = "graph"        # "graph", "gmail", or "invalid" (DIALO_MAIL_TRANSPORT named something else)
    gmail: GmailCredentials = field(default_factory=GmailCredentials)

    @property
    def configured(self) -> bool:
        if self.transport == "gmail":    # the sender is optional: Gmail then uses the authorised mailbox
            return self.gmail.complete and (not self.sender or bool(EMAIL.fullmatch(self.sender)))
        if self.transport != "graph":
            return False
        return bool(TENANT.fullmatch(self.tenant_id) and self.client_id and self.client_secret
                    and EMAIL.fullmatch(self.sender))

    @property
    def provider(self) -> str:
        """The active transport's name for people (never a secret)."""
        return TRANSPORTS.get(self.transport, "an unknown transport")

    @property
    def sender_label(self) -> str:
        return self.sender or "the authorised Gmail mailbox"

    @property
    def why_not(self) -> str:
        """'' when email is set up; otherwise why not, naming the settings to fix (never a value)."""
        if self.configured:
            return ""
        if self.transport == "gmail":
            return BAD_SENDER if self.gmail.complete else (self.gmail.problem or NOT_SET)
        if self.transport != "graph":
            return "DIALO_MAIL_TRANSPORT names an unknown transport: use graph or gmail."
        return _graph_problem(self)


BAD_SENDER = "DIALO_MAIL_SENDER isn't an email address."


def _names(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _graph_problem(config: MailConfig) -> str:
    # the secret is described rather than named: pages that show this keep every *SECRET* setting name off them
    named = {**OWN_NAMES, "client_secret": "its client secret"}
    missing = [name for key, name in named.items() if not getattr(config, key)]
    missing += [] if config.sender else ["DIALO_MAIL_SENDER"]
    if missing:
        return f"Microsoft 365 email needs {_names(missing)}."
    if not TENANT.fullmatch(config.tenant_id):
        return "DIALO_GRAPH_TENANT_ID isn't a tenant id or domain."
    return BAD_SENDER


def _env_file(path: str) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return values
    for line in text.splitlines():
        name, sep, value = line.strip().partition("=")
        if sep and name and not name.startswith("#"):
            values[name.strip().removeprefix("export ").strip()] = value.strip().strip("\"'")
    return values


def _credentials(env: dict) -> tuple[dict, bool]:
    """Dialo's own DIALO_GRAPH_* first (environment, then the env file); another app's prefixed names only from
    the env file, only when DIALO_MS_ENV_PREFIX names the prefix, and only when Dialo's own aren't there."""
    file = _env_file(env["DIALO_GRAPH_ENV_FILE"]) if env.get("DIALO_GRAPH_ENV_FILE") else {}
    own = {key: (env.get(name) or file.get(name) or "").strip() for key, name in OWN_NAMES.items()}
    prefix = str(env.get("DIALO_MS_ENV_PREFIX") or "").strip().rstrip("_")
    if all(own.values()) or not prefix:
        return own, False
    borrowed = {key: (file.get(f"{prefix}_{suffix}") or "").strip() for key, suffix in BORROWED_SUFFIXES.items()}
    return (borrowed, True) if all(borrowed.values()) else (own, False)


def _transport(env: dict) -> str:
    chosen = str(env.get("DIALO_MAIL_TRANSPORT") or "graph").strip().lower()
    return chosen if chosen in TRANSPORTS else "invalid"


def load_mail_config(env=None) -> MailConfig:
    env = dict(os.environ if env is None else env)
    transport = _transport(env)
    found, borrowed = _credentials(env) if transport == "graph" else ({}, False)
    gmail = load_gmail_credentials(env) if transport == "gmail" else GmailCredentials()
    logo = env.get("DIALO_EMAIL_LOGO_URL", "").strip()
    name = re.sub(r"[\x00-\x1f\x7f]+", " ", env.get("DIALO_MAIL_SENDER_NAME", "")).strip()[:120]
    reply_to = env.get("DIALO_MAIL_REPLY_TO", "").strip()
    return MailConfig(**found, borrowed=borrowed, transport=transport, gmail=gmail, sender_name=name or SENDER_NAME,
                      reply_to=reply_to if valid_address(reply_to) else "", sender=env.get("DIALO_MAIL_SENDER", "").strip(),
                      public_url=env.get("DIALO_PUBLIC_URL", "").strip() or MailConfig.public_url,
                      logo_url=logo if logo.startswith("https://") else "")


class GraphMailer:
    def __init__(self, config: MailConfig, client: httpx.Client | None = None) -> None:
        self.config = config
        self._client = client or httpx.Client(timeout=30)
        self._token, self._expires = "", 0.0

    def _access_token(self) -> str:
        if self._token and time.monotonic() < self._expires:
            return self._token
        c = self.config
        try:
            response = self._client.post(f"{LOGIN}/{c.tenant_id}/oauth2/v2.0/token", data={
                "grant_type": "client_credentials", "client_id": c.client_id, "client_secret": c.client_secret,
                "scope": "https://graph.microsoft.com/.default"})
        except httpx.HTTPError as error:
            raise MailError(f"Can't reach Microsoft sign-in ({error.__class__.__name__}).") from error
        if response.status_code >= 400:
            raise MailError(f"Microsoft sign-in refused Dialo's app ({response.status_code}: {_code(response)}).")
        payload = response.json()
        self._token = str(payload.get("access_token") or "")
        self._expires = time.monotonic() + max(60, int(payload.get("expires_in") or 300)) - 60
        return self._token

    def send(self, email: Email, to: list[str]) -> None:
        if not self.config.configured:
            raise MailError("Email isn't set up: Dialo can only preview emails.")
        recipients = clean_recipients(to)
        message = {"subject": email.subject[:250], "body": {"contentType": "HTML", "content": email.html},
                   "toRecipients": [{"emailAddress": {"address": r}} for r in recipients]}
        # "Asha via Dialo" or the configured name, still sent from Dialo's own mailbox
        name = email.from_name or self.config.sender_name
        message["from"] = {"emailAddress": {"address": self.config.sender, "name": name[:120]}}
        if self.config.reply_to:
            message["replyTo"] = [{"emailAddress": {"address": self.config.reply_to}}]
        url = f"{GRAPH}/users/{quote(self.config.sender, safe='@')}/sendMail"
        headers = {"Authorization": f"Bearer {self._access_token()}"}
        try:
            response = self._client.post(url, json={"message": message, "saveToSentItems": False}, headers=headers)
        except httpx.TimeoutException as error:
            raise MailUncertain("Microsoft Graph didn't answer in time: the email may or may not have gone. "
                                "Check the mailbox before sending it again.") from error
        except httpx.HTTPError as error:
            raise MailError(f"Can't reach Microsoft Graph ({error.__class__.__name__}).") from error
        if response.status_code >= 300:
            raise MailError(f"Microsoft Graph refused the email ({response.status_code}: {_code(response)}).")


def make_mailer(config: MailConfig, client: httpx.Client | None = None):
    """The mailer for the configured transport (Graph unless DIALO_MAIL_TRANSPORT=gmail)."""
    return GmailMailer(config, client) if config.transport == "gmail" else GraphMailer(config, client)


def _code(response: httpx.Response) -> str:
    """The error code Microsoft gives (never the response text, which can echo what was sent)."""
    try:
        payload = response.json()
    except (ValueError, json.JSONDecodeError):
        return "no details"
    error = payload.get("error") if isinstance(payload, dict) else None
    code = error.get("code") if isinstance(error, dict) else error
    return re.sub(r"[^A-Za-z0-9_.-]", "", str(code or "no details"))[:60]
