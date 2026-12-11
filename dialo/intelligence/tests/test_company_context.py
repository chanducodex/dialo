"""Company context: the seller, its products and its meeting types (each with the sections its analysis answers),
edited by admins, versioned, and used by every analysis; a rep can change a meeting's type and re-analyse."""
import time
from datetime import datetime, timezone
from html import unescape

import pytest

from dialo_intel.analyze import analysis_schema, analyze_meeting
from dialo_intel.company_context import (DEFAULT_CONTEXT, NOT_DISCUSSED, CompanyContext, ContextError, MeetingType,
                                         Product, clean_context, clean_keyterms, keyterms_heard)
from dialo_intel.context_store import ContextStore
from dialo_intel.hubspot import meeting_body_html
from dialo_intel.models import Analysis, Line, MeetingRef, StoredAnalysis
from dialo_intel.notify import Brand, recap_email
from dialo_intel.prompts import SYSTEM, system_prompt
from tests.fakes import ORIGIN, ROW, World
from tests.test_analyze import SAMPLE, FakeLlm

ADMIN, MEMBER = "admin@example.test", "sam@example.test"
LINES = [Line(speaker="Sam", text="Our renewal is due in March", start_ms=0)]
MEETING = MeetingRef(platform="teams", native_id="1", meeting_id=6)


def form_for(context: CompanyContext, **changes) -> dict:
    """The admin form for a context, as the page posts it."""
    data = {"seller": context.seller, "short_name": context.short_name, "about": context.about,
            "product_name": [p.name for p in context.products], "product_line": [p.line for p in context.products],
            "product_hints": [p.field_hints for p in context.products],
            "type_name": [t.name for t in context.meeting_types],
            "type_sections": ["\n".join(t.sections) for t in context.meeting_types],
            "keyterms": "\n".join(context.keyterms)}
    return {**data, **changes}


@pytest.fixture
def world(tmp_path):
    made = World(tmp_path)
    made.client(ADMIN)                     # the first sign-in: the admin
    return made


def store_of(world) -> ContextStore:
    return world.service.company_context


# ---- the context itself -------------------------------------------------------------------------------
def test_a_fresh_install_starts_from_the_built_in_context(tmp_path):
    store = ContextStore(tmp_path / "c.db")
    current = store.current()
    assert current.version == 1
    assert [p.name for p in current.products] == ["PRIME", "ComplyScore", "AInfinity", "IT Services"]
    assert {"discovery", "demo", "renewal", "internal", "other"} <= set(current.type_names)
    assert current.type_named("Discovery").sections                     # names match in any case
    assert system_prompt(current) == SYSTEM


def test_the_system_prompt_is_written_from_the_context():
    text = system_prompt(DEFAULT_CONTEXT)
    assert "Atlas Systems" in text and "- PRIME: provider data management" in text
    assert "payer_type, number_of_providers" in text
    edited = CompanyContext("Northwind Health Tech", "Northwind", "We sell to hospitals.",
                            (Product("Ledger", "billing for clinics.", "clinic_count"),), DEFAULT_CONTEXT.meeting_types)
    changed = system_prompt(edited)
    assert "Northwind Health Tech's meeting analyst" in changed and "the Northwind rep" in changed
    assert "We sell to hospitals." in changed and "- Ledger: billing for clinics." in changed
    assert "PRIME" not in changed and "Atlas" not in changed


def test_saving_makes_a_new_version_and_old_versions_stay_readable(tmp_path):
    store = ContextStore(tmp_path / "c.db")
    first = store.current()
    renamed = CompanyContext(first.seller, first.short_name, first.about,
                             (Product("PRIME", "credentialing, now with directories.", ""), *first.products[1:]),
                             first.meeting_types)
    saved = store.save(renamed, ADMIN)
    assert saved.version == 2 and store.current().products[0].line == "credentialing, now with directories."
    assert store.get(1).products[0].line == first.products[0].line
    assert [h["version"] for h in store.history()] == [2, 1] and store.history()[0]["saved_by"] == ADMIN


@pytest.mark.parametrize("changes, words", [
    ({"seller": ""}, "company name"),
    ({"type_name": ["discovery", "Discovery"], "type_sections": ["", ""]}, "twice"),
    ({"type_name": [""], "type_sections": ["A section"]}, "meeting type"),
    ({"type_name": ["demo!"], "type_sections": [""]}, "meeting type name"),
    ({"product_name": [""], "product_line": ["a line with no name"], "product_hints": [""]}, "product"),
    ({"type_name": [], "type_sections": []}, "at least one meeting type"),
])
def test_bad_contexts_are_refused(changes, words):
    with pytest.raises(ContextError) as error:
        clean_context(form_for(DEFAULT_CONTEXT, **changes))
    assert words.lower() in str(error.value).lower()


def test_blank_rows_are_skipped_and_the_short_name_defaults_to_the_first_word():
    cleaned = clean_context(form_for(DEFAULT_CONTEXT, short_name="", product_name=["PRIME", ""],
                                     product_line=["credentialing.", ""], product_hints=["", ""],
                                     type_name=["discovery", "", "internal"],
                                     type_sections=["Pain\n\n Budget \n", "", ""]))
    assert cleaned.short_name == "Atlas" and [p.name for p in cleaned.products] == ["PRIME"]
    assert cleaned.type_names == ("discovery", "internal")
    assert cleaned.type_named("discovery").sections == ("Pain", "Budget")


def test_the_internal_type_stays_so_internal_meetings_stay_out_of_customer_numbers():
    others = [t for t in DEFAULT_CONTEXT.meeting_types if t.name != "internal"]
    with pytest.raises(ContextError) as error:
        clean_context(form_for(DEFAULT_CONTEXT, type_name=[t.name for t in others],
                               type_sections=["\n".join(t.sections) for t in others]))
    assert "internal" in str(error.value)
    capitalised = clean_context(form_for(DEFAULT_CONTEXT, type_name=[
        "Internal" if name == "internal" else name for name in DEFAULT_CONTEXT.type_names]))
    assert "internal" in capitalised.type_names and "Internal" not in capitalised.type_names


def test_a_key_term_never_starts_with_the_comment_mark_of_the_terms_file():
    assert clean_keyterms("#Fabrikam\n# \n## CAQH\nPRIME") == ("Fabrikam", "CAQH", "PRIME")


# ---- the analysis ---------------------------------------------------------------------------------------
def test_each_meeting_type_lists_its_sections_and_the_schema_allows_only_known_types():
    context = CompanyContext("Atlas Systems", "Atlas", "", DEFAULT_CONTEXT.products,
                             (MeetingType("discovery", ("Pain",)), MeetingType("renewal", ("Renewal date", "Price change"))))
    llm = FakeLlm(SAMPLE)
    analyze_meeting(MEETING, LINES, "whisper", llm, context=context)
    call = llm.calls[0]
    assert "renewal: Renewal date; Price change" in call["prompt"]
    assert call["schema"]["properties"]["meeting_type"]["enum"] == ["discovery", "renewal"]
    assert "type_sections" in call["schema"]["required"]
    assert call["schema"] == analysis_schema(context=context)


def test_any_short_name_is_written_into_the_schema_as_typed():
    context = CompanyContext("Contoso Labs", r"Contoso\1 \g<0>", "", DEFAULT_CONTEXT.products,
                             DEFAULT_CONTEXT.meeting_types)
    schema = analysis_schema(context=context)
    described = schema["properties"]["recommended_actions"]["description"]
    assert r"Contoso\1 \g<0>" in described and "Atlas" not in described


def test_unanswered_sections_say_not_discussed_and_stray_ones_are_dropped():
    context = CompanyContext("Atlas Systems", "Atlas", "", DEFAULT_CONTEXT.products,
                             (MeetingType("renewal", ("Renewal date", "Price change")), MeetingType("other")))
    payload = {**SAMPLE, "meeting_type": "Renewal", "type_sections": [
        {"section": "renewal DATE", "answer": "March 31"}, {"section": "Weather", "answer": "sunny"}]}
    stored = analyze_meeting(MEETING, LINES, "whisper", FakeLlm(payload), context=context)
    assert stored.analysis.meeting_type == "renewal"
    assert [(s.section, s.answer) for s in stored.analysis.type_sections] == [
        ("Renewal date", "March 31"), ("Price change", NOT_DISCUSSED)]


def test_a_type_chosen_by_the_rep_is_the_one_used():
    llm = FakeLlm(SAMPLE)                                                   # the model still says "discovery"
    stored = analyze_meeting(MEETING, LINES, "whisper", llm, context=DEFAULT_CONTEXT, meeting_type="demo")
    assert stored.analysis.meeting_type == "demo"
    assert [s.section for s in stored.analysis.type_sections] == list(DEFAULT_CONTEXT.type_named("demo").sections)
    assert llm.calls[0]["schema"]["properties"]["meeting_type"]["enum"] == ["demo"]
    assert 'meeting_type is exactly "demo"' in llm.calls[0]["prompt"]


def test_the_types_answers_go_in_the_recap_email_and_the_hubspot_note():
    context = CompanyContext("Atlas Systems", "Atlas", "", DEFAULT_CONTEXT.products,
                             (MeetingType("renewal", ("Renewal date", "Price change")), MeetingType("internal")))
    payload = {**SAMPLE, "meeting_type": "renewal", "type_sections": [
        {"section": "Renewal date", "answer": "<b>March 31</b>"}]}
    stored = analyze_meeting(MEETING, LINES, "whisper", FakeLlm(payload), context=context)
    email = recap_email(stored, "Asha", ("asha@example.test",), Brand("http://dialo.example.test"))
    assert "Renewal notes" in email.text and "Renewal date: <b>March 31</b>" in email.text
    assert "Price change" not in email.text                                  # "Not discussed" adds nothing to send
    assert "Renewal date: &lt;b&gt;March 31&lt;/b&gt;" in email.html and "<b>March 31</b>" not in email.html
    body = meeting_body_html(stored)
    assert "<strong>Renewal notes</strong>" in body and "Renewal date: &lt;b&gt;March 31&lt;/b&gt;" in body
    assert "Price change" not in body
    old = StoredAnalysis(meeting=MEETING, transcript_source="whisper", analysis=Analysis.model_validate(SAMPLE),
                         analyzed_at=datetime(2026, 12, 1, tzinfo=timezone.utc))
    assert "Discovery notes" not in recap_email(old, "Asha", (), Brand("http://dialo.example.test")).text
    assert "Discovery notes" not in meeting_body_html(old)


def test_analyses_stored_before_company_context_still_load():
    old = {"meeting": {"platform": "teams", "native_id": "1"}, "transcript_source": "whisper", "analysis": SAMPLE,
           "analyzed_at": "2026-12-01T10:00:00+00:00", "model": "claude"}
    stored = StoredAnalysis.model_validate(old)
    assert stored.context_version is None and stored.analysis.type_sections == []


# ---- through the app ------------------------------------------------------------------------------------
def test_editing_a_product_changes_the_prompt_the_next_analysis_uses(world):
    admin = world.client(ADMIN)
    current = store_of(world).current()
    lines = [p.line for p in current.products]
    lines[0] = "credentialing and payer enrollment for Fabrikam-sized networks."
    saved = admin.post("/settings/context", data=form_for(current, product_line=lines), headers=ORIGIN)
    assert saved.status_code == 200 and "version 2" in unescape(saved.text)
    stored = world.service.analyze(world.operator_engine, 6)
    assert "Fabrikam-sized networks" in world.service.llm.calls[-1]["system"]
    assert stored.context_version == 2 == store_of(world).current().version


def test_a_new_meeting_type_adds_its_section(world):
    admin = world.client(ADMIN)
    current = store_of(world).current()
    admin.post("/settings/context", headers=ORIGIN, data=form_for(
        current, type_name=[*current.type_names, "pilot review"],
        type_sections=[*("\n".join(t.sections) for t in current.meeting_types), "Pilot success criteria"]))
    world.service.llm = FakeLlm({**SAMPLE, "meeting_type": "pilot review"})
    stored = world.service.analyze(world.operator_engine, 6)
    assert "pilot review: Pilot success criteria" in world.service.llm.calls[-1]["prompt"]
    assert [(s.section, s.answer) for s in stored.analysis.type_sections] == [("Pilot success criteria", NOT_DISCUSSED)]


def test_custom_fields_can_target_the_contexts_products_and_meeting_types(world):
    admin = world.client(ADMIN)
    current = store_of(world).current()
    admin.post("/settings/context", headers=ORIGIN, data=form_for(
        current, product_name=[*current.product_names, "Ledger"], product_line=[*(p.line for p in current.products), ""],
        product_hints=[*(p.field_hints for p in current.products), ""],
        type_name=[*current.type_names, "pilot review"],
        type_sections=[*("\n".join(t.sections) for t in current.meeting_types), ""]))
    page = admin.get("/settings/fields").text
    assert '<option value="Ledger"' in page and '<option value="pilot review"' in page
    field = {"name": "Pilot users", "prompt": "How many users are in the pilot?", "output_type": "number",
             "options": "", "hubspot_object": "deal", "hubspot_property": "dialo_cf_pilot_users",
             "write_rule": "overwrite", "product": "Ledger", "meeting_type": "pilot review"}
    added = admin.post("/settings/fields", data=field, headers=ORIGIN)
    assert "Pilot users added" in unescape(added.text)
    assert any(f.product == "Ledger" and f.meeting_type == "pilot review" for f in world.service.fields.all())
    unknown = admin.post("/settings/fields", data={**field, "name": "Other", "product": "Widgets"}, headers=ORIGIN)
    assert "valid product" in unescape(unknown.text)


def test_every_analysis_records_its_context_version(world):
    stored = world.service.analyze(world.operator_engine, 6)
    assert stored.context_version == store_of(world).current().version == 1
    assert world.service.store.get(6).context_version == 1


def test_only_admins_open_or_change_the_company_context(world):
    admin, member = world.client(ADMIN), world.client(MEMBER)
    page = admin.get("/settings/context")
    assert page.status_code == 200 and "Company context" in page.text and 'value="PRIME"' in page.text
    assert member.get("/settings/context").status_code == 403
    refused = member.post("/settings/context", data=form_for(DEFAULT_CONTEXT, seller="Mallory Inc"), headers=ORIGIN)
    assert refused.status_code == 403 and store_of(world).current().seller == "Atlas Systems"
    hub = admin.get("/settings").text
    assert "/settings/context" in hub and "/settings/context" not in member.get("/settings").text


def test_a_refused_save_keeps_the_current_version(world):
    admin = world.client(ADMIN)
    response = admin.post("/settings/context", data=form_for(DEFAULT_CONTEXT, seller=""), headers=ORIGIN)
    assert "company name" in unescape(response.text).lower() and store_of(world).current().version == 1


def test_the_rep_changes_the_meeting_type_and_it_is_analysed_again(world):
    world.service.analyze(world.operator_engine, 6)
    admin = world.client(ADMIN)
    page = admin.get("/meetings/6").text
    assert 'action="/meetings/6/meeting-type"' in page and "Company context version 1" in page
    response = admin.post("/meetings/6/meeting-type", data={"meeting_type": "demo"}, headers=ORIGIN,
                          follow_redirects=False)
    assert response.status_code == 303
    for _ in range(100):
        found = world.service.store.get(6)
        if found.analysis.meeting_type == "demo" and not world.service.is_busy(6):
            break
        time.sleep(0.05)
    assert world.service.store.get(6).analysis.meeting_type == "demo"
    assert store_of(world).chosen_type(6) == "demo"


def test_an_unknown_type_or_someone_elses_meeting_is_refused(world):
    admin = world.client(ADMIN)
    bad = admin.post("/meetings/6/meeting-type", data={"meeting_type": "party"}, headers=ORIGIN,
                     follow_redirects=False)
    assert "error=" in bad.headers["location"] and store_of(world).chosen_type(6) is None
    member = world.client(MEMBER)
    refused = member.post("/meetings/6/meeting-type", data={"meeting_type": "demo"}, headers=ORIGIN,
                          follow_redirects=False)
    assert "error=" in refused.headers["location"] and store_of(world).chosen_type(6) is None


def test_the_type_cant_change_while_the_call_is_still_going(world):
    world.service.analyze(world.operator_engine, 6)
    world.operator_engine.rows = [{**ROW, "status": "active", "end_time": None}]
    response = world.client(ADMIN).post("/meetings/6/meeting-type", data={"meeting_type": "demo"}, headers=ORIGIN,
                                        follow_redirects=False)
    assert "still going" in unescape(response.headers["location"]).replace("+", " ")
    assert store_of(world).chosen_type(6) is None and not world.service.is_busy(6)
    page = world.client(ADMIN).get("/meetings/6").text
    assert "Discovery notes" in page and 'action="/meetings/6/meeting-type"' not in page


def test_only_people_who_may_act_on_a_private_meeting_change_its_type(tmp_path, monkeypatch):
    from tests.collab_world import BEN as COLLEAGUE, MEETING as PRIVATE, SAM, browser, make_private, make_world
    collab = make_world(tmp_path, monkeypatch)
    make_private(collab)
    chosen = collab.service.company_context.chosen_type
    for outsider in (ADMIN, COLLEAGUE):                  # an admin who wasn't in it, a colleague who wasn't either
        refused = browser(collab, outsider).post(f"/meetings/{PRIVATE}/meeting-type", data={"meeting_type": "demo"},
                                                 headers=ORIGIN, follow_redirects=False)
        assert "error=" in refused.headers["location"] and chosen(PRIVATE) is None
    allowed = browser(collab, SAM).post(f"/meetings/{PRIVATE}/meeting-type", data={"meeting_type": "demo"},
                                        headers=ORIGIN, follow_redirects=False)
    assert "error=" not in allowed.headers["location"] and chosen(PRIVATE) == "demo"


def test_the_meeting_page_shows_the_types_answers_and_escapes_them(world):
    payload = {**SAMPLE, "meeting_type": "renewal", "type_sections": [
        {"section": "Renewal risks", "answer": "<b>Budget</b> freeze until Q3"}]}
    world.service.llm = FakeLlm(payload)
    world.service.analyze(world.operator_engine, 6)
    page = world.client(ADMIN).get("/meetings/6").text
    assert "Renewal notes" in page and "Usage and value delivered" in page and NOT_DISCUSSED in page
    assert "&lt;b&gt;Budget&lt;/b&gt; freeze until Q3" in page and "<b>Budget</b>" not in page


def test_admin_text_on_the_context_page_is_escaped(world):
    admin = world.client(ADMIN)
    current = store_of(world).current()
    admin.post("/settings/context", headers=ORIGIN, data=form_for(
        current, product_name=[*current.product_names, '<img src=x onerror="alert(1)">'],
        product_line=[*(p.line for p in current.products), "x"],
        product_hints=[*(p.field_hints for p in current.products), ""]))
    page = admin.get("/settings/context").text
    assert "&lt;img src=x" in page and '<img src=x onerror' not in page


def test_an_old_analysis_renders_on_the_meeting_page(world):
    world.service.store.save(StoredAnalysis(meeting=MeetingRef(platform="teams", native_id="2908", meeting_id=6,
                                                               owner_id=1),
                                            transcript_source="whisper", analysis=Analysis.model_validate(SAMPLE),
                                            analyzed_at=datetime(2026, 12, 1, tzinfo=timezone.utc)))
    page = world.client(ADMIN).get("/meetings/6")
    assert page.status_code == 200 and "Acme Health wants faster provider credentialing." in page.text


# ---- transcription key terms ----------------------------------------------------------------------------
def test_key_terms_are_saved_suggested_and_written_for_transcription(tmp_path):
    target = tmp_path / "shared" / "keyterms.txt"
    world = World(tmp_path, keyterms_file=str(target))
    admin = world.client(ADMIN)
    world.operator_engine.rows = [{**ROW, "data": {"attendees": [{"email": "buyer@fabrikam.test"}]}}]
    world.service.store.remember_meetings(world.operator_engine.rows)
    world.service.analyze(world.operator_engine, 6)
    assert "Fabrikam" not in admin.get("/settings/context").text
    suggested = admin.get("/settings/context?suggest=1").text
    assert "Fabrikam" in suggested and "ComplyScore" in suggested
    current = store_of(world).current()
    admin.post("/settings/context", data=form_for(current, keyterms="PRIME\nCAQH\n\nprime\nNorthwind Traders"),
               headers=ORIGIN)
    assert store_of(world).current().keyterms == ("PRIME", "CAQH", "Northwind Traders")
    assert target.read_text(encoding="utf-8").splitlines()[-3:] == ["PRIME", "CAQH", "Northwind Traders"]


def test_a_missing_key_terms_file_is_written_when_dialo_starts(tmp_path):
    target = tmp_path / "shared" / "keyterms.txt"
    World(tmp_path, keyterms_file=str(target))
    assert target.read_text(encoding="utf-8").splitlines()[1:] == list(DEFAULT_CONTEXT.keyterms)
    target.write_text("Fabrikam\n", encoding="utf-8")
    World(tmp_path, keyterms_file=str(target))                   # an existing file is left for the next save
    assert target.read_text(encoding="utf-8") == "Fabrikam\n"


def test_the_page_says_when_transcription_can_take_only_the_first_terms(world):
    admin = world.client(ADMIN)
    many = [f"Northwind Regional Health Partners {n}" for n in range(60)]
    admin.post("/settings/context", data=form_for(store_of(world).current(), keyterms="\n".join(many)),
               headers=ORIGIN)
    page = unescape(admin.get("/settings/context").text)
    heard = keyterms_heard(store_of(world).current().keyterms)
    assert 0 < heard < 60 and f"Transcription uses the first {heard} of these" in page
    short = admin.post("/settings/context", data=form_for(store_of(world).current(), keyterms="PRIME\nCAQH"),
                       headers=ORIGIN)
    assert "Transcription uses the first" not in unescape(short.text)
