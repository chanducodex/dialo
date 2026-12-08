"""Custom AI fields: admins define what Claude extracts and which HubSpot property it fills."""
import json
from datetime import datetime, timezone
from html import unescape

import httpx
import pytest

from dialo_intel.analyze import analysis_schema, analyze_meeting, apply_fields
from dialo_intel.fields_store import DEFAULT_FIELDS, MAX_ACTIVE, FieldError, FieldStore, clean_field
from dialo_intel.hubspot import build_sync_plan, property_setup_plan, send_plan
from dialo_intel.hubspot_fields import merge_with_current
from dialo_intel.models import Analysis, Line, MeetingRef, StoredAnalysis
from tests.fakes import ORIGIN, World
from tests.test_analyze import SAMPLE, FakeLlm

ADMIN, MEMBER = "admin@example.test", "sam@example.test"


def form(**overrides):
    base = {"name": "Budget amount", "prompt": "What budget did the customer mention?", "output_type": "number",
            "options": "", "hubspot_object": "deal", "hubspot_property": "dialo_cf_budget_amount",
            "write_rule": "overwrite", "product": "any", "meeting_type": "any"}
    return {**base, **overrides}


@pytest.fixture
def store(tmp_path):
    return FieldStore(tmp_path / "f.db")


# ---- definitions ---------------------------------------------------------------------------------
def test_the_existing_product_fields_are_there_by_default(store):
    keys = [f.key for f in store.active()]
    assert {"payer_type", "number_of_providers", "number_of_vendors", "frameworks_in_scope"} <= set(keys)
    assert keys == [f.key for f in DEFAULT_FIELDS]
    prime = next(f for f in store.active() if f.key == "payer_type")
    assert prime.product == "PRIME" and prime.hubspot_property == "dialo_cf_payer_type"


def test_a_field_is_cleaned_from_the_form():
    field = clean_field(form(name="  Budget amount! "))
    assert field.key == "budget_amount" and field.output_type == "number" and field.options == ()


@pytest.mark.parametrize("change, words", [
    ({"name": ""}, "name"),
    ({"prompt": ""}, "prompt"),
    ({"prompt": "x" * 501}, "prompt"),
    ({"output_type": "colour"}, "output type"),
    ({"output_type": "dropdown", "options": ""}, "options"),
    ({"hubspot_property": "Bad Name"}, "HubSpot property"),
    ({"hubspot_object": "ticket-ish"}, "HubSpot object"),
    ({"write_rule": "sometimes"}, "write rule"),
    ({"product": "Widgets"}, "product"),
    ({"hubspot_property": "dialo_lead_score"}, "Dialo's own"),
])
def test_bad_fields_are_refused(change, words):
    with pytest.raises(FieldError) as error:
        clean_field(form(**change))
    assert words.lower() in str(error.value).lower()


def test_dropdown_options_are_split_and_trimmed():
    field = clean_field(form(output_type="dropdown", options="Commercial, Medicaid\n Medicare ,,"))
    assert field.options == ("Commercial", "Medicaid", "Medicare")


def test_fields_are_added_changed_turned_off_and_removed(store):
    added = store.add(clean_field(form()))
    assert store.get(added.id).name == "Budget amount" and added.key in [f.key for f in store.active()]
    store.update(added.id, clean_field(form(prompt="Budget in dollars?")))
    assert store.get(added.id).prompt == "Budget in dollars?"
    store.set_active(added.id, False)
    assert added.key not in [f.key for f in store.active()] and added.key in [f.key for f in store.all()]
    store.delete(added.id)
    assert store.get(added.id) is None


def test_two_fields_cant_share_a_name(store):
    store.add(clean_field(form()))
    with pytest.raises(FieldError):
        store.add(clean_field(form()))


# ---- analysis --------------------------------------------------------------------------------------
def test_the_schema_asks_for_exactly_the_active_fields_with_a_quote_each(store):
    schema = analysis_schema(store.active())
    cf = schema["properties"]["custom_fields"]
    assert cf["type"] == "object" and set(cf["required"]) == {f.key for f in store.active()}
    assert cf["properties"]["payer_type"]["required"] == ["value", "quote"]
    assert "custom_field_quotes" not in schema["properties"]


def test_dropdown_values_are_limited_to_the_options_in_the_schema(tmp_path):
    fields = [clean_field(form(name="Payer", output_type="dropdown", options="Commercial, Medicaid"))]
    value = analysis_schema(fields)["properties"]["custom_fields"]["properties"]["payer"]["properties"]["value"]
    assert value["enum"] == ["Commercial", "Medicaid", "not stated"]


def test_the_prompt_lists_each_field_and_quotes_are_kept_with_their_time(store):
    payload = dict(SAMPLE, custom_fields={
        "payer_type": {"value": "commercial", "quote": "we are a commercial plan"},
        "number_of_providers": {"value": "about 400", "quote": "roughly 400 providers"},
        "number_of_vendors": {"value": "not stated", "quote": ""}})
    llm = FakeLlm(payload)
    lines = [Line(speaker="Sam", text="Hello", start_ms=10_000),
             Line(speaker="Sam", text="We are a commercial plan with roughly 400 providers.", start_ms=75_000)]
    stored = analyze_meeting(MeetingRef(platform="teams", native_id="1"), lines, "whisper", llm, fields=store.active())
    assert "payer_type" in llm.calls[0]["prompt"] and "What type of payer" in llm.calls[0]["prompt"]
    a = stored.analysis
    assert a.custom_fields == {"payer_type": "commercial", "number_of_providers": "400"}     # numbers cleaned
    assert a.custom_field_quotes["payer_type"] == "we are a commercial plan"
    assert a.custom_field_seconds["payer_type"] == 65                                     # from the first line


def test_fields_for_another_product_or_meeting_type_are_dropped():
    fields = [clean_field(form(name="Vendors", product="ComplyScore")),
              clean_field(form(name="Demo rating", meeting_type="demo", output_type="text")),
              clean_field(form(name="Decision", output_type="yes_no"))]
    analysis = Analysis.model_validate(dict(SAMPLE, custom_fields={"vendors": "40", "demo_rating": "great",
                                                                   "decision": "Yes, they decided"}))
    cleaned = apply_fields(analysis, fields, [])
    assert cleaned.custom_fields == {"decision": "yes"}         # discovery about PRIME, not ComplyScore


def test_old_stored_analyses_still_load():
    old = Analysis.model_validate(SAMPLE)
    assert old.custom_fields["payer_type"] == "commercial" and old.custom_field_quotes == {}


# ---- HubSpot -----------------------------------------------------------------------------------------
def stored_with(custom_fields, quotes=None):
    analysis = Analysis.model_validate(dict(SAMPLE, custom_fields=custom_fields))
    analysis = analysis.model_copy(update={"custom_field_quotes": quotes or {}})
    return StoredAnalysis(meeting=MeetingRef(platform="teams", native_id="1", title="Acme call"),
                          transcript_source="whisper", analysis=analysis,
                          analyzed_at=datetime(2026, 12, 7, tzinfo=timezone.utc))


def test_the_hubspot_plan_follows_each_fields_property_and_write_rule():
    fields = [clean_field(form(name="Budget amount", hubspot_property="budget_amount", write_rule="overwrite")),
              clean_field(form(name="Timeline", output_type="text", hubspot_property="dialo_timeline",
                               write_rule="if_empty")),
              clean_field(form(name="Pain", output_type="text", hubspot_property="dialo_pain", write_rule="append")),
              clean_field(form(name="Champion", output_type="text", hubspot_property="dialo_champion",
                               write_rule="suggest")),
              clean_field(form(name="Title", output_type="text", hubspot_object="contact",
                               hubspot_property="dialo_title"))]
    plan = build_sync_plan(stored_with({"budget_amount": "50000", "timeline": "Q2", "pain": "backlog",
                                        "champion": "Ana", "title": "VP Ops"}), "9001", fields=fields)
    kinds = [s.kind for s in plan.steps]
    assert kinds[-4:] == ["update-deal", "field-overwrite", "field-if-empty", "field-append"]
    assert "budget_amount" not in plan.steps[kinds.index("update-deal")].body["properties"]   # scores alone
    assert plan.steps[-3].body == {"properties": {"budget_amount": "50000"}}
    assert plan.steps[-1].body == {"properties": {"dialo_pain": "2026-12-07: backlog"}}      # the meeting's date
    assert "dialo_champion" not in str([s.body for s in plan.steps])            # suggest only: never written
    writes = {w["field"]: w for w in plan.field_writes}
    assert writes["Champion"]["status"].startswith("Suggested") and writes["Title"]["status"].startswith("Not sent")
    assert writes["Timeline"]["rule"] == "Only if empty" and writes["Budget amount"]["property"] == "budget_amount"


def test_property_setup_creates_dropdowns_with_their_options():
    fields = [clean_field(form(name="Payer", output_type="dropdown", options="Commercial, Medicaid",
                               hubspot_property="dialo_cf_payer"))]
    steps = [s for s in property_setup_plan(fields).steps if s.body.get("name") == "dialo_cf_payer"]
    assert steps[0].body["type"] == "enumeration" and [o["value"] for o in steps[0].body["options"]] == [
        "Commercial", "Medicaid"]


# ---- the admin page ----------------------------------------------------------------------------------
@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_admins_manage_fields_and_members_cant(world):
    admin = world.client(ADMIN)
    page = unescape(admin.get("/settings/fields").text)
    assert "Payer type" in page and "dialo_cf_payer_type" in page
    added = admin.post("/settings/fields", data=form(), headers=ORIGIN)
    assert "Budget amount" in unescape(added.text) and "added" in added.text
    bad = admin.post("/settings/fields", data=form(name=""), headers=ORIGIN)
    assert "name" in unescape(bad.text).lower()
    member = world.client(MEMBER)
    assert member.get("/settings/fields").status_code == 403
    assert member.post("/settings/fields", data=form(name="Sneaky"), headers=ORIGIN).status_code == 403


def test_analysis_uses_the_fields_set_on_the_page(world):
    admin = world.client(ADMIN)
    admin.post("/settings/fields", data=form(), headers=ORIGIN)
    assert world.service.fields is not None
    assert "budget_amount" in [f.key for f in world.service.fields.active()]


def test_fields_are_edited_turned_off_and_deleted_on_the_page(world):
    admin = world.client(ADMIN)
    store = world.service.fields
    field_id = store.add(clean_field(form())).id
    assert "Edit Budget amount" in unescape(admin.get(f"/settings/fields/{field_id}").text)
    saved = admin.post(f"/settings/fields/{field_id}", data=form(prompt="Budget in dollars?"), headers=ORIGIN)
    assert "saved" in saved.text and store.get(field_id).prompt == "Budget in dollars?"
    bad = admin.post(f"/settings/fields/{field_id}", data=form(output_type="colour"), headers=ORIGIN)
    assert "output type" in unescape(bad.text).lower()
    admin.post(f"/settings/fields/{field_id}/active", data={"active": "off"}, headers=ORIGIN)
    assert store.get(field_id).active is False
    admin.post(f"/settings/fields/{field_id}/active", data={"active": "on"}, headers=ORIGIN)
    assert store.get(field_id).active is True
    gone = admin.post(f"/settings/fields/{field_id}/delete", headers=ORIGIN)
    assert "deleted" in gone.text and store.get(field_id) is None
    for path in (f"/settings/fields/{field_id}", ):
        assert "doesn't exist" in unescape(admin.get(path).text)
    for action in ("", "/active", "/delete"):
        assert "doesn't exist" in unescape(admin.post(f"/settings/fields/{field_id}{action}", data=form(),
                                                       headers=ORIGIN).text)


@pytest.mark.parametrize("obj, prop", [("deal", "dealname"), ("deal", "dealstage"), ("deal", "amount"),
                                       ("deal", "hubspot_owner_id"), ("deal", "hs_priority"),
                                       ("contact", "email"), ("contact", "hs_lead_status"), ("company", "domain")])
def test_hubspot_core_properties_cant_be_targets(obj, prop):
    with pytest.raises(FieldError) as error:
        clean_field(form(hubspot_object=obj, hubspot_property=prop))
    assert "core" in str(error.value)


def test_append_with_date_is_only_for_text_fields():
    with pytest.raises(FieldError) as error:
        clean_field(form(output_type="number", write_rule="append"))
    assert "text" in str(error.value)
    assert clean_field(form(output_type="text", write_rule="append")).write_rule == "append"


def test_at_most_twenty_fields_are_on(store):
    for n in range(MAX_ACTIVE - len(store.active())):
        store.add(clean_field(form(name=f"Field {n}", hubspot_property=f"dialo_f_{n}")))
    with pytest.raises(FieldError):
        store.add(clean_field(form(name="One too many", hubspot_property="dialo_extra")))
    first = store.active()[0]
    store.set_active(first.id, False)
    store.add(clean_field(form(name="Now it fits", hubspot_property="dialo_fits")))
    with pytest.raises(FieldError):
        store.set_active(first.id, True)


def test_values_are_cleaned_again_before_hubspot():
    fields = [clean_field(form(name="Providers", hubspot_property="dialo_providers")),
              clean_field(form(name="Decision date", output_type="date", hubspot_property="dialo_decision")),
              clean_field(form(name="Payer", output_type="dropdown", options="Commercial, Medicaid",
                               hubspot_property="dialo_payer"))]
    old = stored_with({"providers": "about 400", "decision_date": "end of Q3", "payer": "Tricare"})
    plan = build_sync_plan(old, "9001", fields=fields)
    written = [s.body["properties"] for s in plan.steps if s.kind.startswith("field-")]
    assert written == [{"dialo_providers": "400"}]
    status = {w["field"]: w["status"] for w in plan.field_writes}
    assert "YYYY-MM-DD" in status["Decision date"] and status["Payer"].startswith("Not sent")


def test_a_real_date_is_kept_and_the_plan_doesnt_depend_on_today():
    fields = [clean_field(form(name="Decision date", output_type="date", hubspot_property="dialo_decision")),
              clean_field(form(name="Pain", output_type="text", write_rule="append", hubspot_property="dialo_pain"))]
    s = stored_with({"decision_date": "We decide on 2027-03-31", "pain": "backlog"})
    first, again = build_sync_plan(s, "9001", fields=fields), build_sync_plan(s, "9001", fields=fields)
    assert [x.body for x in first.steps] == [x.body for x in again.steps]
    assert {"dialo_decision": "2027-03-31"} in [x.body["properties"] for x in first.steps]


def test_append_skips_a_dated_line_thats_already_there():
    line = "2026-12-07: backlog"
    assert merge_with_current("field-append", {"p": line}, {"p": f"2026-12-01: old\n{line}"}) == {}
    assert merge_with_current("field-append", {"p": line}, {"p": "2026-12-01: old"}) == {"p": f"2026-12-01: old\n{line}"}
    assert merge_with_current("field-if-empty", {"p": "x"}, {"p": "set"}) == {}


def test_a_refused_field_doesnt_stop_the_scores_or_the_other_fields():
    fields = [clean_field(form(name="Budget amount", hubspot_property="dialo_budget")),
              clean_field(form(name="Pain", output_type="text", hubspot_property="dialo_pain"))]
    plan = build_sync_plan(stored_with({"budget_amount": "5", "pain": "backlog"}), "9001", fields=fields)
    missing = {"status": "error", "category": "VALIDATION_ERROR", "message": "Property values were not valid: " +
               json.dumps([{"isValid": False, "message": "Property does not exist", "error": "PROPERTY_DOESNT_EXIST",
                            "name": "dialo_budget"}])}

    def handler(request):
        body = json.loads(request.content or b"{}")
        if "dialo_budget" in body.get("properties", {}):
            return httpx.Response(400, json=missing)
        return httpx.Response(200, json={"id": "1"})

    client = httpx.Client(base_url="https://api.hubapi.com", transport=httpx.MockTransport(handler))
    results = send_plan(plan, "tok", client=client)
    by_kind = [(r["kind"], r["ok"]) for r in results]
    assert by_kind == [("create-meeting", True), ("create-task", True), ("update-deal", True),
                       ("field-overwrite", False), ("field-overwrite", True)]
    assert "dialo_budget" in results[3]["error"] and "run HubSpot setup" in results[3]["error"]


def test_turning_every_field_off_means_no_custom_fields():
    llm = FakeLlm(SAMPLE)
    lines = [Line(speaker="Sam", text="Hello", start_ms=0)]
    stored = analyze_meeting(MeetingRef(platform="teams", native_id="1"), lines, "whisper", llm, fields=[])
    assert stored.analysis.custom_fields == {}
    assert llm.calls[0]["schema"]["properties"]["custom_fields"]["properties"] == {}
