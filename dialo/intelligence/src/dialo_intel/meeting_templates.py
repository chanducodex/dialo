"""Meeting-type templates in the analysis: Claude picks the meeting type from the company context's list (or the rep
has set it) and answers that type's sections, "Not discussed" when the call didn't cover one.

`type_guide` is the prompt, `shape_schema` fits the JSON schema to the context (its meeting types, product names and
the seller's short name), `apply_type` keeps exactly the chosen type's sections, in its order, and `type_notes` gives
the answered ones to the recap email and the HubSpot note.
"""
from __future__ import annotations

import copy
import re

from dialo_intel.company_context import NOT_DISCUSSED, CompanyContext
from dialo_intel.models import Analysis, TypeSection

MAX_ANSWER = 600
SELLER_WORD = re.compile(r"\bAtlas\b")         # the seller's name in the analysis model's field descriptions
EMPTY_ANSWERS = frozenset({"", "-", "—", "n/a", "none", "not stated", "not discussed", "not mentioned"})


def type_guide(context: CompanyContext, chosen: str | None = None) -> str:
    """What the prompt says about meeting_type and type_sections."""
    forced = context.type_named(chosen)
    types = (forced,) if forced else context.meeting_types
    lines = ["", "", "meeting_type and type_sections:"]
    if forced:
        lines.append(f'- The rep set this meeting\'s type: meeting_type is exactly "{forced.name}".')
    else:
        lines.append(f"- meeting_type is one of: {', '.join(context.type_names)}. Pick the one that fits the "
                     "conversation best.")
    lines.append("- type_sections answers the sections listed for that type, in order, one entry each, with section "
                 "set to the name exactly as written. Answer each from the transcript in one to three short "
                 f'sentences; when the call did not cover it, the answer is exactly "{NOT_DISCUSSED}". A type with '
                 "no sections gets an empty list.")
    lines += [f"- {t.name}: " + ("; ".join(t.sections) if t.sections else "no sections") for t in types]
    return "\n".join(lines)


def _renamed(node, short: str):
    if isinstance(node, dict):
        return {k: (SELLER_WORD.sub(lambda _: short, v) if k == "description" and isinstance(v, str)
                    else _renamed(v, short))
                for k, v in node.items()}
    if isinstance(node, list):
        return [_renamed(v, short) for v in node]
    return node


def shape_schema(schema: dict, context: CompanyContext, chosen: str | None = None) -> dict:
    """A copy of the analysis schema for this context: its meeting types (only the chosen one when the rep set it),
    its product names, its short name, and type_sections required."""
    shaped = _renamed(copy.deepcopy(schema), context.short_name)
    forced = context.type_named(chosen)
    names = [forced.name] if forced else list(context.type_names)
    properties = shaped["properties"]
    properties["meeting_type"] = {**properties["meeting_type"], "enum": names,
                                  "description": "The kind of meeting: " + " | ".join(names)}
    products = ", ".join(context.product_names) or "none listed"
    properties["products_discussed"] = {**properties["products_discussed"],
                                        "description": f"{context.short_name} products named: {products}"}
    shaped["required"] = list(dict.fromkeys([*shaped.get("required", []), "type_sections"]))
    return shaped


def _answer(text: str) -> str:
    cleaned = " ".join(str(text or "").split())[:MAX_ANSWER]
    return NOT_DISCUSSED if cleaned.lower().rstrip(".") in EMPTY_ANSWERS else cleaned


def type_notes(analysis: Analysis) -> tuple[str, list[str]]:
    """The meeting type's sections for the recap email and the HubSpot note: a heading ("Renewal notes") and one
    "Section: answer" line per section the call covered (none for analyses made before meeting-type sections)."""
    name = analysis.meeting_type.strip() or "Meeting"
    lines = [f"{s.section}: {s.answer}" for s in analysis.type_sections if s.answer != NOT_DISCUSSED]
    return f"{name[:1].upper()}{name[1:]} notes", lines


def apply_type(analysis: Analysis, context: CompanyContext, chosen: str | None = None) -> Analysis:
    """The analysis with its meeting type set (the rep's choice wins) and exactly that type's sections."""
    found = context.type_named(chosen) or context.type_named(analysis.meeting_type)
    if found is None:
        return analysis.model_copy(update={"type_sections": []})
    given = {" ".join(s.section.split()).casefold(): s.answer for s in analysis.type_sections}
    sections = [TypeSection(section=name, answer=_answer(given.get(name.casefold(), ""))) for name in found.sections]
    return analysis.model_copy(update={"meeting_type": found.name, "type_sections": sections})
