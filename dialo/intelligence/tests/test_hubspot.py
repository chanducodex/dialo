from datetime import datetime, timezone

import pytest

from dialo_intel.hubspot import ASSOC_MEETING_TO_DEAL, ASSOC_TASK_TO_DEAL, build_sync_plan, property_setup_plan
from dialo_intel.models import Analysis, MeetingRef, StoredAnalysis
from tests.test_analyze import SAMPLE

STARTED = datetime(2026, 12, 7, 10, 25, tzinfo=timezone.utc)


def stored(**overrides):
    payload = dict(SAMPLE, **overrides)
    return StoredAnalysis(
        meeting=MeetingRef(platform="teams", native_id="123", title="Sales call with Acme Health", started_at=STARTED),
        transcript_source="teams-captions",
        analysis=Analysis.model_validate(payload),
        analyzed_at=datetime(2026, 12, 7, 10, 40, tzinfo=timezone.utc),
    )


def test_plan_creates_meeting_and_tasks_associated_to_the_deal():
    plan = build_sync_plan(stored(), deal_id="9001")
    kinds = [step.kind for step in plan.steps]
    assert kinds[:3] == ["create-meeting", "create-task", "update-deal"] and set(kinds[3:]) == {"field-overwrite"}
    meeting = plan.steps[0]
    assert meeting.method == "POST" and meeting.path == "/crm/v3/objects/meetings"
    assert meeting.body["associations"][0]["to"]["id"] == "9001"
    assert meeting.body["associations"][0]["types"][0]["associationTypeId"] == ASSOC_MEETING_TO_DEAL
    assert "Acme Health wants faster provider credentialing." in meeting.body["properties"]["hs_meeting_body"]
    task = plan.steps[1]
    assert task.body["properties"]["hs_task_subject"] == "Send proposal"
    assert task.body["associations"][0]["types"][0]["associationTypeId"] == ASSOC_TASK_TO_DEAL


def test_timestamps_are_epoch_ms_and_tasks_are_due_after_the_meeting():
    plan = build_sync_plan(stored(), deal_id="9001")
    meeting_ts = plan.steps[0].body["properties"]["hs_timestamp"]
    task_ts = plan.steps[1].body["properties"]["hs_timestamp"]
    assert meeting_ts == int(STARTED.timestamp() * 1000)
    assert task_ts > meeting_ts + 2 * 86_400_000          # due in a few days, not overdue on creation


def field_props(plan):
    return {k: v for step in plan.steps if step.kind.startswith("field-") for k, v in step.body["properties"].items()}


def test_scores_go_in_one_patch_and_each_default_field_in_its_own():
    plan = build_sync_plan(stored(), deal_id="9001")
    deal = next(step for step in plan.steps if step.kind == "update-deal")
    assert deal.method == "PATCH" and deal.path == "/crm/v3/objects/deals/9001"
    props = deal.body["properties"]
    assert props["dialo_lead_score"] == 100
    assert props["dialo_sentiment"] == "positive"
    assert props["dialo_last_meeting_date"] == "2026-12-07"
    assert "budget not confirmed" in props["dialo_risk_flags"]
    assert "dialo_cf_number_of_providers" not in props
    assert field_props(plan) == {"dialo_cf_payer_type": "commercial", "dialo_cf_number_of_providers": "400"}


def test_unknown_or_colliding_custom_fields_are_not_sent():
    plan = build_sync_plan(stored(custom_fields={"lead_score": "1", "favourite_colour": "blue"}), deal_id="9001")
    deal = next(step for step in plan.steps if step.kind == "update-deal")
    assert deal.body["properties"]["dialo_lead_score"] == 100 and field_props(plan) == {}
    assert "colour" not in str([step.body for step in plan.steps])


def test_without_a_deal_the_plan_still_logs_the_meeting_but_skips_deal_writes():
    plan = build_sync_plan(stored(), deal_id=None)
    assert [step.kind for step in plan.steps] == ["create-meeting", "create-task"]
    assert plan.steps[0].body["associations"] == []
    assert plan.warnings and "deal" in plan.warnings[0].lower()


def test_html_from_the_transcript_is_escaped_in_meeting_and_task_bodies():
    s = stored(summary="<script>alert(1)</script>",
               action_items=[{"owner": "<b>x</b>", "task": "t", "due": "", "quote": "<img src=x>"}])
    plan = build_sync_plan(s, deal_id=None)
    assert "<script>" not in plan.steps[0].body["properties"]["hs_meeting_body"]
    task_body = plan.steps[1].body["properties"]["hs_task_body"]
    assert "<img" not in task_body and "&lt;img" in task_body


def test_bad_deal_ids_are_refused():
    with pytest.raises(ValueError):
        build_sync_plan(stored(), deal_id="12; drop")
    with pytest.raises(ValueError):
        build_sync_plan(stored(), deal_id="²")


def test_property_setup_creates_the_group_and_every_dialo_property():
    names = [step.body.get("name") for step in property_setup_plan().steps]
    assert names[0] == "dialo_meeting_ai"
    assert "dialo_lead_score" in names and "dialo_cf_number_of_vendors" in names
