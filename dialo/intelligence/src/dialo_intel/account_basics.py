"""What every sign-in and user-management path shares: its error types and the email check."""
from __future__ import annotations

import re

EMAIL_RE = re.compile(r"^[^\s@<>\"']+@[^\s@<>\"']+\.[^\s@<>\"']+$")
MAX_EMAIL_LENGTH = 254


class SignInError(RuntimeError):
    """A reason the person can read on the sign-in page."""


class AccountError(RuntimeError):
    """A user-management request that can't be done (shown to the admin)."""


class PermissionDenied(RuntimeError):
    pass


def normalise_email(raw: str) -> str | None:
    email = (raw or "").strip().lower()
    return email if len(email) <= MAX_EMAIL_LENGTH and EMAIL_RE.fullmatch(email) else None
