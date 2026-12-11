"""HubSpot sync: build the exact API calls for one analysed meeting, preview or send them.

Preview mode (the default, and the only mode without HUBSPOT_TOKEN) writes nothing to HubSpot:
it shows the calls Dialo would make. Live mode sends them with a private-app token. Run the
property setup once per HubSpot account first, so the dialo_* deal properties exist.
"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import httpx

from dialo_intel.fields_store import DEFAULT_FIELDS, FieldDef
from dialo_intel.hubspot_fields import (FIELD_KINDS, NEEDS_CURRENT, PROPERTY_GROUP, field_writes, merge_with_current,
                                        missing_property, property_step_bodies)
from dialo_intel.meeting_templates import type_notes
from dialo_intel.models import StoredAnalysis

API = "https://api.hubapi.com"
ASSOC_MEETING_TO_DEAL = 212   # HubSpot-defined association type ids
ASSOC_TASK_TO_DEAL = 216
TASK_DUE_DAYS = 3
DEAL_ID = re.compile(r"[0-9]{1,20}")

DEAL_PROPERTIES = {           # name -> (label, type, fieldType)
    "dialo_lead_score": ("Dialo lead score", "number", "number"),
    "dialo_sentiment": ("Dialo sentiment", "string", "text"),
    "dialo_sentiment_score": ("Dialo sentiment score", "number", "number"),
    "dialo_risk_flags": ("Dialo risk flags", "string", "textarea"),
    "dialo_buying_signals": ("Dialo buying signals", "string", "textarea"),
    "dialo_next_step": ("Dialo next step", "string", "textarea"),
    "dialo_meeting_type": ("Dialo last meeting type", "string", "text"),
    "dialo_last_meeting_date": ("Dialo last meeting date", "date", "date"),
}


@dataclass
class SyncStep:
    kind: str
    method: str
    path: str
    body: dict


@dataclass
class SyncPlan:
    steps: list[SyncStep] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    field_writes: list[dict] = field(default_factory=list)   # per custom field: property, rule, value, status


def valid_deal_id(value: str | None) -> bool:
    return bool(value) and DEAL_ID.fullmatch(value) is not None


def _assoc(deal_id: str | None, type_id: int) -> list[dict]:
    if not deal_id:
        return []
    return [{"to": {"id": str(deal_id)},
             "types": [{"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": type_id}]}]


def _list_html(title: str, items: list[str]) -> str:
    if not items:
        return ""
    lis = "".join(f"<li>{html.escape(i)}</li>" for i in items)
    return f"<p><strong>{html.escape(title)}</strong></p><ul>{lis}</ul>"


def meeting_body_html(stored: StoredAnalysis) -> str:
    a = stored.analysis
    actions = [f"{i.task}: {i.owner}" + (f" (due {i.due})" if i.due else "") for i in a.action_items]
    parts = [f"<p><strong>Summary</strong></p><p>{html.escape(a.summary)}</p>",
             _list_html("Key points", a.key_points), _list_html("Decisions", a.decisions),
             _list_html("Action items", actions), _list_html("Next steps", a.next_steps),
             _list_html(*type_notes(a)),
             f"<p><em>Recorded and summarised by Dialo · lead score {a.lead_score.score}/100 · "
             f"sentiment {html.escape(a.sentiment.overall)} · source {html.escape(stored.transcript_source)}</em></p>"]
    return "".join(p for p in parts if p)


def _utc(moment: datetime) -> datetime:
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)


def _epoch_ms(moment: datetime) -> int:
    return int(_utc(moment).timestamp() * 1000)


def _meeting_time(stored: StoredAnalysis) -> datetime:
    return _utc(stored.meeting.started_at or stored.analyzed_at)


def score_properties(stored: StoredAnalysis) -> dict:
    """Dialo's own deal properties: scores, risks, signals, next step, meeting type and date."""
    a = stored.analysis
    return {
        "dialo_lead_score": a.lead_score.score,
        "dialo_sentiment": a.sentiment.overall,
        "dialo_sentiment_score": a.sentiment.score,
        "dialo_risk_flags": "; ".join(r.flag for r in a.risk_flags),
        "dialo_buying_signals": "; ".join(s.signal for s in a.buying_signals),
        "dialo_next_step": a.next_steps[0] if a.next_steps else "",
        "dialo_meeting_type": a.meeting_type,
        "dialo_last_meeting_date": _meeting_time(stored).date().isoformat(),
    }


def build_sync_plan(stored: StoredAnalysis, deal_id: str | None, fields: list[FieldDef] | None = None) -> SyncPlan:
    if deal_id is not None and not valid_deal_id(deal_id):
        raise ValueError("The HubSpot deal id must be digits only.")
    a, plan = stored.analysis, SyncPlan()
    title = stored.meeting.title or f"Dialo · {stored.meeting.platform} {stored.meeting.native_id}"
    when = _meeting_time(stored)
    plan.steps.append(SyncStep("create-meeting", "POST", "/crm/v3/objects/meetings", {
        "properties": {"hs_timestamp": _epoch_ms(when), "hs_meeting_title": title,
                       "hs_meeting_body": meeting_body_html(stored), "hs_meeting_outcome": "COMPLETED"},
        "associations": _assoc(deal_id, ASSOC_MEETING_TO_DEAL)}))
    due = _epoch_ms(_utc(stored.analyzed_at) + timedelta(days=TASK_DUE_DAYS))
    for item in a.action_items:
        body = (f"Owner: {html.escape(item.owner)}<br>Due (as said in the call): {html.escape(item.due or 'not stated')}"
                f"<br>From the call: “{html.escape(item.quote)}”")
        plan.steps.append(SyncStep("create-task", "POST", "/crm/v3/objects/tasks", {
            "properties": {"hs_timestamp": due, "hs_task_subject": item.task[:250], "hs_task_body": body,
                           "hs_task_status": "NOT_STARTED", "hs_task_priority": "MEDIUM"},
            "associations": _assoc(deal_id, ASSOC_TASK_TO_DEAL)}))
    _add_deal_steps(plan, stored, deal_id, list(DEFAULT_FIELDS) if fields is None else fields)
    if not deal_id:
        plan.warnings.append("No deal chosen: the meeting and tasks will be logged without a deal, "
                             "and no deal properties will be written.")
    return plan


def _add_deal_steps(plan: SyncPlan, stored: StoredAnalysis, deal_id: str | None, fields: list[FieldDef]) -> None:
    """Dialo's scores in one PATCH, then each admin field in its own, so a field HubSpot refuses can't
    block the scores (or the meeting and tasks before them)."""
    writes = field_writes(stored, deal_id, fields)
    plan.field_writes = writes.listed
    if not deal_id:
        return
    path = f"/crm/v3/objects/deals/{deal_id}"
    plan.steps.append(SyncStep("update-deal", "PATCH", path, {"properties": score_properties(stored)}))
    for kind, prop, value in writes.steps:
        plan.steps.append(SyncStep(kind, "PATCH", path, {"properties": {prop: value}}))


def property_setup_plan(fields: list[FieldDef] | None = None) -> SyncPlan:
    """Create the Dialo property group and deal properties (run once per HubSpot account)."""
    plan = SyncPlan([SyncStep("create-group", "POST", "/crm/v3/properties/deals/groups",
                              {"name": PROPERTY_GROUP, "label": "Dialo Meeting AI"})])
    for name, (label, kind, field_type) in DEAL_PROPERTIES.items():
        plan.steps.append(SyncStep("create-property", "POST", "/crm/v3/properties/deals",
                                   {"name": name, "label": label, "type": kind, "fieldType": field_type,
                                    "groupName": PROPERTY_GROUP}))
    for body in property_step_bodies(list(DEFAULT_FIELDS) if fields is None else fields):
        plan.steps.append(SyncStep("create-property", "POST", "/crm/v3/properties/deals", body))
    return plan


def _current(client: httpx.Client, step: SyncStep, token: str) -> dict:
    """The deal's current values for the properties a conditional step would write."""
    names = ",".join(step.body["properties"])
    response = client.get(step.path, params={"properties": names}, headers={"Authorization": f"Bearer {token}"})
    response.raise_for_status()
    return (response.json() or {}).get("properties") or {}


def _response_id(response: httpx.Response) -> str | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    return str(payload.get("id")) if isinstance(payload, dict) and payload.get("id") else None


def _send_step(client: httpx.Client, index: int, step: SyncStep, token: str) -> dict:
    body = step.body
    if step.kind in NEEDS_CURRENT:
        body = {"properties": merge_with_current(step.kind, step.body["properties"], _current(client, step, token))}
        if not body["properties"]:
            return {"index": index, "kind": step.kind, "ok": True, "skipped": True}
    response = client.request(step.method, step.path, json=body, headers={"Authorization": f"Bearer {token}"})
    already = step.kind in {"create-group", "create-property"} and response.status_code == 409
    ok = response.status_code < 300 or already
    result = {"index": index, "kind": step.kind, "status": response.status_code, "ok": ok,
              "id": _response_id(response) if ok else None}
    if not ok:
        missing = missing_property(response) if step.kind in FIELD_KINDS else None
        result["error"] = (f"The HubSpot property {missing} doesn't exist yet: run HubSpot setup on Connections."
                           if missing else response.text[:300])
    return result


def send_plan(plan: SyncPlan, token: str, client: httpx.Client | None = None, skip: int = 0) -> list[dict]:
    """Live mode: send the steps (after the first `skip` already-sent ones). The meeting, tasks and scores
    stop at the first failure; a refused custom field is reported and the remaining fields still go."""
    if not token:
        raise ValueError("HUBSPOT_TOKEN is not set; use preview mode.")
    own = client is None
    client = client or httpx.Client(base_url=API, timeout=30)
    results: list[dict] = []
    try:
        for index, step in enumerate(plan.steps):
            if index < skip:
                continue
            try:
                result = _send_step(client, index, step, token)
            except httpx.HTTPError as error:
                result = {"index": index, "kind": step.kind, "ok": False,
                          "error": f"network error: {error.__class__.__name__}"}
            results.append(result)
            if not result["ok"] and step.kind not in FIELD_KINDS:
                break
    finally:
        if own:
            client.close()
    return results


def meeting_logged(results: list[dict]) -> bool:
    """Whether a live send's meeting is in HubSpot. It is the plan's first step, so it is there when this send
    made it, or when this send resumed past it (an earlier send made it)."""
    if not results:
        return False
    first = results[0]
    return int(first.get("index", 0)) > 0 or bool(first.get("ok"))


def plan_as_dict(plan: SyncPlan) -> dict:
    return {"steps": [step.__dict__ for step in plan.steps], "warnings": plan.warnings,
            "field_writes": plan.field_writes, "generated_at": datetime.now(timezone.utc).isoformat()}
