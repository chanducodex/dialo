"""The meeting page's AI notes: the At a glance strip, the section index and folds, plain-word action labels with real
links, the side column that scrolls with the page, and suggested questions for Dialo AI. Fictional data only."""
import re
from html import unescape
from pathlib import Path

import pytest

from dialo_intel import meeting_view as view
from dialo_intel.email_layout import Section, action_label, layout, plain
from dialo_intel.models import ACTION_TYPES, Analysis
from dialo_intel.notify import recap_email
from tests.fakes import World
from tests.test_analyze import SAMPLE
from tests.test_recap_format import BRAND, SECTIONS, stored

ADMIN = "admin@example.test"
STATIC = Path(__file__).resolve().parents[1] / "src" / "dialo_intel" / "static"


def analysis(**changes) -> Analysis:
    return Analysis.model_validate({**SAMPLE, **SECTIONS, **changes})


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def notes_page(world, **changes) -> str:
    world.service.store.save(stored(**{**SECTIONS, **changes}))
    return unescape(world.client(ADMIN).get("/meetings/6").text)


def notes_panel(page: str) -> str:
    return page.split('data-panel="notes"', 1)[1].split('data-panel="transcript"', 1)[0]


# ---- action types in plain words ---------------------------------------------------------------------------
def test_every_action_type_has_plain_words_and_unknown_ones_are_made_readable():
    labels = {token: action_label(token) for token in ACTION_TYPES}
    assert labels["SHARE_DOCUMENT"] == "Share a document" and labels["SEND_EMAIL"] == "Send an email"
    assert labels["UPDATE_CRM"] == "Update the CRM" and labels["MISCELLANEOUS"] == "Other"
    assert all(label and "_" not in label and not label.isupper() for label in labels.values())
    assert len(set(labels.values())) == len(ACTION_TYPES)
    assert action_label("share document") == "Share a document" and action_label("send-email") == "Send an email"
    assert action_label("BOOK_LUNCH") == "Book lunch" and action_label("") == "Other" and action_label(None) == "Other"


def test_the_recap_email_shows_action_types_in_words_in_both_versions():
    email = recap_email(stored(**SECTIONS), "Asha", ("sam@example.test",), BRAND)
    for text in (unescape(email.html), email.text):
        assert "SHARE_DOCUMENT" not in text and "SET_UP_MEETING" not in text
        assert "Share a document" in text and "Set up a meeting" in text


def test_a_chip_label_in_any_email_goes_through_the_same_mapping():
    sections = [Section("Actions", chips=[("Send the pack", "SHARE_DOCUMENT")])]
    assert "Share a document" in layout("Hi", "", sections) and "SHARE_DOCUMENT" not in layout("Hi", "", sections)
    assert "[Share a document]" in plain("Hi", "", sections)


# ---- At a glance -------------------------------------------------------------------------------------------
def test_the_glance_is_built_from_fields_the_analysis_already_has():
    g = view.glance(analysis())
    assert g["outcome"] == "Demo next Tuesday" and g["lead_score"] == 100
    assert g["sentiment"] == {"label": "Positive", "score": 0}
    assert g["meddicc"] == {"filled": 2, "total": 7, "text": "2 of 7", "percent": 29}
    assert g["next_step"] == {"task": "Send proposal", "owner": "Atlas", "due": "Friday"}
    assert g["risk"] == {"flag": "budget not confirmed", "impact": "could slip to Q2"}


def test_the_outcome_falls_back_to_the_first_sentence_of_the_summary():
    g = view.glance(analysis(decisions=[], summary="Dana wants a pilot in January. The rest was small talk."))
    assert g["outcome"] == "Dana wants a pilot in January."
    long = view.glance(analysis(decisions=[], summary="word " * 80))
    assert len(long["outcome"]) <= 160 and long["outcome"].endswith("…")


def test_the_glance_skips_what_the_call_did_not_produce():
    g = view.glance(analysis(action_items=[], next_steps=["Book demo with VP Ops"], risk_flags=[],
                             meddicc={k: "not stated" if i else "" for i, k in enumerate(SAMPLE["meddicc"])}))
    assert g["next_step"] == {"task": "Book demo with VP Ops", "owner": "", "due": ""}
    assert g["risk"] is None and g["meddicc"]["filled"] == 0
    bare = view.glance(analysis(action_items=[], next_steps=[]))
    assert bare["next_step"] is None


def test_the_glance_prefers_a_risk_that_says_what_it_would_cost():
    flags = [{"flag": "slow legal", "quote": "legal takes a while"},
             {"flag": "budget frozen", "quote": "frozen until Q3", "impact": "deal slips a quarter"}]
    assert view.glance(analysis(risk_flags=flags))["risk"]["flag"] == "budget frozen"


# ---- recommended actions ------------------------------------------------------------------------------------
def test_only_actions_with_a_real_place_to_go_become_links():
    actions = analysis(recommended_actions=[
        {"action": "Email the recap", "type": "SEND_EMAIL"}, {"action": "Share the pack", "type": "SHARE_DOCUMENT"},
        {"action": "Log it", "type": "UPDATE_CRM"}, {"action": "Book a call", "type": "SET_UP_MEETING"},
        {"action": "Send pricing", "type": "SEND_PROPOSAL"}, {"action": "Whatever", "type": "dance"}])
    rows = view.recommended_actions(actions, 6, can_act=True)
    hrefs = {r["text"]: r["href"] for r in rows}
    assert hrefs["Email the recap"] == "/emails/customer/6" and hrefs["Log it"] == "#sec-hubspot"
    assert hrefs["Book a call"] == "/plan"
    assert hrefs["Share the pack"] == hrefs["Send pricing"] == hrefs["Whatever"] == ""
    assert [r["label"] for r in rows][:2] == ["Draft follow-up", "Share a document"]     # it opens the draft
    readonly = {r["text"]: r["href"] for r in view.recommended_actions(actions, 6, can_act=False)}
    assert readonly["Email the recap"] == "" and readonly["Log it"] == ""      # those pages are for people who can act


# ---- suggested questions ------------------------------------------------------------------------------------
def test_three_questions_come_from_risks_unanswered_questions_and_next_steps():
    questions = view.suggested_questions(analysis())
    assert len(questions) == 3 and len(set(questions)) == 3
    assert "budget not confirmed" in questions[0]
    assert "Does it work with Medicaid enrollment?" in questions[1] and "Dana" in questions[1]
    assert "Book demo with VP Ops" in questions[2]
    assert all(len(q) <= 300 for q in questions)


def test_there_are_always_three_even_from_a_thin_analysis():
    thin = analysis(risk_flags=[], questions_asked=[], next_steps=[], action_items=[])
    questions = view.suggested_questions(thin)
    assert len(questions) == 3 and len(set(questions)) == 3
    one = view.suggested_questions(analysis(questions_asked=[], next_steps=[]))
    assert "budget not confirmed" in one[0] and len(one) == 3


def test_seller_questions_are_not_treated_as_the_customers_open_questions():
    only_seller = [{"speaker": "Asha", "question": "Who signs off budget?", "by_seller": True}]
    assert not any("Who signs off budget?" in q for q in view.suggested_questions(analysis(questions_asked=only_seller)))


# ---- the page ----------------------------------------------------------------------------------------------
def test_the_notes_open_with_an_at_a_glance_strip(world):
    panel = notes_panel(notes_page(world))
    strip = panel.split('data-glance', 1)[1].split("</section>", 1)[0]
    for text in ("At a glance", "Demo next Tuesday", "Lead score", "100", "Sentiment", "Positive", "MEDDICC", "2 of 7",
                 "Next step", "Send proposal", "Atlas", "Friday", "Biggest risk", "budget not confirmed"):
        assert text in strip, text
    assert panel.index("data-glance") < panel.index("Summary")


def test_no_analysis_means_no_strip_index_or_suggestions(world):
    page = unescape(world.client(ADMIN).get("/meetings/6").text)
    assert "data-glance" not in page and "data-notes-index" not in page and "data-ask-fill" not in page
    assert "meeting-page.js" in page                      # the side column's behaviour still needs it


def test_the_section_index_links_to_every_section_and_the_first_two_are_open(world):
    panel = notes_panel(notes_page(world))
    nav = re.search(r'<nav[^>]*data-notes-index[^>]*>(.*?)</nav>', panel, re.S)
    assert nav and 'aria-label="Sections' in nav.group(0)
    targets = re.findall(r'href="#(sec-[a-z-]+)"', nav.group(1))
    sections = re.findall(r'<details class="card nsec"[^>]*id="(sec-[a-z-]+)"[^>]*>', panel)
    assert targets == sections and len(sections) >= 12 and len(set(sections)) == len(sections)
    opened = [bool(re.search(r"\sopen[\s>]", m.group(0))) for m in re.finditer(r'<details class="card nsec"[^>]*>', panel)]
    assert opened[:2] == [True, True] and not any(opened[2:])
    assert all(re.search(rf'<details class="card nsec"[^>]*id="{s}"[^>]*data-fold="{s[4:]}"', panel) for s in sections)


def test_the_notes_keep_all_their_content_inside_the_folds(world):
    panel = notes_panel(notes_page(world, risk_flags=[{"flag": "budget not confirmed", "quote": "budget is not decided",
                                                      "impact": "could slip to Q2"}]))
    for text in ("Acme Health wants faster provider credentialing.", "400 providers", "Send proposal", "Book demo with VP Ops",
                 "Northwind Health, 400 providers", "Re-attestation backlog of 6 weeks", "Contoso Cred",
                 "VP Ops decides after a pilot in January.", "budget is not decided", "asked about pricing",
                 "clear pain", "Budget", "Economic buyer", "payer type", "Next steps", "Hi Sam, ..."):
        assert text in panel, text
    assert 'id="sec-hubspot"' in panel and '<div id="hubspot">' in panel      # redirects after a sync still land on #hubspot


def test_recommended_actions_read_in_words_and_only_real_ones_are_links(world):
    page = notes_page(world)
    panel = notes_panel(page)
    assert "SHARE_DOCUMENT" not in page and "SET UP MEETING" not in page and "SET_UP_MEETING" not in page
    assert re.search(r'<a class="chip"[^>]*href="/emails/customer/6"[^>]*>[^<]*Draft follow-up', panel) or \
        "Draft follow-up" not in panel                    # the sample has no email action: see the next test
    page = notes_page(world, recommended_actions=[{"action": "Send the follow-up", "type": "SEND_EMAIL"},
                                                  {"action": "Send the security pack", "type": "SHARE_DOCUMENT"},
                                                  {"action": "Log the call", "type": "UPDATE_CRM"}])
    panel = notes_panel(page)
    assert re.search(r'<a class="chip"[^>]*href="/emails/customer/6"[^>]*>\s*Draft follow-up', panel)
    assert re.search(r'<a class="chip"[^>]*href="#sec-hubspot"[^>]*>\s*Update the CRM', panel)
    assert re.search(r'<span class="chip"[^>]*>\s*Share a document', panel)
    assert "<button" not in re.search(r'id="sec-recommended".*?</details>', panel, re.S).group(0)


def test_the_customer_draft_link_really_opens_that_meetings_draft(world):
    page = notes_page(world, recommended_actions=[{"action": "Send the follow-up", "type": "SEND_EMAIL"}])
    href = re.search(r'<a class="chip"[^>]*href="(/emails/customer/\d+)"', page).group(1)
    assert world.client(ADMIN).get(href).status_code == 200


def test_the_ask_tab_offers_three_questions_that_fill_the_box(world):
    page = notes_page(world)
    ask = page.split('data-panel="ask"', 1)[1]
    chips = re.findall(r'<button[^>]*class="chip"[^>]*data-ask-fill="([^"]+)"[^>]*type="button"|'
                       r'<button[^>]*type="button"[^>]*class="chip"[^>]*data-ask-fill="([^"]+)"', ask)
    texts = [a or b for a, b in chips]
    assert len(texts) == 3 and "budget not confirmed" in texts[0] and "Medicaid" in texts[1]
    assert ask.index("data-ask-fill") > ask.index('name="question"')       # under the box they fill


def test_question_text_is_escaped(world):
    page = world.client(ADMIN)
    world.service.store.save(stored(**{**SECTIONS, "risk_flags": [{"flag": '"><script>x</script>', "quote": "q"}]}))
    html = page.get("/meetings/6").text
    assert "<script>x</script>" not in html


def test_the_side_column_no_longer_has_a_scrollbar_of_its_own(world):
    html = unescape(world.client(ADMIN).get("/meetings/6").text)
    assert re.search(r'<aside class="meeting-aside"', html) and 'rel="stylesheet" href="/static/meeting-page.css?v=' in html
    css = (STATIC / "meeting-page.css").read_text(encoding="utf-8")
    rule = re.search(r"\.split > aside\.meeting-aside \{([^}]*)\}", css).group(1)
    assert "max-height:none" in rule and "overflow:visible" in rule and "position:static" in rule
    fits = re.search(r"\.split > aside\.meeting-aside\.fits \{([^}]*)\}", css).group(1)
    assert "position:sticky" in fits


def test_the_new_files_are_loaded_only_by_the_meeting_page(world):
    meeting = world.client(ADMIN).get("/meetings/6").text
    assert re.search(r'<script src="/static/meeting-page\.js\?v=[0-9a-f]{10}" defer></script>', meeting)
    base = (STATIC.parent / "templates" / "base.html").read_text(encoding="utf-8")
    assert "meeting-page" not in base
    assert "meeting-page" not in world.client(ADMIN).get("/home").text
    assert world.client(ADMIN).get("/static/meeting-page.js").status_code == 200
    assert world.client(ADMIN).get("/static/meeting-page.css").status_code == 200


def test_the_script_is_plain_and_remembers_folds_and_the_current_section():
    script = (STATIC / "meeting-page.js").read_text(encoding="utf-8")
    for needle in ("data-fold", "data-notes-index", "data-ask-fill", "localStorage", "requestAnimationFrame",
                   "aria-current", "meeting-aside", "toggle"):
        assert needle in script, needle
    assert "eval(" not in script and "innerHTML" not in script and "document.write" not in script
