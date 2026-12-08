"""Webhook events, and a test delivery to a person's own webhook.

The engine sends real events (webhook.v1 envelopes) and keeps their delivery log. It has no "send a test"
endpoint, so Dialo sends the test itself, in the same envelope shape. The target must resolve only to
public addresses, and the request is pinned to the address that was checked (the host name still goes in
the Host header and TLS SNI), so a link can't be turned against the internal network. Tests are unsigned:
the engine never hands the signing secret back.
"""
from __future__ import annotations

import ipaddress
import json
import socket
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable
from urllib.parse import urlparse, urlunparse
from uuid import uuid4

import httpx

# (engine event name, label, what it means): the engine's webhook.v1 event types
EVENTS = (
    ("meeting.completed", "Meeting completed", "The call ended and its transcript is final"),
    ("meeting.started", "Meeting started", "The notetaker is in the meeting"),
    ("meeting.status_change", "Every status change", "Joining, in the lobby, recording, leaving, done"),
    ("bot.failed", "Notetaker failed", "The notetaker couldn't join, or stopped with an error"),
)
DEFAULT_ENABLED = frozenset({"meeting.completed"})      # what the engine sends when nothing is chosen
API_VERSION = "2026-03-01"
TIMEOUT_S = 5.0

Resolver = Callable[..., list]


class WebhookTestError(RuntimeError):
    pass


@dataclass(frozen=True)
class TestResult:
    __test__ = False          # not a pytest test class
    ok: bool
    status_code: int | None
    message: str
    elapsed_ms: int


def enabled_events(config: dict | None) -> dict[str, bool]:
    """Every event and whether it is sent, by the engine's rule: an explicit choice wins, else the default."""
    chosen = config if isinstance(config, dict) else {}
    return {name: bool(chosen[name]) if name in chosen and chosen[name] is not None else name in DEFAULT_ENABLED
            for name, _label, _about in EVENTS}


def events_from_form(names) -> dict[str, bool]:
    """The full event map from the ticked boxes (unknown names are ignored)."""
    ticked = {str(n) for n in names or ()}
    return {name: name in ticked for name, _label, _about in EVENTS}


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    mapped = getattr(ip, "ipv4_mapped", None)
    return (mapped or ip).is_global


def public_address(host: str, port: int, resolver: Resolver = socket.getaddrinfo) -> str:
    """The address to connect to: every address the name resolves to must be public."""
    try:
        found = resolver(host, port, 0, socket.SOCK_STREAM)
    except (OSError, UnicodeError) as error:
        raise WebhookTestError("Dialo couldn't look up that host name.") from error
    addresses = [info[4][0] for info in found or []]
    if not addresses:
        raise WebhookTestError("That host name doesn't resolve to any address.")
    if not all(_is_public(a) for a in addresses):
        raise WebhookTestError("That link resolves to an address that isn't public, so Dialo won't call it.")
    return addresses[0]


def test_envelope(now: datetime | None = None) -> dict:
    return {"event_id": f"evt_test_{uuid4().hex}", "event_type": "webhook.test", "api_version": API_VERSION,
            "created_at": (now or datetime.now(timezone.utc)).isoformat(),
            "data": {"message": "A test event from Dialo. Real events carry the meeting."}}


test_envelope.__test__ = False


def _pinned(url: str, address: str) -> tuple[str, str]:
    """(the URL with the checked address in place of the host, the Host header value)."""
    parsed = urlparse(url)
    port = f":{parsed.port}" if parsed.port else ""
    literal = f"[{address}]" if ":" in address else address
    return urlunparse((parsed.scheme, literal + port, parsed.path or "/", "", parsed.query, "")), parsed.hostname + port


def send_test(url: str, *, resolver: Resolver = socket.getaddrinfo, transport: httpx.BaseTransport | None = None,
              now: datetime | None = None) -> TestResult:
    """POST one test event. Never raises: the outcome is the result."""
    started = time.monotonic()
    elapsed = lambda: int((time.monotonic() - started) * 1000)     # noqa: E731
    parsed = urlparse(url or "")
    if parsed.scheme != "https" or not parsed.hostname:
        return TestResult(False, None, "The webhook must be an https link.", 0)
    try:
        target, host_header = _pinned(url, public_address(parsed.hostname, parsed.port or 443, resolver))
    except WebhookTestError as error:
        return TestResult(False, None, str(error), elapsed())
    body = json.dumps(test_envelope(now)).encode()
    headers = {"Content-Type": "application/json", "Host": host_header, "User-Agent": "Dialo-Webhook-Test",
               "X-Dialo-Test": "1"}
    try:
        with httpx.Client(transport=transport, timeout=TIMEOUT_S, follow_redirects=False) as client:
            response = client.post(target, content=body, headers=headers,
                                   extensions={"sni_hostname": parsed.hostname})
    except httpx.TimeoutException:
        return TestResult(False, None, f"Your link didn't answer within {int(TIMEOUT_S)} seconds.", elapsed())
    except httpx.HTTPError as error:
        return TestResult(False, None, f"Dialo couldn't connect ({error.__class__.__name__}).", elapsed())
    code = response.status_code
    if 300 <= code < 400:
        return TestResult(False, code, f"Your link answered {code} (a redirect). Webhooks don't follow redirects.",
                          elapsed())
    if code >= 400:
        return TestResult(False, code, f"Your link answered {code}.", elapsed())
    return TestResult(True, code, f"Delivered: your link answered {code}.", elapsed())
