"""The recap and prep emails in the format sales teams know (Proshort's order), the new analysis sections,
and each rep's follow-up template. All names and companies here are fictional."""
from datetime import datetime, timedelta, timezone
from html import unescape

import pytest

from dialo_intel.account_prep import Prep
from dialo_intel.analyze import RECAP_GUIDE, analysis_schema, analyze_meeting
from dialo_intel.followup_store import FollowUpStore, StyleError, clean_style, style_prompt
from dialo_intel.models import Analysis, Line, MeetingRef, StoredAnalysis
from dialo_intel.notify import Brand, prep_email, recap_email
from dialo_intel.prep_emails import join_url, when_text
from tests.fakes import ORIGIN, ROW, World
from tests.test_analyze import SAMPLE, FakeLlm

BRAND = Brand(base_url="http://dialo.localhost:3220", support_email="help@atlas.test")
STARTED = datetime(2026, 10, 28, 15, 0, tzinfo=timezone.utc)
SECTIONS = {
    "recommended_actions": [{"action": "Book a technical deep-dive", "type": "set up meeting"},
                            {"action": "Send the security pack", "type": "SHARE_DOCUMENT"},
                            {"action": "Celebrate", "type": "dance"}],
    "prospect_info": ["Northwind Health, 400 providers", "Uses spreadsheets for credentialing"],
    "use_case": ["Automate CAQH re-attestation"],
    "competitors": [{"name": "Contoso Cred", "context": "evaluated last year, too slow"}],
    "customer_reactions": ["Liked the provider timeline"],
    "pain_points": ["Re-attestation backlog of 6 weeks"],
    "product_discussion": ["PRIME roster sync"],
    "questions_asked": [{"speaker": "Dana", "question": "Does it work with Medicaid enrollment?", "by_seller": False},
                        {"speaker": "Asha", "question": "Who signs off budget?", "by_seller": True}],
    "risk_flags": [{"flag": "budget not confirmed", "quote": "budget is not decided", "impact": "could slip to Q2"}],
    "decision_process_summary": "VP Ops decides after a pilot in January.",
}


def stored(**changes):
    analysis = Analysis.model_validate({**SAMPLE, **changes})
    return StoredAnalysis(meeting=MeetingRef(platform="teams", native_id="1", title="Northwind discovery",
                                             meeting_id=6, owner_id=1, started_at=STARTED,
                                             ended_at=STARTED + timedelta(minutes=45)),
                          transcript_source="whisper", analysis=analysis, analyzed_at=STARTED)


# ---- the analysis sections ---------------------------------------------------------------------------
def test_older_analyses_load_with_the_new_sections_empty():
    a = Analysis.model_validate(SAMPLE)
    assert a.recommended_actions == [] and a.questions_asked == [] and a.decision_process_summary == ""
    assert a.risk_flags[0].impact == ""


def test_the_new_sections_are_read_and_action_types_normalised():
    a = Analysis.model_validate({**SAMPLE, **SECTIONS})
    assert [r.type for r in a.recommended_actions] == ["SET_UP_MEETING", "SHARE_DOCUMENT", "MISCELLANEOUS"]
    assert a.competitors[0].name == "Contoso Cred" and a.questions_asked[1].by_seller is True
    assert a.risk_flags[0].impact == "could slip to Q2"


def test_long_lists_are_capped():
    a = Analysis.model_validate({**SAMPLE, "pain_points": [f"p{i}" for i in range(40)]})
    assert len(a.pain_points) == 10


def test_claude_is_asked_for_every_section():
    schema = analysis_schema()
    for name in ("recommended_actions", "prospect_info", "competitors", "questions_asked", "decision_process_summary"):
        assert name in schema["required"]
    assert "impact" in schema["properties"]["risk_flags"]["items"]["required"]
    assert "SEND_EMAIL" in schema["properties"]["recommended_actions"]["items"]["properties"]["type"]["enum"]
    assert '"default"' not in str(schema).replace("'", '"')
    llm = FakeLlm({**SAMPLE, **SECTIONS})
    analyze_meeting(MeetingRef(platform="teams", native_id="1"), [Line(speaker="A", text="hi")], "whisper", llm)
    assert RECAP_GUIDE.strip() in llm.calls[0]["prompt"]


# ---- the recap -----------------------------------------------------------------------------------------
def test_the_recap_follows_the_familiar_order_and_wording():
    email = recap_email(stored(**SECTIONS), "Asha", ("asha@atlas.test",), BRAND)
    assert email.subject == "Meeting Notes for Northwind discovery - Oct 28, 2026"
    assert email.from_name == "Asha via Dialo"
    html = unescape(email.html)
    order = ["✨ AI Summary: Northwind discovery", "28 Oct, 2026", "45 min", "View Recording and Summary",
             "Call Sentiment: Positive", "🤖 Recommended Action", "📅 Summary", "✅ Action Items", "👤 Prospect Info",
             "💼 Use Case", "⚠️ Competitors Mentioned", "💬 Customer Reactions", "💊 Pain Points",
             "🗣 Product Discussion", "❓ Questions Asked", "⛔ Risks Obstacles", "⚙ Decision Process",
             "View Recording & Summary", "Email preferences"]
    positions = [html.index(part) for part in order]
    assert positions == sorted(positions)
    for part in ("Set up a meeting", "Atlas - Send proposal - Friday", "Contoso Cred -> evaluated last year, too slow",
                 "Asha (seller): Who signs off budget?", "Dana: Does it work with Medicaid enrollment?",
                 "budget not confirmed - could slip to Q2", "VP Ops decides after a pilot in January.",
                 "http://dialo.localhost:3220/meetings/6", "mailto:help@atlas.test", "Lead score 100/100"):
        assert part in html, part
    assert "Contoso Cred -> evaluated last year, too slow" in email.text and "[Set up a meeting]" in email.text


def test_sections_an_older_analysis_lacks_are_left_out():
    html = unescape(recap_email(stored(), "Asha", (), BRAND).html)
    assert "📅 Summary" in html and "💼 Use Case" not in html and "⚙ Decision Process" not in html


def test_the_sender_name_goes_to_graph():
    import json
    import httpx
    from dialo_intel.mailer import GraphMailer, MailConfig
    calls = []

    def handler(request):
        calls.append(request)
        if "oauth2" in request.url.path:
            return httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
        return httpx.Response(202)
    config = MailConfig(tenant_id="11111111-2222-3333-4444-555555555555", client_id="a", client_secret="s",
                        sender="dialo@atlas.test")
    GraphMailer(config, client=httpx.Client(transport=httpx.MockTransport(handler))).send(
        recap_email(stored(), "Asha", (), BRAND), ["asha@atlas.test"])
    sender = json.loads(calls[1].content)["message"]["from"]["emailAddress"]
    assert sender == {"address": "dialo@atlas.test", "name": "Asha via Dialo"}


# ---- before a meeting -------------------------------------------------------------------------------------
def brief(**changes):
    base = dict(title="Northwind follow-up", when=STARTED, guests=(), account=None, gaps=(), agenda=(
        "Introductions, and what they want from today",))
    return Prep(**{**base, **changes})


def test_the_prep_email_matches_the_familiar_format_and_is_never_empty():
    email = prep_email(brief(), 9, "28 Oct, 2026 · 3:00 PM UTC", "https://teams.microsoft.com/l/meetup-join/x",
                       ("asha@atlas.test",), BRAND, key="prep:9:x:24h")
    assert email.subject == "Your Upcoming Meeting : 📅 Northwind follow-up" and email.kind == "prep"
    html = unescape(email.html)
    order = ["✨ Pre-meeting Notes by Dialo", "Northwind follow-up", "28 Oct, 2026 · 3:00 PM UTC", "Join Meeting",
             "📌 First meeting", "🗒 Suggested agenda", "Open in Dialo"]
    positions = [html.index(part) for part in order]
    assert positions == sorted(positions)
    assert "https://teams.microsoft.com/l/meetup-join/x" in html and "/accounts/prep/9" in html


def test_an_internal_meeting_says_so():
    email = prep_email(brief(internal=True), 9, "now", "", (), BRAND, key="k")
    assert "internal meeting" in email.text.lower() and "Join Meeting" not in email.html


@pytest.mark.parametrize("hours, text", [(0, "28 Oct, 2026 · 3:00 PM UTC"), (5.5, "28 Oct, 2026 · 8:30 PM UTC+05:30")])
def test_the_meeting_time_reads_like_the_invite(hours, text):
    assert when_text(STARTED, timezone(timedelta(hours=hours))) == text


def test_only_https_join_links_are_used():
    assert join_url({"constructed_meeting_url": "https://meet.google.com/abc"}) == "https://meet.google.com/abc"
    assert join_url({"data": {"constructed_meeting_url": "javascript:alert(1)"}}) == ""


# ---- follow-up templates -----------------------------------------------------------------------------------
def test_a_template_is_cleaned_and_becomes_instructions(tmp_path):
    style = clean_style({"tone": "formal", "greeting": "Dear {first name},", "sign_off": "Kind regards,\nAsha",
                         "next_steps": "on", "calendar_url": "https://outlook.office.com/bookwithme/asha", "extra": ""})
    store = FollowUpStore(tmp_path / "f.db")
    store.save(5, style)
    text = style_prompt(store.get(5))
    assert "Formal" in text and "Dear {first name}," in text and "Kind regards,\nAsha" in text
    assert "https://outlook.office.com/bookwithme/asha" in text and "next steps" in text
    assert store.get(6) is None and style_prompt(None) == ""


@pytest.mark.parametrize("change, words", [({"tone": "shouty"}, "tone"),
                                           ({"calendar_url": "http://x.test/book"}, "https"),
                                           ({"calendar_url": "javascript:alert(1)"}, "https"),
                                           ({"sign_off": "x" * 301}, "sign-off"),
                                           ({"extra": "x" * 501}, "instructions")])
def test_bad_templates_are_refused(change, words):
    with pytest.raises(StyleError) as error:
        clean_style({"tone": "warm", **change})
    assert words in str(error.value)


def test_the_reps_template_reaches_their_meetings_analysis(tmp_path):
    world = World(tmp_path)
    browser = world.client("asha@atlas.test")
    saved = browser.post("/emails/style", data={"tone": "brief", "sign_off": "Cheers, Asha", "next_steps": "on"},
                         headers=ORIGIN)
    assert "Saved" in saved.text
    world.service.analyze(world.operator_engine, 6)
    assert "Cheers, Asha" in world.service.llm.calls[-1]["prompt"]
    assert "Cheers, Asha" in unescape(browser.get("/emails").text)
    browser.post("/emails/style", data={"action": "clear"}, headers=ORIGIN)
    assert world.service.follow_up_style(1) == ""


# ---- the pages ---------------------------------------------------------------------------------------------
def test_the_meeting_page_shows_the_new_sections(tmp_path):
    world = World(tmp_path)
    world.service.store.save(stored(**SECTIONS))
    page = unescape(world.client("asha@atlas.test").get("/meetings/6").text)
    for part in ("Recommended actions", "Set up a meeting", "Prospect info", "Contoso Cred", "(seller)",
                 "could slip to Q2", "VP Ops decides after a pilot in January."):
        assert part in page, part


def planned(row_id, at, guests=("dana@northwind.test",)):
    return {"id": row_id, "user_id": 1, "platform": "teams", "native_meeting_id": "777", "status": "scheduled",
            "start_time": None, "end_time": None, "constructed_meeting_url": "https://teams.microsoft.com/l/x",
            "data": {"scheduled_at": at.isoformat(), "title": "Northwind follow-up", "calendar_managed": True,
                     "attendees": [{"email": g} for g in guests]}}


def test_prep_notes_preview_for_your_own_upcoming_external_meetings(tmp_path):
    world = World(tmp_path)
    soon = datetime.now(timezone.utc) + timedelta(hours=20)
    world.operator_engine.rows = [ROW, planned(30, soon), planned(31, soon, guests=("ben@example.test",))]
    browser = world.client("asha@example.test")
    listing = unescape(browser.get("/emails").text)
    assert "/emails/prep/30" in listing and "/emails/prep/31" not in listing      # internal meetings aren't listed
    preview = unescape(browser.get("/emails/prep/30").text)
    assert "Pre-meeting Notes by Dialo" in preview and "Join Meeting" in preview and "First meeting" in preview
    assert browser.get("/emails/prep/6").status_code == 404                       # not upcoming
    assert browser.get("/emails/prep/999").status_code == 404                     # not yours


# ---- sending the prep notes ----------------------------------------------------------------------------------
def prep_worker(tmp_path, rows, **settings):
    from dialo_intel.email_log import EmailLog
    from dialo_intel.email_worker import EmailWorker
    from tests.test_notify_web import FakeMailer
    world = World(tmp_path)
    world.sign_in("asha@example.test")
    world.operator_engine.rows = rows
    mailer = FakeMailer()
    worker = EmailWorker(world.service, world.accounts, world.settings, EmailLog(tmp_path / "e.db"), mailer,
                         BRAND)
    worker.log.save_settings(auto_recaps=False, recap_audience="rep", auto_weekly=False, auto_prep=True,
                             **settings)
    return world, worker, mailer


def test_prep_notes_go_out_a_day_before_once(tmp_path):
    now = datetime.now(timezone.utc)
    world, worker, mailer = prep_worker(tmp_path, [planned(30, now + timedelta(hours=20)),
                                                   planned(31, now + timedelta(hours=20), ("ben@example.test",)),
                                                   planned(32, now + timedelta(hours=30))])
    assert worker.run_once(now) == 1
    email, to = mailer.sent[0]
    assert email.kind == "prep" and email.key.startswith("prep:30:") and email.key.endswith(":24h")
    assert to == ["asha@example.test"]
    assert worker.run_once(now) == 0


def test_the_last_half_hour_gets_its_own_reminder_when_chosen(tmp_path):
    now = datetime.now(timezone.utc)
    world, worker, mailer = prep_worker(tmp_path, [planned(30, now + timedelta(minutes=20))], prep_half_hour=True)
    assert worker.run_once(now) == 1 and mailer.sent[0][0].key.endswith(":30m")


def test_people_who_switched_prep_notes_off_dont_get_them(tmp_path):
    now = datetime.now(timezone.utc)
    world, worker, mailer = prep_worker(tmp_path, [planned(30, now + timedelta(hours=2))])
    worker.log.save_preferences(world.accounts.users.by_email("asha@example.test").id, recaps=True, weekly=True,
                                prep=False)
    assert worker.run_once(now) == 0
