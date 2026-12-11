"""Posting to a Teams channel through a Teams Workflows webhook ("Post to a channel when a webhook request is
received"): no Entra app, no sign-in, just the flow's link.

A link is accepted only as https on a Microsoft host that runs such flows, with no credentials and no other port.
The link carries its own signature (`sig=`), so it is a secret: people see it as `channel_label` (the host and a short
fingerprint), it is never logged (the HTTP client's request line is hidden too), and errors never repeat it.

`post_card` sends one Adaptive Card and says how it ended: posted, worth trying again (no connection, a 429 or a
5xx), or uncertain (the request went and the answer was lost, so the card may be in the channel: never retried by
itself). Nothing here decides what to post or when; see `alert_delivery`. `TeamsChannels` keeps the saved links.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from dialo_intel.db import connect
from dialo_intel.user_tz import as_datetime

TEAMS_HOSTS = ("logic.azure.com", "powerplatform.com", "webhook.office.com")
MAX_URL = 2000
TIMEOUT_S = 10.0
CARD_TYPE = "application/vnd.microsoft.card.adaptive"
TEAM = "team"                         # the admin's channel for the whole team; a person's is "user:<id>"
LINK_IN_TEXT = re.compile(r"https://[^\s\"'<>]*(?:" + "|".join(re.escape(h) for h in TEAMS_HOSTS) + r")[^\s\"'<>]*",
                          re.I)

SCHEMA = """
CREATE TABLE IF NOT EXISTS teams_channels (
    owner TEXT PRIMARY KEY, url TEXT NOT NULL, set_by INTEGER NOT NULL, set_at TEXT NOT NULL);
"""


# ---- the link --------------------------------------------------------------------------------------------------
def _teams_host(host: str) -> bool:
    return any(host == h or host.endswith("." + h) for h in TEAMS_HOSTS)


def clean_teams_url(raw: str) -> str | None:
    """The link when it is a Teams Workflows (or Office connector) webhook on a Microsoft host; else None."""
    url = (raw or "").strip()
    if not url or len(url) > MAX_URL or any(ch.isspace() for ch in url) or "\\" in url:
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme != "https" or "@" in parts.netloc or port not in (None, 443) or not _teams_host(host):
        return None
    return url


def channel_label(url: str) -> str:
    """How a saved link shows: its host and a short fingerprint, never its path or signature."""
    host = (urlsplit(url or "").hostname or "Teams").lower()
    return f"{host} · {hashlib.sha256((url or '').encode('utf-8')).hexdigest()[:6]}"


class HideTeamsLinks(logging.Filter):
    """Replace any Teams webhook link in a log line with its label (the HTTP client logs every request's URL)."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        cleaned = LINK_IN_TEXT.sub(lambda m: channel_label(m.group(0)), message)
        if cleaned != message:
            record.msg, record.args = cleaned, ()
        return True


HIDE_LINKS = HideTeamsLinks()
if HIDE_LINKS not in logging.getLogger("httpx").filters:
    logging.getLogger("httpx").addFilter(HIDE_LINKS)


# ---- posting ---------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class PostResult:
    ok: bool
    status_code: int | None
    message: str
    retry: bool = False           # worth trying again later
    uncertain: bool = False       # the card may have been posted: never retried by itself


def message_for(card: dict) -> dict:
    """The body Teams Workflows expects: a message with the Adaptive Card as its one attachment."""
    return {"type": "message", "attachments": [{"contentType": CARD_TYPE, "contentUrl": None, "content": card}]}


def _answered(code: int) -> PostResult:
    if 200 <= code < 300:
        return PostResult(True, code, f"Posted: Teams answered {code}.")
    if 300 <= code < 400:
        return PostResult(False, code, f"Teams answered {code} (a redirect). Check the workflow link.")
    if code == 429 or code >= 500:
        return PostResult(False, code, f"Teams answered {code}. Dialo will try again.", retry=True)
    return PostResult(False, code, f"Teams answered {code}. Check that the workflow is still on.")


def post_card(url: str, card: dict, *, transport: httpx.BaseTransport | None = None,
              timeout_s: float = TIMEOUT_S) -> PostResult:
    """POST one card to a Teams workflow link. Never raises, never follows a redirect: the outcome is the result."""
    target = clean_teams_url(url)
    if target is None:
        return PostResult(False, None, "That isn't a Teams workflow link.")
    body = json.dumps(message_for(card)).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": "Dialo"}
    try:
        with httpx.Client(transport=transport, timeout=timeout_s, follow_redirects=False) as client:
            response = client.post(target, content=body, headers=headers)
    except (httpx.InvalidURL, httpx.UnsupportedProtocol, ValueError):        # never sent: the link itself is wrong
        return PostResult(False, None, "That isn't a Teams workflow link.")
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as error:
        return PostResult(False, None, f"Dialo couldn't reach Teams ({error.__class__.__name__}). It will try again.",
                          retry=True)
    except httpx.HTTPError as error:
        return PostResult(False, None, f"Teams didn't answer ({error.__class__.__name__}): the card may have been "
                                       "posted, so Dialo won't send it again by itself.", uncertain=True)
    return _answered(response.status_code)


# ---- the saved links -------------------------------------------------------------------------------------------
def personal(user_id: int) -> str:
    return f"user:{int(user_id)}"


class TeamsChannels:
    """The Teams workflow links people saved: one per person ("user:<id>"), and the admin's team channel ("team")."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = connect(path)
        with self._lock, self._db:
            self._db.executescript(SCHEMA)

    def url(self, owner: str) -> str:
        with self._lock:
            found = self._db.execute("SELECT url FROM teams_channels WHERE owner = ?", (owner,)).fetchone()
        return found[0] if found else ""

    def saved_at(self, owner: str) -> datetime | None:
        """When this channel's link was saved (a replaced link counts from its replacement); None when there is none."""
        with self._lock:
            found = self._db.execute("SELECT set_at FROM teams_channels WHERE owner = ?", (owner,)).fetchone()
        return as_datetime(found[0]) if found else None

    def save(self, owner: str, url: str, by_user_id: int, now: datetime | None = None) -> None:
        clean = clean_teams_url(url)
        if clean is None:
            raise ValueError("That isn't a Teams workflow link.")
        at = (now or datetime.now(timezone.utc)).isoformat()
        with self._lock, self._db:
            self._db.execute("INSERT INTO teams_channels VALUES (?, ?, ?, ?) ON CONFLICT(owner) DO UPDATE "
                             "SET url = excluded.url, set_by = excluded.set_by, set_at = excluded.set_at",
                             (owner, clean, int(by_user_id), at))

    def remove(self, owner: str) -> bool:
        with self._lock, self._db:
            return self._db.execute("DELETE FROM teams_channels WHERE owner = ?", (owner,)).rowcount > 0

    def owners(self) -> list[str]:
        with self._lock:
            return [r[0] for r in self._db.execute("SELECT owner FROM teams_channels ORDER BY owner")]
