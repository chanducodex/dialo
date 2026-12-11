"""Send Dialo's emails through the Gmail API (DIALO_MAIL_TRANSPORT=gmail).

Credentials come only from the environment or a file, never from code:
- DIALO_GMAIL_TOKEN_FILE: path to a JSON file with `refresh_token`, `client_id` and `client_secret`
  (the file Google's OAuth tools write for an authorised user), or
- DIALO_GMAIL_TOKEN_JSON: the same JSON object as a string. When both are set the file wins.
- DIALO_MAIL_SENDER (optional): the From address. Gmail only honours the authorised mailbox or one of its
  "send as" aliases; without it Gmail uses the authorised mailbox.

Every send first trades the refresh token for a short-lived access token at Google's token endpoint (the
endpoint is fixed here, whatever the file says), then posts one base64url RFC 2822 message to
users/me/messages/send. No token, secret or code value is ever logged or put in an error message.
"""
from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass, field, replace
from email.headerregistry import Address
from email.message import EmailMessage
from email.policy import SMTP
from pathlib import Path

import httpx

from dialo_intel.mail_common import MailError, MailUncertain, clean_recipients
from dialo_intel.notify import Email

TOKEN_URL = "https://oauth2.googleapis.com/token"
SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
SUBJECT_MAX, NAME_MAX = 250, 120
LINE_BREAKS = re.compile(r"[\x00-\x1f\x7f\x85  ]+")
MAX_TOKEN_JSON = 20_000


@dataclass(frozen=True)
class GmailCredentials:
    refresh_token: str = field(default="", repr=False)
    client_id: str = ""
    client_secret: str = field(default="", repr=False)
    problem: str = ""               # why they are incomplete, naming the setting (never a value)

    @property
    def complete(self) -> bool:
        return bool(self.refresh_token and self.client_id and self.client_secret)


NOT_SET = "Gmail needs DIALO_GMAIL_TOKEN_FILE or DIALO_GMAIL_TOKEN_JSON."
FROM_FILE = "The Gmail token file (DIALO_GMAIL_TOKEN_FILE)"


def _parse(text: str, source: str) -> GmailCredentials:
    """The three values out of a JSON object; anything unusable is "not set up", with the reason."""
    if len(text) > MAX_TOKEN_JSON:
        return GmailCredentials(problem=f"{source} is too long to be a Gmail token.")
    try:
        found = json.loads(text) if text else {}
    except ValueError:
        found = None
    if not isinstance(found, dict):
        return GmailCredentials(problem=f"{source} isn't valid JSON.")
    values = {name: found.get(name) for name in ("refresh_token", "client_id", "client_secret")}
    parsed = GmailCredentials(**{name: value.strip() for name, value in values.items() if isinstance(value, str)})
    return parsed if parsed.complete else replace(
        parsed, problem=f"{source} lacks refresh_token, client_id or client_secret.")


def load_gmail_credentials(env: dict) -> GmailCredentials:
    path = str(env.get("DIALO_GMAIL_TOKEN_FILE") or "").strip()
    if path:
        try:
            return _parse(Path(path).read_text(encoding="utf-8").strip(), FROM_FILE)
        except (OSError, ValueError):
            return GmailCredentials(problem=f"{FROM_FILE} can't be read.")
    raw = str(env.get("DIALO_GMAIL_TOKEN_JSON") or "").strip()
    return _parse(raw, "DIALO_GMAIL_TOKEN_JSON") if raw else GmailCredentials(problem=NOT_SET)


def _line(value: str) -> str:
    """One header line: no CR, LF or other control characters, so a value can never start another header."""
    return LINE_BREAKS.sub(" ", str(value or "")).strip()


def build_message(email: Email, to: list[str], sender: str = "", sender_name: str = "", reply_to: str = "") -> bytes:
    """The RFC 2822 message: multipart/alternative (plain text, then HTML), UTF-8 throughout, a non-ASCII
    subject or name encoded per RFC 2047. The From name is the email's own ("Asha via Dialo") or `sender_name`. With no
    sender there is no From line and Gmail uses the mailbox. Reply-To is added only when given."""
    message = EmailMessage(policy=SMTP)
    message["Subject"] = _line(email.subject)[:SUBJECT_MAX]
    if sender:
        name = _line(email.from_name) or _line(sender_name)
        message["From"] = Address(display_name=name[:NAME_MAX], addr_spec=_line(sender))
    if reply_to:
        message["Reply-To"] = Address(addr_spec=_line(reply_to))
    message["To"] = ", ".join(_line(address) for address in to)
    message.set_content(email.text or "")
    message.add_alternative(email.html or "", subtype="html")
    return message.as_bytes()


def _reason(response: httpx.Response) -> str:
    """The error name Google gives (never the response text, which can echo what was sent)."""
    try:
        payload = response.json()
    except ValueError:
        return "no details"
    error = payload.get("error") if isinstance(payload, dict) else None
    named = (error.get("status") if isinstance(error, dict) else error) or "no details"
    return re.sub(r"[^A-Za-z0-9_.-]", "", str(named))[:60] or "no details"


class GmailMailer:
    def __init__(self, config, client: httpx.Client | None = None) -> None:
        self.config = config
        self._client = client or httpx.Client(timeout=30)

    def _access_token(self) -> str:
        c = self.config.gmail
        try:
            response = self._client.post(TOKEN_URL, data={
                "grant_type": "refresh_token", "refresh_token": c.refresh_token,
                "client_id": c.client_id, "client_secret": c.client_secret})
        except httpx.HTTPError as error:
            raise MailError(f"Can't reach Google sign-in ({error.__class__.__name__}).") from error
        if response.status_code >= 400:
            raise MailError(f"Google refused Dialo's Gmail sign-in ({response.status_code}: {_reason(response)}).")
        try:
            token = response.json().get("access_token")
        except (ValueError, AttributeError):
            token = None
        if not isinstance(token, str) or not token:
            raise MailError("Google's sign-in answer had no access token.")
        return token

    def send(self, email: Email, to: list[str]) -> None:
        if not self.config.configured:
            raise MailError("Email isn't set up: Dialo can only preview emails.")
        raw = base64.urlsafe_b64encode(build_message(email, clean_recipients(to), self.config.sender, self.config.sender_name,
                                       self.config.reply_to)).decode("ascii")
        headers = {"Authorization": f"Bearer {self._access_token()}"}
        try:
            response = self._client.post(SEND_URL, json={"raw": raw}, headers=headers)
        except httpx.TimeoutException as error:
            raise MailUncertain("Gmail didn't answer in time: the email may or may not have gone. "
                                "Check the mailbox before sending it again.") from error
        except httpx.HTTPError as error:
            raise MailError(f"Can't reach Gmail ({error.__class__.__name__}).") from error
        if response.status_code >= 300:
            raise MailError(f"Gmail refused the email ({response.status_code}: {_reason(response)}).")
