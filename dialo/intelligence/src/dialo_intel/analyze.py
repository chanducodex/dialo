"""Turn a meeting transcript into a validated Dialo analysis."""
from __future__ import annotations

import copy
from datetime import datetime, timezone
from functools import lru_cache

from dialo_intel import prompts
from dialo_intel.llm import JsonModel
from dialo_intel.models import Analysis, Line, MeetingRef, StoredAnalysis
from dialo_intel.transcript import render_for_prompt

MAX_TRANSCRIPT_CHARS = 400_000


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
    schema = _inline_refs(raw, raw.get("$defs", {}))
    # strict schemas can't hold open maps: ask for [{key, value}] and convert back in the model
    schema["properties"]["custom_fields"] = {
        "type": "array",
        "description": schema["properties"]["custom_fields"].get("description", ""),
        "items": {"type": "object", "additionalProperties": False, "required": ["key", "value"],
                  "properties": {"key": {"type": "string"}, "value": {"type": "string"}}},
    }
    return schema


def analysis_schema() -> dict:
    return copy.deepcopy(_schema())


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
                    model_name: str = "claude") -> StoredAnalysis:
    if not lines:
        raise ValueError("No transcript to analyse for this meeting yet.")
    payload = llm.complete_json(system=prompts.SYSTEM, prompt=prompts.INSTRUCTION,
                                stdin_text=build_stdin(meeting, lines, source), schema=analysis_schema())
    return StoredAnalysis(meeting=meeting, transcript_source=source,
                          analysis=Analysis.model_validate(payload),
                          analyzed_at=datetime.now(timezone.utc), model=model_name)
