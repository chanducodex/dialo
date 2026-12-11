"""One error type for everything the adapter refuses or relays; it always renders as clear JSON."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


class AdapterError(Exception):
    """An error with the HTTP status the engine's client should see.

    `extra` carries attribution only (provider name, provider status, a short machine code), never
    provider message text: provider error bodies are not passed on or logged.
    """

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        error_type: str = "invalid_request_error",
        retry_after: int | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(f"{code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.error_type = error_type
        self.retry_after = retry_after
        self.extra: dict[str, Any] = dict(extra or {})

    def body(self) -> dict[str, Any]:
        """OpenAI-shaped error object, which the engine reads as the failure detail."""
        return {"error": {"message": self.message, "type": self.error_type, "code": self.code, **self.extra}}

    def headers(self) -> dict[str, str]:
        out: dict[str, str] = {}
        if self.retry_after is not None:
            out["Retry-After"] = str(self.retry_after)
        if self.status == 401 and self.code == "unauthorized":
            out["WWW-Authenticate"] = "Bearer"
        return out
