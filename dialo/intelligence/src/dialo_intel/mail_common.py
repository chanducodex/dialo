"""What every mail transport (Microsoft Graph, Gmail) shares: the error types, the address check and the
recipient limit. Messages in these errors are safe to show people: never a secret, never message content."""
from __future__ import annotations

import re

EMAIL = re.compile(r"[^@\s<>\"',;]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
MAX_RECIPIENTS = 50


class MailError(RuntimeError):
    """Sending failed or isn't set up; the message is safe to show (never a secret)."""


class MailUncertain(MailError):
    """The provider didn't answer in time after the email was handed over: it may have gone. Never retried by itself."""


def valid_address(address: str) -> bool:
    return bool(EMAIL.fullmatch(str(address or "").strip()))


def clean_recipients(to) -> list[str]:
    """The recipients, trimmed; MailError when there are none, too many, or one isn't a usable address."""
    recipients = [str(r).strip() for r in to]
    if not recipients or len(recipients) > MAX_RECIPIENTS or not all(EMAIL.fullmatch(r) for r in recipients):
        raise MailError("Those recipients can't be used.")
    return recipients
