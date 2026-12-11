"""What a tracker is: a named topic the team follows across calls (a competitor, pricing, a product, an objection).

A tracker has phrases (each phrase and its synonyms are matched as whole words, ignoring case), an optional short
description the AI checks after each analysis (a concept), the Dialo people alerted when it comes up, and an optional
cue card shown to the rep while a call is live. `clean_tracker` turns the admin's form into a Tracker or says what is
wrong with it. The starters are ready-made trackers an admin can add with one press.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

CATEGORIES = (("competitor", "Competitor"), ("pricing", "Pricing"), ("product", "Product"), ("objection", "Objection"),
              ("security", "Security"), ("next_steps", "Next steps"), ("other", "Other"))
CATEGORY_LABELS = dict(CATEGORIES)
MAX_NAME, MAX_PHRASE, MAX_PHRASES = 60, 80, 40
MAX_CONCEPT = 300
MAX_POINTS, MAX_POINT = 6, 200
MAX_LINKS, MAX_LINK_LABEL, MAX_PATH = 5, 60, 300
MAX_RECIPIENTS = 20
SPLIT_PHRASES = re.compile(r"[\n,]")
DIALO_PATH = re.compile(r"/(?![/\\])\S*")


class TrackerError(ValueError):
    """The admin's form can't be saved; the message says why, in words for the page."""


@dataclass(frozen=True)
class CueCard:
    """What the rep sees while the call is live: talking points, proof points and links to Dialo pages."""
    points: tuple[str, ...] = ()
    proof: tuple[str, ...] = ()
    links: tuple[tuple[str, str], ...] = ()          # (label, a path on Dialo)

    @property
    def empty(self) -> bool:
        return not (self.points or self.proof or self.links)


@dataclass(frozen=True)
class Tracker:
    id: int
    name: str
    category: str
    phrases: tuple[str, ...]
    concept: str = ""                                # what the AI looks for besides the phrases ('' = phrases only)
    alert_to: tuple[int, ...] = ()                   # Dialo user ids
    card: CueCard = field(default_factory=CueCard)
    enabled: bool = True
    starter: str | None = None                       # the starter it was added from

    @property
    def category_label(self) -> str:
        return CATEGORY_LABELS.get(self.category, "Other")


@dataclass(frozen=True)
class Hit:
    """One moment a tracker came up in a meeting."""
    tracker_id: int
    start_ms: int                                    # the transcript line's own start
    seconds: float                                   # where the recording plays it, as the meeting page counts
    speaker: str
    phrase: str                                      # the words matched ('' for a concept found by the AI)
    quote: str                                       # the transcript line, trimmed around the match
    kind: str = "phrase"                             # phrase | concept

    @property
    def label(self) -> str:
        whole = max(0, int(self.seconds))
        hours, rest = divmod(whole, 3600)
        return f"{hours}:{rest // 60:02d}:{rest % 60:02d}" if hours else f"{rest // 60:02d}:{rest % 60:02d}"


STARTERS = (
    Tracker(0, "Competitors", "competitor",
            ("competitor", "competitors", "alternative", "other vendor", "another vendor", "other tool"),
            "The customer names another vendor or tool they use, or compares one with us", starter="competitors"),
    Tracker(0, "Pricing", "pricing",
            ("price", "pricing", "cost", "budget", "discount", "quote", "per seat", "license fee", "licence fee"),
            "Price, cost, budget or a discount comes up", starter="pricing"),
    Tracker(0, "Security review", "security",
            ("security review", "security questionnaire", "SOC 2", "ISO 27001", "HIPAA", "pen test",
             "penetration test", "data residency", "SSO"),
            "The customer asks about security, compliance or a security review", starter="security"),
    Tracker(0, "Next steps", "next_steps",
            ("next step", "next steps", "follow up", "send over", "set up a call", "book a demo"),
            "Someone agrees a concrete next step, with an owner or a date", starter="next_steps"),
    Tracker(0, "Objections", "objection",
            ("too expensive", "not a priority", "no budget", "already have", "not the right time", "concern",
             "worried"),
            "The customer raises an objection or a concern about buying", starter="objections"),
)


def starter(key: str) -> Tracker | None:
    return next((s for s in STARTERS if s.starter == key), None)


# ---- the admin's form -------------------------------------------------------------------------------------------
def _one_line(value) -> str:
    return " ".join(str(value or "").split())


def _lines(value) -> list[str]:
    return [line for line in (_one_line(part) for part in str(value or "").splitlines()) if line]


def clean_phrases(text) -> tuple[str, ...]:
    found: dict[str, str] = {}
    for phrase in (_one_line(p) for p in SPLIT_PHRASES.split(str(text or ""))):
        if not phrase:
            continue
        if not any(ch.isalnum() for ch in phrase):
            raise TrackerError(f"A phrase needs letters or digits: “{phrase[:MAX_PHRASE]}”.")
        if len(phrase) > MAX_PHRASE:
            raise TrackerError(f"Keep each phrase under {MAX_PHRASE} characters.")
        found.setdefault(phrase.lower(), phrase)
    if len(found) > MAX_PHRASES:
        raise TrackerError(f"Up to {MAX_PHRASES} phrases per tracker.")
    return tuple(found.values())


def _points(value, what: str) -> tuple[str, ...]:
    points = _lines(value)
    if len(points) > MAX_POINTS:
        raise TrackerError(f"Up to {MAX_POINTS} {what} on a card.")
    if any(len(p) > MAX_POINT for p in points):
        raise TrackerError(f"Keep each of the {what} under {MAX_POINT} characters.")
    return tuple(points)


def _link(line: str) -> tuple[str, str]:
    label, _, path = line.rpartition("|") if "|" in line else ("", "", line)
    label, path = _one_line(label), path.strip()
    if not DIALO_PATH.fullmatch(path) or len(path) > MAX_PATH:
        raise TrackerError(f"Card links must be Dialo pages, starting with /: “{path[:80]}”.")
    return (label[:MAX_LINK_LABEL] or path, path)


def clean_card(points, proof, links) -> CueCard:
    found = tuple(_link(line) for line in _lines(links))
    if len(found) > MAX_LINKS:
        raise TrackerError(f"Up to {MAX_LINKS} links on a card.")
    return CueCard(_points(points, "talking points"), _points(proof, "proof points"), found)


def clean_recipients(values) -> tuple[int, ...]:
    raw = values if isinstance(values, (list, tuple)) else [values]
    ids = [int(v) for v in raw if str(v).strip().isdigit()]
    return tuple(dict.fromkeys(ids))[:MAX_RECIPIENTS]


def clean_tracker(form: dict) -> Tracker:
    """A new tracker (id 0) from the admin's form, or TrackerError saying what to fix."""
    name = _one_line(form.get("name"))
    if not name:
        raise TrackerError("Give the tracker a name.")
    if len(name) > MAX_NAME:
        raise TrackerError(f"Keep the name under {MAX_NAME} characters.")
    category = str(form.get("category") or "other")
    if category not in CATEGORY_LABELS:
        raise TrackerError("Pick a category from the list.")
    concept = _one_line(form.get("concept"))
    if len(concept) > MAX_CONCEPT:
        raise TrackerError(f"Keep the description under {MAX_CONCEPT} characters.")
    phrases = clean_phrases(form.get("phrases"))
    if not phrases and not concept:
        raise TrackerError("Add at least one phrase, or describe what the AI should look for.")
    return Tracker(0, name, category, phrases, concept, clean_recipients(form.get("alert_to") or []),
                   clean_card(form.get("points"), form.get("proof"), form.get("links")),
                   str(form.get("enabled", "on")).lower() in ("on", "1", "true", "yes"))
