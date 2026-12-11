"""The seller's own context for the AI: who the company is, what it sells, the kinds of meeting its people have, and
the names transcription should listen for.

Admins edit it on the Company context page (web_context.py); each save is a new numbered version (context_store.py)
and every analysis records the version it used. Each meeting type lists the sections an analysis of that kind of
meeting answers, with "Not discussed" when the call didn't cover one. A fresh install starts from DEFAULT_CONTEXT.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass

NOT_DISCUSSED = "Not discussed"
INTERNAL = "internal"              # the type Home, Analytics and the CEO view leave out of customer numbers
MAX_PRODUCTS, MAX_TYPES, MAX_SECTIONS, MAX_KEYTERMS = 12, 12, 8, 100
MAX_SELLER, MAX_SHORT, MAX_ABOUT = 80, 40, 600
MAX_PRODUCT_NAME, MAX_PRODUCT_LINE, MAX_HINTS = 60, 300, 200
MAX_TYPE_NAME, MAX_SECTION, MAX_KEYTERM = 40, 120, 60
KEYTERM_TOKENS = 450           # the speech adapter's key-term budget per request (Deepgram takes at most 500 tokens)
TYPE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 &/+\-]*")
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


class ContextError(ValueError):
    """A company context that can't be saved; the message says what to fix."""


@dataclass(frozen=True)
class Product:
    name: str
    line: str                      # one line: what it is and for whom
    field_hints: str = ""          # facts worth pulling out for it: "payer_type, number_of_providers"


@dataclass(frozen=True)
class MeetingType:
    name: str                      # the value an analysis's meeting_type takes: "discovery", "QBR"
    sections: tuple[str, ...] = ()


@dataclass(frozen=True)
class CompanyContext:
    seller: str                    # "Atlas Systems"
    short_name: str                # how calls refer to the seller's side: "Atlas"
    about: str
    products: tuple[Product, ...]
    meeting_types: tuple[MeetingType, ...]
    keyterms: tuple[str, ...] = ()
    version: int = 0               # 0: the built-in defaults, never saved

    @property
    def type_names(self) -> tuple[str, ...]:
        return tuple(t.name for t in self.meeting_types)

    @property
    def product_names(self) -> tuple[str, ...]:
        return tuple(p.name for p in self.products)

    def type_named(self, name: str | None) -> MeetingType | None:
        wanted = " ".join(str(name or "").split()).casefold()
        return next((t for t in self.meeting_types if t.name.casefold() == wanted), None) if wanted else None


DEFAULT_CONTEXT = CompanyContext(
    seller="Atlas Systems", short_name="Atlas", about="",
    products=(
        Product("PRIME", "provider data management and credentialing for healthcare payers and providers (CAQH, "
                "payer enrollment, provider directories).", "payer_type, number_of_providers"),
        Product("ComplyScore", "third-party risk management (TPRM) and compliance (vendors in scope, SOC 2, HIPAA, "
                "frameworks).", "number_of_vendors, frameworks_in_scope"),
        Product("AInfinity", "AI workflow automation."),
        Product("IT Services", "delivery and staffing."),
    ),
    meeting_types=(
        MeetingType("discovery", ("Current process and tools", "Pain and what it costs them", "Who decides and how",
                                  "Timeline and what triggers it", "Budget")),
        MeetingType("demo", ("What was shown", "What landed well", "Objections raised", "Open technical questions")),
        MeetingType("follow-up", ("What changed since the last call", "Questions answered", "Remaining blockers")),
        MeetingType("renewal", ("Usage and value delivered", "Expansion or reduction", "Commercial terms discussed",
                                "Renewal risks")),
        MeetingType("QBR", ("Results against goals", "Issues raised", "Plans for next quarter")),
        MeetingType("RFP review", ("Requirements discussed", "Gaps against the requirements", "Submission timeline")),
        MeetingType("internal", ("Decisions made", "Owners and deadlines", "Open questions")),
        MeetingType("other"),
    ),
    keyterms=("Atlas Systems", "PRIME", "ComplyScore", "AInfinity", "CAQH"),
)


def field_targets(context: CompanyContext, product: str = "any", meeting_type: str = "any") -> dict:
    """What a custom AI field can be limited to: any, or one of the context's products and meeting types, plus the
    field's current ones (so editing a field never silently changes what it applies to)."""
    products = ["any", *context.product_names]
    types = ["any", *context.type_names]
    products += [product] if product and product not in products else []
    types += [meeting_type] if meeting_type and meeting_type not in types else []
    return {"products": tuple(products), "meeting_types": tuple(types)}


# ---- stored form ----------------------------------------------------------------------------------------
def to_dict(context: CompanyContext) -> dict:
    return {"seller": context.seller, "short_name": context.short_name, "about": context.about,
            "products": [{"name": p.name, "line": p.line, "field_hints": p.field_hints} for p in context.products],
            "meeting_types": [{"name": t.name, "sections": list(t.sections)} for t in context.meeting_types],
            "keyterms": list(context.keyterms)}


def from_dict(data: dict, version: int) -> CompanyContext:
    return CompanyContext(
        seller=str(data.get("seller") or DEFAULT_CONTEXT.seller), short_name=str(data.get("short_name") or ""),
        about=str(data.get("about") or ""),
        products=tuple(Product(str(p.get("name", "")), str(p.get("line", "")), str(p.get("field_hints", "")))
                       for p in data.get("products") or []),
        meeting_types=tuple(MeetingType(str(t.get("name", "")), tuple(str(s) for s in t.get("sections") or []))
                            for t in data.get("meeting_types") or []) or DEFAULT_CONTEXT.meeting_types,
        keyterms=tuple(str(k) for k in data.get("keyterms") or []), version=int(version))


# ---- the admin's form -----------------------------------------------------------------------------------
def _text(value, limit: int, what: str) -> str:
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        raise ContextError(f"Keep the {what} under {limit} characters.")
    return text


def _column(form: dict, key: str) -> list[str]:
    value = form.get(key) or []
    return [str(v or "") for v in (value if isinstance(value, (list, tuple)) else [value])]


def _rows(form: dict, *keys: str) -> list[tuple[str, ...]]:
    columns = [_column(form, key) for key in keys]
    longest = max((len(c) for c in columns), default=0)
    return [tuple(c[i] if i < len(c) else "" for c in columns) for i in range(longest)]


def _products(form: dict) -> tuple[Product, ...]:
    found = []
    for name, line, hints in _rows(form, "product_name", "product_line", "product_hints"):
        name = _text(name, MAX_PRODUCT_NAME, "product name")
        line, hints = _text(line, MAX_PRODUCT_LINE, "product line"), _text(hints, MAX_HINTS, "field hints")
        if not name and (line or hints):
            raise ContextError("Give every product a name, or clear its row.")
        if name:
            found.append(Product(name, line, hints))
    if len(found) > MAX_PRODUCTS:
        raise ContextError(f"List at most {MAX_PRODUCTS} products.")
    if len({p.name.casefold() for p in found}) < len(found):
        raise ContextError("A product is listed twice.")
    return tuple(found)


def _sections(raw: str) -> tuple[str, ...]:
    found = []
    for line in str(raw or "").splitlines():
        section = _text(line, MAX_SECTION, "section names")
        if section and section.casefold() not in {s.casefold() for s in found}:
            found.append(section)
    if len(found) > MAX_SECTIONS:
        raise ContextError(f"A meeting type can have at most {MAX_SECTIONS} sections.")
    return tuple(found)


def _meeting_types(form: dict) -> tuple[MeetingType, ...]:
    found = []
    for name, sections in _rows(form, "type_name", "type_sections"):
        name = _text(name, MAX_TYPE_NAME, "meeting type name")
        if not name and sections.strip():
            raise ContextError("Give every meeting type a name, or clear its row.")
        if not name:
            continue
        if not TYPE_NAME.fullmatch(name):
            raise ContextError(f"The meeting type name {name!r} can use letters, digits, spaces, & / + and -.")
        found.append(MeetingType(INTERNAL if name.casefold() == INTERNAL else name, _sections(sections)))
    if not found:
        raise ContextError("Keep at least one meeting type (for example: other).")
    if len(found) > MAX_TYPES:
        raise ContextError(f"List at most {MAX_TYPES} meeting types.")
    if len({t.name.casefold() for t in found}) < len(found):
        raise ContextError("A meeting type is listed twice.")
    if INTERNAL not in {t.name for t in found}:
        raise ContextError("Keep the internal meeting type: Dialo leaves those meetings out of customer numbers "
                           "and follow-ups.")
    return tuple(found)


def clean_keyterms(raw: str) -> tuple[str, ...]:
    """One term per line or comma, single-spaced and unique. A leading # is dropped: the terms file reads a line
    that starts with one as a comment."""
    found: list[str] = []
    for line in str(raw or "").replace(",", "\n").splitlines():
        term = " ".join(line.split()).lstrip("# ")[:MAX_KEYTERM]
        if term and not CONTROL.search(term) and term.casefold() not in {t.casefold() for t in found}:
            found.append(term)
    return tuple(found[:MAX_KEYTERMS])


def keyterms_heard(terms: tuple[str, ...]) -> int:
    """How many of the terms, from the top, transcription takes: the speech adapter keeps the list inside its token
    budget, counting one token per three characters of each term (stt_adapter/keyterms.py)."""
    used = 0
    for count, term in enumerate(terms):
        used += max(1, math.ceil(len(term) / 3))
        if used > KEYTERM_TOKENS:
            return count
    return len(terms)


def clean_context(form: dict) -> CompanyContext:
    """A company context from the admin form (repeated fields as lists), or ContextError with what to fix."""
    seller = _text(form.get("seller"), MAX_SELLER, "company name")
    if not seller:
        raise ContextError("Give your company name.")
    short = _text(form.get("short_name"), MAX_SHORT, "short name") or seller.split()[0]
    about = " ".join(str(form.get("about") or "").split())
    if len(about) > MAX_ABOUT:
        raise ContextError(f"Keep the description under {MAX_ABOUT} characters.")
    return CompanyContext(seller, short, about, _products(form), _meeting_types(form),
                          clean_keyterms(str(form.get("keyterms") or "")))
