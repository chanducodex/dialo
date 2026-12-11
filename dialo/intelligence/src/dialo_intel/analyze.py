"""Turn a meeting transcript into a validated Dialo analysis."""
from __future__ import annotations

import copy
from datetime import datetime, timezone
from functools import lru_cache

from dialo_intel import prompts
from dialo_intel.company_context import DEFAULT_CONTEXT, CompanyContext
from dialo_intel.field_values import apply_fields, fields_prompt, fields_schema
from dialo_intel.fields_store import FieldDef
from dialo_intel.llm import JsonModel
from dialo_intel.meeting_templates import apply_type, shape_schema, type_guide
from dialo_intel.models import ACTION_TYPES, Analysis, Line, MeetingRef, StoredAnalysis
from dialo_intel.transcript import render_for_prompt

__all__ = ["analysis_schema", "analyze_meeting", "apply_fields", "build_stdin"]
MAX_TRANSCRIPT_CHARS = 400_000
DERIVED = ("custom_field_quotes", "custom_field_seconds")     # filled by Dialo, never asked of the model
# The recap sections are optional in stored analyses (older ones lack them), but Claude must fill them
RECAP_SECTIONS = ("recommended_actions", "prospect_info", "use_case", "competitors", "customer_reactions",
                  "pain_points", "product_discussion", "questions_asked", "decision_process_summary")
ITEM_FIELDS = {"recommended_actions": ("type",), "competitors": ("context",), "questions_asked": ("by_seller",),
               "risk_flags": ("impact",)}


RECAP_TEMPLATE = """

Recap sections (fill each from the transcript only; leave a list empty when nothing fits):
- recommended_actions: 2-5 next actions for the {short} rep, each typed (SET_UP_MEETING, SEND_EMAIL, SHARE_DOCUMENT,
  SEND_PROPOSAL, FOLLOW_UP_CALL, UPDATE_CRM, or MISCELLANEOUS).
- prospect_info: the customer's company, size, current tools, and the stakeholders with their roles, as stated.
- use_case, customer_reactions, pain_points, product_discussion: short bullets in plain words.
- competitors: each competitor or alternative named, with what was said about them.
- questions_asked: notable questions with who asked; by_seller is true when someone from {short} asked.
- risk_flags: give each risk its impact on the deal.
- decision_process_summary: how they will decide (steps, people, timing), or "not stated"."""
RECAP_GUIDE = RECAP_TEMPLATE.format(short=DEFAULT_CONTEXT.short_name)


def _no_defaults(node):
    """Defaults describe stored data, not what Claude must return."""
    if isinstance(node, dict):
        return {k: _no_defaults(v) for k, v in node.items() if k != "default"}
    if isinstance(node, list):
        return [_no_defaults(v) for v in node]
    return node


def _inline_refs(node, defs):
    if isinstance(node, dict):
        if "$ref" in node:
            target = node["$ref"].split("/")[-1]
            return _inline_refs(copy.deepcopy(defs[target]), defs)
        return {k: _inline_refs(v, defs) for k, v in node.items() if k != "$defs"}
    if isinstance(node, list):
        return [_inline_refs(v, defs) for v in node]
    return node


@lru_cache(maxsize=1)
def _schema() -> dict:
    raw = Analysis.model_json_schema()
    schema = _no_defaults(_inline_refs(raw, raw.get("$defs", {})))
    for name in DERIVED:
        schema["properties"].pop(name, None)
        if name in schema.get("required", []):
            schema["required"].remove(name)
    schema["required"] = list(dict.fromkeys([*schema.get("required", []), "ai_title", *RECAP_SECTIONS]))
    for name, extra in ITEM_FIELDS.items():
        items = schema["properties"][name]["items"]
        items["required"] = list(dict.fromkeys([*items.get("required", []), *extra]))
    action_type = schema["properties"]["recommended_actions"]["items"]["properties"]["type"]
    action_type.pop("default", None)
    action_type["enum"] = list(ACTION_TYPES)
    # strict schemas can't hold open maps: ask for [{key, value}] and convert back in the model
    schema["properties"]["custom_fields"] = {
        "type": "array",
        "description": schema["properties"]["custom_fields"].get("description", ""),
        "items": {"type": "object", "additionalProperties": False, "required": ["key", "value"],
                  "properties": {"key": {"type": "string"}, "value": {"type": "string"}}},
    }
    return schema


def analysis_schema(fields: list[FieldDef] | None = None, context: CompanyContext | None = None,
                    meeting_type: str | None = None) -> dict:
    """The JSON schema Claude must follow. With the admin's fields, custom_fields asks for exactly those
    keys, each a {value, quote} (dropdowns limited to their options). The company context gives the meeting
    types (only `meeting_type` when the rep chose it) and the product names."""
    schema = shape_schema(_schema(), context or DEFAULT_CONTEXT, meeting_type)
    if fields is not None:              # an empty list means "no custom fields", not free-form ones
        schema["properties"]["custom_fields"] = fields_schema(fields)
    return schema


def build_stdin(meeting: MeetingRef, lines: list[Line], source: str) -> str:
    header = [f"Platform: {meeting.platform}", f"Meeting: {meeting.title or meeting.native_id}",
              f"Transcript source: {source}"]
    if meeting.started_at:
        header.append(f"Started: {meeting.started_at.isoformat()}")
    body = render_for_prompt(lines)
    if len(body) > MAX_TRANSCRIPT_CHARS:
        # keep the opening and the close of the call: next steps are usually agreed at the end
        half = MAX_TRANSCRIPT_CHARS // 2
        body = body[:half] + "\n[... middle of the transcript omitted for length ...]\n" + body[-half:]
    return "\n".join(header) + "\n\nTranscript:\n" + body


def analyze_meeting(meeting: MeetingRef, lines: list[Line], source: str, llm: JsonModel,
                    model_name: str = "claude", fields: list[FieldDef] | None = None,
                    follow_up_style: str = "", context: CompanyContext | None = None,
                    meeting_type: str | None = None) -> StoredAnalysis:
    """`context` is the company context (the built-in one when None); `meeting_type` is the rep's choice, if any."""
    if not lines:
        raise ValueError("No transcript to analyse for this meeting yet.")
    context = context or DEFAULT_CONTEXT
    prompt = (prompts.INSTRUCTION + RECAP_TEMPLATE.format(short=context.short_name) + prompts.TITLE_GUIDE
              + (fields_prompt(fields) if fields is not None else "") + type_guide(context, meeting_type)
              + follow_up_style)
    payload = llm.complete_json(system=prompts.system_prompt(context), prompt=prompt,
                                stdin_text=build_stdin(meeting, lines, source),
                                schema=analysis_schema(fields, context, meeting_type))
    analysis = apply_type(Analysis.model_validate(payload), context, meeting_type)
    if fields is not None:
        analysis = apply_fields(analysis, fields, lines)
    return StoredAnalysis(meeting=meeting, transcript_source=source, analysis=analysis,
                          analyzed_at=datetime.now(timezone.utc), model=model_name, context_version=context.version)
