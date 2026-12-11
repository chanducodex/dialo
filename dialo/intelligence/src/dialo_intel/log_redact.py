"""What Dialo's own logs may say. Secrets that travel in URLs are blanked wherever a line comes from, the access log
included: share-link tokens (/s/<token>, also URL-encoded in ?next=), guests' signed opt-out links (/optout/<link>),
set-password tokens (token=...), and search words, sign-in codes and passcodes in a query string (q=, code=, ...).
Errors are described by their kind, how many problems they found and where, never by the values involved (a model's
output, a meeting link)."""
from __future__ import annotations

import logging
import re

SHARE_TOKEN = re.compile(r"(/s/|%2[Ff]s%2[Ff])[A-Za-z0-9_-]+")
OPT_OUT_TOKEN = re.compile(r"(/optout/|%2[Ff]optout%2[Ff])[A-Za-z0-9._-]+")
LINK_TOKEN = re.compile(r"(token=)[^&\s\"]+")
# query values that are secrets or meeting content: search words, Microsoft's sign-in code and state, passcodes
SECRET_QUERY = re.compile(r"([?&](?:q|find|code|state|session_state|passcode|pwd)=)[^&#\s\"]+", re.I)
MAX_PLACES = 3


def redact(text: str) -> str:
    """`text` with share-link, opt-out link and set-password tokens, and secret query values, replaced by "…"."""
    links = OPT_OUT_TOKEN.sub(r"\1…", SHARE_TOKEN.sub(r"\1…", text))
    return SECRET_QUERY.sub(r"\1…", LINK_TOKEN.sub(r"\1…", links))


def endpoint(path: str) -> str:
    """A request path fit for a log line: no query string (search words, passcodes) and no link tokens."""
    return redact(str(path).split("?", 1)[0])


def _places(error: BaseException) -> list[str]:
    try:
        found = error.errors(include_input=False)          # pydantic: where each problem is, without the values
    except Exception:
        return []
    return [".".join(str(part) for part in item.get("loc", ())) for item in found[:MAX_PLACES]]


def describe_error(error: BaseException) -> str:
    """The error's kind, plus a status or a problem count and places when it has them: "ValidationError
    (2 problems: score, stage)", "EngineError (503)". Never its message, which can quote what failed."""
    name = error.__class__.__name__
    counted = getattr(error, "error_count", None)
    if callable(counted):
        try:
            count = int(counted())
        except Exception:
            return name
        places = ", ".join(p for p in _places(error) if p)
        return f"{name} ({count} problem{'' if count == 1 else 's'}{': ' + places if places else ''})"
    status = getattr(error, "status", None)
    return f"{name} ({status})" if isinstance(status, int) else name


class RedactSecrets(logging.Filter):
    """Blank link tokens out of a log record's finished message (formatted first, so a token split between the
    message and its arguments is caught too)."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:                       # a malformed record: leave it to logging's own error report
            return True
        cleaned = redact(message)
        if cleaned != message:
            record.msg, record.args = cleaned, ()
        return True


class RedactAccessLine(logging.Filter):
    """The same for the web server's access log, keeping the record's arguments as they are: its formatter reads
    them one by one (client, method, path, version, status), so only the text inside each is changed."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(redact(a) if isinstance(a, str) else a for a in record.args)
        if isinstance(record.msg, str):
            record.msg = redact(record.msg)
        return True


ACCESS_LOGGER = "uvicorn.access"


def install(logger: logging.Logger | None = None) -> None:
    """Put the filter on every handler of `logger` (the root logger, where the "dialo" loggers' lines are written)
    and the access-line filter on the web server's access logger (its own handler doesn't pass through the root),
    once each. Filters on a logger survive the web server's own logging setup."""
    for handler in (logger or logging.getLogger()).handlers:
        if not any(isinstance(f, RedactSecrets) for f in handler.filters):
            handler.addFilter(RedactSecrets())
    access = logging.getLogger(ACCESS_LOGGER)
    if not any(isinstance(f, RedactAccessLine) for f in access.filters):
        access.addFilter(RedactAccessLine())
