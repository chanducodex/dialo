"""Custom AI fields in the analysis: the schema and prompt that ask for them, and cleaning the answers.

Answers are cleaned by output type (numbers to digits, yes/no, dropdowns to one of their options), fields
for another product or meeting type are dropped, and each kept value remembers where its quote was said.
"""
from __future__ import annotations

import re
from datetime import date

from dialo_intel.fields_store import OUTPUT_TYPES, FieldDef
from dialo_intel.models import Analysis, Line

NOT_STATED = "not stated"
NUMBER = re.compile(r"-?\d[\d,]*(?:\.\d+)?")
ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
MAX_VALUE = 500


def _value_schema(field: FieldDef) -> dict:
    if field.output_type == "dropdown":
        return {"type": "string", "enum": [*field.options, NOT_STATED]}
    if field.output_type == "yes_no":
        return {"type": "string", "enum": ["yes", "no", NOT_STATED]}
    hint = {"number": "a number", "date": "a date, YYYY-MM-DD when the day is known",
            "multi_select": "one or more of: " + "; ".join(field.options) + " (separated by '; ')",
            "text": "a short answer"}[field.output_type]
    return {"type": "string", "description": f"{hint}, or '{NOT_STATED}'"}


def _applies(field: FieldDef) -> str:
    parts = [f"product {field.product}" if field.product != "any" else "",
             f"{field.meeting_type} meetings" if field.meeting_type != "any" else ""]
    return " and ".join(p for p in parts if p) or "every meeting"


def fields_schema(fields: list[FieldDef]) -> dict:
    return {"type": "object", "additionalProperties": False, "required": [f.key for f in fields],
            "description": "The admin's custom fields: each value with a short verbatim quote it came from",
            "properties": {f.key: {"type": "object", "additionalProperties": False, "required": ["value", "quote"],
                                   "description": f"{f.prompt} (applies to {_applies(f)})",
                                   "properties": {"value": _value_schema(f), "quote": {"type": "string"}}}
                           for f in fields}}


def fields_prompt(fields: list[FieldDef]) -> str:
    if not fields:
        return "\n\ncustom_fields: no custom fields are set up; return an empty object."
    lines = ["", "", "custom_fields: answer each of these from the transcript only. Give a short verbatim quote "
             f"for each answer; when it isn't said, the value is '{NOT_STATED}' and the quote is empty."]
    for f in fields:
        options = f" Options: {', '.join(f.options)}." if f.options else ""
        lines.append(f"- {f.key} ({f.name}, {OUTPUT_TYPES[f.output_type].lower()}, applies to {_applies(f)}): "
                     f"{f.prompt}{options}")
    return "\n".join(lines)


def _match(option: str, options: tuple[str, ...]) -> str | None:
    wanted = option.strip().lower()
    return next((o for o in options if o.lower() == wanted), None)


def _iso_date(value: str) -> str | None:
    found = ISO_DATE.search(value)
    if not found:
        return None
    try:
        return date.fromisoformat(found.group(0)).isoformat()
    except ValueError:
        return None


def clean_value(field: FieldDef, raw: str) -> str | None:
    """The answer in the field's type (what HubSpot gets), or None when there's nothing usable.
    Dates must be YYYY-MM-DD: "end of Q3" is not a date HubSpot can store."""
    value = (raw or "").strip()
    if not value or value.lower() == NOT_STATED:
        return None
    if field.output_type == "date":
        return _iso_date(value)
    if field.output_type == "number":
        found = NUMBER.search(value)
        return found.group(0).replace(",", "") if found else None
    if field.output_type == "yes_no":
        first = value.lower()[:1]
        return "yes" if first == "y" else "no" if first == "n" else None
    if field.output_type == "dropdown":
        return _match(value, field.options)
    if field.output_type == "multi_select":
        picked = [m for part in re.split(r"[;,/]| and ", value) if (m := _match(part, field.options))]
        return "; ".join(dict.fromkeys(picked)) or None
    return value[:MAX_VALUE]


def _plain(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", text.lower())).strip()


def quote_seconds(quote: str, lines: list[Line]) -> int | None:
    """Seconds from the first transcript line to the line the quote comes from."""
    wanted = _plain(quote)[:60]
    if not wanted or not lines:
        return None
    origin = lines[0].start_ms
    for line in lines:
        if wanted in _plain(line.text):
            return max(0, (line.start_ms - origin) // 1000)
    return None


def _in_scope(field: FieldDef, analysis: Analysis) -> bool:
    products = {p.lower() for p in analysis.products_discussed}
    return ((field.product == "any" or field.product.lower() in products)
            and (field.meeting_type == "any" or field.meeting_type.lower() == analysis.meeting_type.lower()))


def apply_fields(analysis: Analysis, fields: list[FieldDef], lines: list[Line]) -> Analysis:
    """Keep only the defined fields that apply to this meeting, cleaned by type, with their quote's time."""
    values, quotes, seconds = {}, {}, {}
    for field in fields:
        if not _in_scope(field, analysis):
            continue
        raw = analysis.custom_fields.get(field.key, "")
        value = clean_value(field, raw)
        if value is None and field.output_type == "date" and raw.strip().lower() not in ("", NOT_STATED):
            value = raw.strip()[:MAX_VALUE]           # shown in Dialo as said; HubSpot gets only real dates
        if value is None:
            continue
        values[field.key] = value
        quote = analysis.custom_field_quotes.get(field.key, "")
        if quote:
            quotes[field.key] = quote
            at = quote_seconds(quote, lines)
            if at is not None:
                seconds[field.key] = at
    return analysis.model_copy(update={"custom_fields": values, "custom_field_quotes": quotes,
                                       "custom_field_seconds": seconds})
