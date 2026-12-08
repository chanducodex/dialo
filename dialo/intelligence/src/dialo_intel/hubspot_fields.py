"""The admin's custom fields in the HubSpot sync: which property each one fills, and how (scope MAP-02/04).

Each field is written in its own PATCH, after the meeting, the tasks and Dialo's scores. So a field HubSpot
rejects (a property that doesn't exist yet, a value it won't take) never blocks the rest, and the other
fields still go. Values are cleaned again here, so older analyses' answers can't send HubSpot a bad value.

"Only if empty" and "append with date" read the deal's current value just before writing. Appends are dated
with the meeting's date and skipped when that exact line is already there, so a retry changes nothing.
"Suggest only" is never written. Contacts, companies and tickets aren't matched yet, so fields mapped to
them are listed as not sent.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field as dc_field
from datetime import timezone

import httpx

from dialo_intel.field_values import clean_value
from dialo_intel.fields_store import HUBSPOT_OBJECTS, OUTPUT_TYPES, FieldDef
from dialo_intel.models import StoredAnalysis

PROPERTY_GROUP = "dialo_meeting_ai"
FIELD_STEP = {"overwrite": "field-overwrite", "if_empty": "field-if-empty", "append": "field-append"}
FIELD_KINDS = frozenset(FIELD_STEP.values())
NEEDS_CURRENT = frozenset({"field-if-empty", "field-append"})
WILL_WRITE = "Will be written"
HUBSPOT_TYPES = {      # output type -> (HubSpot type, fieldType)
    "text": ("string", "text"), "number": ("number", "number"), "date": ("date", "date"),
    "dropdown": ("enumeration", "select"), "multi_select": ("enumeration", "checkbox"),
    "yes_no": ("enumeration", "booleancheckbox"),
}
MAX_VALUE = 500


@dataclass
class FieldWrites:
    steps: list[tuple[str, str, str]] = dc_field(default_factory=list)   # (step kind, property, value)
    listed: list[dict] = dc_field(default_factory=list)                  # what the preview shows per field


def meeting_date(stored: StoredAnalysis) -> str:
    moment = stored.meeting.started_at or stored.analyzed_at
    moment = moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment
    return moment.astimezone(timezone.utc).date().isoformat()


def _status(field: FieldDef, deal_id: str | None, raw: str, value: str | None) -> str:
    if value is None:
        kind = "date in YYYY-MM-DD form" if field.output_type == "date" else OUTPUT_TYPES[field.output_type].lower()
        return f"Not sent: {raw!r} isn't a valid {kind}"
    if field.write_rule == "suggest":
        return "Suggested only: the rep copies it into HubSpot"
    if field.hubspot_object != "deal":
        return f"Not sent: Dialo doesn't match {HUBSPOT_OBJECTS[field.hubspot_object].lower()}s yet"
    if not deal_id:
        return "Not sent: no deal chosen"
    return WILL_WRITE


def _hubspot_value(field: FieldDef, value: str, dated: str) -> str:
    if field.output_type == "yes_no":
        value = "true" if value == "yes" else "false"
    elif field.output_type == "multi_select":
        value = ";".join(v.strip() for v in value.split(";"))      # HubSpot's checkbox separator
    if field.write_rule == "append":
        value = f"{dated}: {value}"
    return value[:MAX_VALUE]


def field_writes(stored: StoredAnalysis, deal_id: str | None, fields: list[FieldDef]) -> FieldWrites:
    found, dated = FieldWrites(), meeting_date(stored)
    for field in fields:
        raw = (stored.analysis.custom_fields.get(field.key) or "").strip()
        if not raw:
            continue
        value = clean_value(field, raw)
        status = _status(field, deal_id, raw, value)
        found.listed.append({"field": field.name, "object": HUBSPOT_OBJECTS[field.hubspot_object],
                             "property": field.hubspot_property, "rule": field.rule_label, "value": value or raw,
                             "quote": stored.analysis.custom_field_quotes.get(field.key, ""), "status": status})
        if status == WILL_WRITE:
            found.steps.append((FIELD_STEP[field.write_rule], field.hubspot_property,
                                _hubspot_value(field, value, dated)))
    return found


def merge_with_current(kind: str, wanted: dict, current: dict) -> dict:
    """Just before sending: keep 'only if empty' values for empty properties, and add dated lines that
    aren't there yet. An empty result means there's nothing to write."""
    if kind == "field-if-empty":
        return {k: v for k, v in wanted.items() if not str(current.get(k) or "").strip()}
    if kind == "field-append":
        merged = {}
        for k, v in wanted.items():
            existing = str(current.get(k) or "").strip()
            if v in existing.splitlines():
                continue
            merged[k] = (f"{existing}\n{v}" if existing else v)[:65_000]
        return merged
    return wanted


def missing_property(response: httpx.Response) -> str | None:
    """The property HubSpot says doesn't exist, when that's why it refused."""
    if response.status_code != 400 or "PROPERTY_DOESNT_EXIST" not in response.text:
        return None
    try:
        errors = json.loads(json.loads(response.text).get("message", "").split(":", 1)[1])
        return next((str(e.get("name")) for e in errors if e.get("error") == "PROPERTY_DOESNT_EXIST"), "a field")
    except (ValueError, IndexError, AttributeError, TypeError):
        return "a field"


def property_step_bodies(fields: list[FieldDef]) -> list[dict]:
    """Deal properties to create for fields mapped to deals (a property that already exists answers 409)."""
    bodies = []
    for field in fields:
        if field.hubspot_object != "deal" or field.write_rule == "suggest":
            continue
        kind, field_type = HUBSPOT_TYPES[field.output_type]
        body = {"name": field.hubspot_property, "label": f"Dialo · {field.name}", "type": kind,
                "fieldType": field_type, "groupName": PROPERTY_GROUP}
        if field.output_type in ("dropdown", "multi_select"):
            body["options"] = [{"label": o, "value": o, "displayOrder": i} for i, o in enumerate(field.options)]
        elif field.output_type == "yes_no":
            body["options"] = [{"label": "Yes", "value": "true", "displayOrder": 0},
                               {"label": "No", "value": "false", "displayOrder": 1}]
        bodies.append(body)
    return bodies
