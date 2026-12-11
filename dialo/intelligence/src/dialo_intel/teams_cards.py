"""The Adaptive Cards Dialo posts to Teams channels: a meeting recap, a deal warning and a test card.

A recap carries the meeting's title, when it was (Teams shows it in each reader's own time zone), a short summary,
the next steps and a link back to Dialo. Quotes from the call and scores are left out unless the admin allows them.
Meeting text is untrusted (people outside the company shape it), so links written in it become plain words with
their real domain and lose any query string, as in Dialo's emails.
"""
from __future__ import annotations

from datetime import datetime, timezone

from dialo_intel.deal_alerts import DealWarning
from dialo_intel.meeting_view import stored_title
from dialo_intel.models import StoredAnalysis
from dialo_intel.untrusted_links import for_email

SCHEMA = "http://adaptivecards.io/schemas/adaptive-card.json"
VERSION = "1.4"
SUMMARY_CHARS = 600
STEPS_SHOWN = 5
QUOTES_SHOWN = 2
SEVERITY_WORDS = {"high": "High", "medium": "Medium", "low": "Low"}


def plain(text: str, limit: int = 400) -> str:
    """Meeting text fit for a card: one paragraph, links defused, at most `limit` characters."""
    words = " ".join(for_email(text or "").split())
    return words if len(words) <= limit else words[:limit].rsplit(" ", 1)[0].rstrip(",;:- ") + "…"


def _text(text: str, **style) -> dict:
    return {"type": "TextBlock", "text": text, "wrap": True, **style}


def _card(body: list[dict], actions: list[tuple[str, str]]) -> dict:
    return {"type": "AdaptiveCard", "$schema": SCHEMA, "version": VERSION, "body": body,
            "actions": [{"type": "Action.OpenUrl", "title": title, "url": url} for title, url in actions]}


def _when(started: datetime | None) -> list[dict]:
    if started is None:
        return []
    stamp = (started if started.tzinfo else started.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    iso = stamp.strftime("%Y-%m-%dT%H:%M:%SZ")
    return [_text(f"{{{{DATE({iso}, SHORT)}}}} at {{{{TIME({iso})}}}}", isSubtle=True, spacing="None")]


def _list(heading: str, items: list[str]) -> list[dict]:
    if not items:
        return []
    return [_text(heading, weight="Bolder", spacing="Medium"),
            *(_text(f"• {item}", spacing="Small") for item in items)]


def _quotes(stored: StoredAnalysis) -> list[str]:
    a = stored.analysis
    said = [s.quote for s in a.buying_signals] + [r.quote for r in a.risk_flags]
    return [f"“{plain(q, 200)}”" for q in said if q.strip()][:QUOTES_SHOWN]


def _scores(stored: StoredAnalysis) -> list[dict]:
    a = stored.analysis
    return [{"type": "FactSet", "spacing": "Medium", "facts": [
        {"title": "Lead score", "value": f"{a.lead_score.score}/100"},
        {"title": "Sentiment", "value": f"{plain(a.sentiment.overall, 20)} ({a.sentiment.score}/100)"}]}]


def recap_card(stored: StoredAnalysis, link: str, *, quotes: bool, scores: bool) -> dict:
    """One meeting's recap for a channel."""
    a = stored.analysis
    steps = [plain(s, 200) for s in a.next_steps if s.strip()][:STEPS_SHOWN]
    body = [_text("Meeting notes from Dialo", size="Small", isSubtle=True),
            _text(plain(stored_title(stored), 120), size="Large", weight="Bolder", spacing="None"),
            *_when(stored.meeting.started_at),
            _text(plain(a.summary, SUMMARY_CHARS)),
            *_list("Next steps", steps),
            *(_scores(stored) if scores else []),
            *(_list("In their words", _quotes(stored)) if quotes else [])]
    return _card(body, [("Open in Dialo", link)])


def warning_card(warning: DealWarning, meeting_link: str, account_link: str) -> dict:
    """One deal warning, with the question to ask and the meeting that shows it."""
    body = [_text("Deal warning from Dialo", size="Small", isSubtle=True),
            _text(f"{plain(warning.account_name, 80)}: {warning.label}", size="Large", weight="Bolder",
                  spacing="None"),
            _text(plain(warning.detail)),
            {"type": "FactSet", "spacing": "Medium", "facts": [
                {"title": "Severity", "value": SEVERITY_WORDS.get(warning.severity, warning.severity)},
                {"title": "Confidence", "value": SEVERITY_WORDS.get(warning.confidence, warning.confidence)},
                {"title": "Seen in", "value": plain(warning.meeting_title, 120)}]},
            _text("Ask on the next call", weight="Bolder", spacing="Medium"),
            _text(plain(warning.question, 300), spacing="Small")]
    return _card(body, [("Open the meeting", meeting_link), ("Open the account", account_link)])


def test_card(base_url: str) -> dict:
    """What 'Send test' posts: proof the link works, and what will come."""
    body = [_text("A test from Dialo", size="Large", weight="Bolder"),
            _text("This channel is connected. Dialo will post meeting recaps and deal warnings here.")]
    return _card(body, [("Open Dialo", base_url)])


test_card.__test__ = False          # not a pytest test
