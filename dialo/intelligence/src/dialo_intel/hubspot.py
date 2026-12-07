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

from dialo_intel.models import StoredAnalysis

API = "https://api.hubapi.com"
ASSOC_MEETING_TO_DEAL = 212   # HubSpot-defined association type ids
ASSOC_TASK_TO_DEAL = 216
PROPERTY_GROUP = "dialo_meeting_ai"
CUSTOM_PREFIX = "dialo_cf_"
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

# Product fields Dialo may write (scope doc MAP-05). Anything else the model returns is shown in
# Dialo but not sent, because HubSpot rejects a whole update that names an unknown property.
CUSTOM_FIELDS = {
    "payer_type": "Payer type (PRIME)",
    "number_of_providers": "Number of providers (PRIME)",
    "number_of_vendors": "Number of vendors (ComplyScore)",
    "frameworks_in_scope": "Frameworks in scope (ComplyScore)",
    "current_system": "Current system",
    "competitor": "Competitor mentioned",
    "decision_date": "Decision date",
    "budget": "Budget stated",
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
             f"<p><em>Recorded and summarised by Dialo · lead score {a.lead_score.score}/100 · "
             f"sentiment {html.escape(a.sentiment.overall)} · source {html.escape(stored.transcript_source)}</em></p>"]
    return "".join(p for p in parts if p)


def _utc(moment: datetime) -> datetime:
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)


def _epoch_ms(moment: datetime) -> int:
    return int(_utc(moment).timestamp() * 1000)


def _meeting_time(stored: StoredAnalysis) -> datetime:
    return _utc(stored.meeting.started_at or stored.analyzed_at)


def deal_properties(stored: StoredAnalysis) -> tuple[dict, list[str]]:
    """Deal properties to write, plus warnings for custom fields Dialo won't send."""
    a = stored.analysis
    props = {
        "dialo_lead_score": a.lead_score.score,
        "dialo_sentiment": a.sentiment.overall,
        "dialo_sentiment_score": a.sentiment.score,
        "dialo_risk_flags": "; ".join(r.flag for r in a.risk_flags),
        "dialo_buying_signals": "; ".join(s.signal for s in a.buying_signals),
        "dialo_next_step": a.next_steps[0] if a.next_steps else "",
        "dialo_meeting_type": a.meeting_type,
        "dialo_last_meeting_date": _meeting_time(stored).date().isoformat(),
    }
    skipped = []
    for key, value in a.custom_fields.items():
        slug = re.sub(r"[^a-z0-9]+", "_", key.lower()).strip("_")
        if not value or value.lower() == "not stated":
            continue
        if slug in CUSTOM_FIELDS:
            props[CUSTOM_PREFIX + slug] = value[:500]
        else:
            skipped.append(key)
    warnings = [f"Custom field '{k}' is shown in Dialo but not sent (not a Dialo HubSpot field)." for k in skipped]
    return props, warnings


def build_sync_plan(stored: StoredAnalysis, deal_id: str | None) -> SyncPlan:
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
    if deal_id:
        props, warnings = deal_properties(stored)
        plan.steps.append(SyncStep("update-deal", "PATCH", f"/crm/v3/objects/deals/{deal_id}", {"properties": props}))
        plan.warnings += warnings
    else:
        plan.warnings.append("No deal chosen: the meeting and tasks will be logged without a deal, "
                             "and no deal properties will be written.")
    return plan


def property_setup_plan() -> SyncPlan:
    """Create the Dialo property group and deal properties (run once per HubSpot account)."""
    plan = SyncPlan([SyncStep("create-group", "POST", "/crm/v3/properties/deals/groups",
                              {"name": PROPERTY_GROUP, "label": "Dialo Meeting AI"})])
    wanted = dict(DEAL_PROPERTIES)
    for key, label in CUSTOM_FIELDS.items():
        wanted[CUSTOM_PREFIX + key] = (f"Dialo · {label}", "string", "text")
    for name, (label, kind, field_type) in wanted.items():
        plan.steps.append(SyncStep("create-property", "POST", "/crm/v3/properties/deals",
                                   {"name": name, "label": label, "type": kind, "fieldType": field_type,
                                    "groupName": PROPERTY_GROUP}))
    return plan


def _response_id(response: httpx.Response) -> str | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    return str(payload.get("id")) if isinstance(payload, dict) and payload.get("id") else None


def send_plan(plan: SyncPlan, token: str, client: httpx.Client | None = None, skip: int = 0) -> list[dict]:
    """Live mode: send the steps (after the first `skip` already-sent ones); stop at the first failure."""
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
                response = client.request(step.method, step.path, json=step.body,
                                          headers={"Authorization": f"Bearer {token}"})
            except httpx.HTTPError as error:
                results.append({"index": index, "kind": step.kind, "ok": False,
                                "error": f"network error: {error.__class__.__name__}"})
                break
            already = step.kind in {"create-group", "create-property"} and response.status_code == 409
            ok = response.status_code < 300 or already
            result = {"index": index, "kind": step.kind, "status": response.status_code, "ok": ok,
                      "id": _response_id(response) if ok else None}
            if not ok:
                result["error"] = response.text[:300]
            results.append(result)
            if not ok:
                break
    finally:
        if own:
            client.close()
    return results


def plan_as_dict(plan: SyncPlan) -> dict:
    return {"steps": [step.__dict__ for step in plan.steps], "warnings": plan.warnings,
            "generated_at": datetime.now(timezone.utc).isoformat()}
