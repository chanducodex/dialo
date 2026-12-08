"""Showing comments: the text escaped, @mentions of real people highlighted, and short snippets for the
notifications and emails a comment causes."""
from __future__ import annotations

import re

from markupsafe import Markup, escape

from dialo_intel.call_stats import clock

SNIPPET = 140


def render_body(body: str, mention_names: list[str]) -> Markup:
    """Escaped text with line breaks kept and each '@Name' of a mentioned person wrapped for styling."""
    if not body:
        return Markup("")
    names = sorted({n for n in mention_names if n}, key=len, reverse=True)
    if not names:
        return Markup(escape(body)).replace("\n", Markup("<br>"))
    pattern = re.compile("(" + "|".join("@" + re.escape(n) for n in names) + r")(?![\w.-])", re.IGNORECASE)
    parts, last = [], 0
    for match in pattern.finditer(body):
        parts.append(escape(body[last:match.start()]))
        parts.append(Markup('<span class="mention">') + escape(match.group(0)) + Markup("</span>"))
        last = match.end()
    parts.append(escape(body[last:]))
    return Markup("").join(parts).replace("\n", Markup("<br>"))


def snippet(body: str, width: int = SNIPPET) -> str:
    text = " ".join((body or "").split())
    return text if len(text) <= width else text[: width - 1].rstrip() + "…"


def moment(at_seconds: float | None) -> str:
    """'at 12:34' for a comment pinned to the recording, else ''."""
    return f"at {clock(int(at_seconds * 1000))}" if at_seconds is not None else ""
