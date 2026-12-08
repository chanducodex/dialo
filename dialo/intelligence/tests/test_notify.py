"""Emails: the post-meeting recap, the customer draft and the weekly summaries; composing, sending, the log."""
import json
from datetime import datetime, timedelta, timezone
from html import unescape

import httpx
import pytest

from dialo_intel.email_log import EmailLog
from dialo_intel.mailer import GraphMailer, MailConfig, MailError, MailUncertain, load_mail_config
from dialo_intel.models import Analysis, MeetingRef, StoredAnalysis
from dialo_intel.notify import Brand, customer_draft, leadership_weekly, manager_weekly, recap_email, rep_weekly
from tests.test_analyze import SAMPLE

NOW = datetime(2026, 12, 8, 9, 30, tzinfo=timezone.utc)
BRAND = Brand(base_url="http://dialo.localhost:3220")


def stored(meeting_id=6, owner=1, title="Acme renewal", days_ago=1, **changes):
    analysis = Analysis.model_validate({**SAMPLE, **changes})
    return StoredAnalysis(meeting=MeetingRef(platform="teams", native_id=str(meeting_id), title=title,
                                             meeting_id=meeting_id, owner_id=owner,
                                             started_at=NOW - timedelta(days=days_ago)),
                          transcript_source="whisper", analysis=analysis, analyzed_at=NOW - timedelta(days=days_ago))


# ---- composing -------------------------------------------------------------------------------------
def test_the_recap_has_the_notes_scores_and_a_link():
    email = recap_email(stored(), "Asha", ("asha@atlas.test",), BRAND)
    assert email.kind == "recap" and email.key == "recap:6" and email.to == ("asha@atlas.test",)
    assert "Acme renewal" in email.subject
    for part in ("Acme Health wants faster provider credentialing.", "Send proposal", "Friday", "100",
                 "Positive", "budget not confirmed", "Book demo with VP Ops",
                 "http://dialo.localhost:3220/meetings/6"):
        assert part in unescape(email.html), part
        assert part in email.text, part


def test_meeting_text_is_escaped_in_the_html():
    email = recap_email(stored(summary="<script>alert(1)</script> & co"), "Asha", ("a@atlas.test",), BRAND)
    assert "<script>" not in email.html and "&lt;script&gt;" in email.html


def test_a_logo_appears_only_when_configured():
    assert "<img" not in recap_email(stored(), "Asha", (), BRAND).html
    branded = Brand(base_url="http://x", logo_url="https://cdn.atlas.test/dialo.png")
    assert 'src="https://cdn.atlas.test/dialo.png"' in recap_email(stored(), "Asha", (), branded).html


def test_the_customer_draft_is_the_follow_up_email():
    draft = customer_draft(stored())
    assert draft.subject == "Next steps" and "Hi Sam" in draft.text and draft.to == ()


def test_the_rep_summary_counts_only_their_meetings():
    mine, theirs = stored(6, owner=1), stored(7, owner=2, title="Globex pricing")
    email = rep_weekly([mine, theirs], 1, "Asha", ("asha@atlas.test",), BRAND, NOW)
    text = email.text
    assert "Acme renewal" in text and "Globex pricing" not in text and "1 meeting" in text
    assert email.key.startswith("weekly:rep:1:2026-W50")


def test_the_manager_digest_has_a_row_per_rep_and_meetings_without_a_next_step():
    no_step = stored(7, owner=2, title="Globex pricing", next_steps=[])
    email = manager_weekly([stored(), no_step], {1: "Asha", 2: "Ben"}, ("boss@atlas.test",), BRAND, NOW)
    text = email.text
    assert "Asha" in text and "Ben" in text and "2 meetings" in text
    assert "No next step agreed" in text and "Globex pricing" in text


def test_the_leadership_digest_has_competitors_and_objections():
    rival = stored(8, title="Initech", risk_flags=[{"flag": "competitor mentioned", "quote": "we also use Rival"}],
                   custom_fields={"competitor": "Rival Corp"})
    email = leadership_weekly([stored(), rival], ("ceo@atlas.test",), BRAND, NOW)
    text = email.text
    assert "Rival Corp" in text and "budget not confirmed" in text and "PRIME" in text


def test_the_week_key_follows_the_clock_it_is_given():
    plus_ten = timezone(timedelta(hours=10))
    monday_morning = datetime(2026, 12, 7, 9, 0, tzinfo=plus_ten)            # Sunday 23:00 in UTC
    assert ":2026-W50" in rep_weekly([], 1, "Asha", (), BRAND, monday_morning).key
    assert ":2026-W49" in rep_weekly([], 1, "Asha", (), BRAND, monday_morning.astimezone(timezone.utc)).key


def test_old_meetings_are_left_out_of_the_week():
    email = rep_weekly([stored(days_ago=20)], 1, "Asha", (), BRAND, NOW)
    assert "0 meetings" in email.text


# ---- configuration ---------------------------------------------------------------------------------
TENANT = "11111111-2222-3333-4444-555555555555"


def test_config_comes_from_the_environment():
    config = load_mail_config({"DIALO_GRAPH_TENANT_ID": TENANT, "DIALO_GRAPH_CLIENT_ID": "app",
                               "DIALO_GRAPH_CLIENT_SECRET": "s3cret", "DIALO_MAIL_SENDER": "dialo@atlas.test"})
    assert config.configured and config.sender == "dialo@atlas.test"
    assert "s3cret" not in repr(config)


def test_config_can_be_read_from_an_env_file_with_another_apps_prefix(tmp_path):
    env = tmp_path / "creds.env"
    env.write_text(f"OTHERAPP_TENANT_ID={TENANT}\nOTHERAPP_CLIENT_ID=app\nOTHERAPP_CLIENT_SECRET=\"s3cret\"\n",
                   encoding="utf-8")
    unnamed = load_mail_config({"DIALO_GRAPH_ENV_FILE": str(env), "DIALO_MAIL_SENDER": "dialo@atlas.test"})
    assert not unnamed.configured                           # no prefix: another app's names are never guessed
    config = load_mail_config({"DIALO_GRAPH_ENV_FILE": str(env), "DIALO_MS_ENV_PREFIX": "OTHERAPP",
                               "DIALO_MAIL_SENDER": "dialo@atlas.test"})
    assert config.configured and config.client_id == "app" and config.client_secret == "s3cret"
    assert config.borrowed                                  # another app's credentials: the admin page warns


def test_dialos_own_credentials_win_and_borrowed_names_are_read_only_from_the_file(tmp_path):
    env = tmp_path / "creds.env"
    env.write_text(f"OTHERAPP_TENANT_ID={TENANT}\nOTHERAPP_CLIENT_ID=dlp\nOTHERAPP_CLIENT_SECRET=x\n",
                   encoding="utf-8")
    own = load_mail_config({"DIALO_GRAPH_ENV_FILE": str(env), "DIALO_MS_ENV_PREFIX": "OTHERAPP",
                            "DIALO_GRAPH_TENANT_ID": TENANT, "DIALO_GRAPH_CLIENT_ID": "dialo",
                            "DIALO_GRAPH_CLIENT_SECRET": "y", "DIALO_MAIL_SENDER": "dialo@atlas.test"})
    assert own.client_id == "dialo" and not own.borrowed
    from_env = load_mail_config({"OTHERAPP_TENANT_ID": TENANT, "OTHERAPP_CLIENT_ID": "dlp", "DIALO_MS_ENV_PREFIX":
                                 "OTHERAPP", "OTHERAPP_CLIENT_SECRET": "x", "DIALO_MAIL_SENDER": "dialo@atlas.test"})
    assert not from_env.configured


@pytest.mark.parametrize("env", [{}, {"DIALO_GRAPH_TENANT_ID": TENANT, "DIALO_GRAPH_CLIENT_ID": "a",
                                      "DIALO_GRAPH_CLIENT_SECRET": "s"},
                                 {"DIALO_GRAPH_TENANT_ID": "evil/../x", "DIALO_GRAPH_CLIENT_ID": "a",
                                  "DIALO_GRAPH_CLIENT_SECRET": "s", "DIALO_MAIL_SENDER": "d@atlas.test"}])
def test_missing_or_bad_settings_mean_preview_only(env):
    assert not load_mail_config(env).configured


def test_the_logo_must_be_https():
    assert load_mail_config({"DIALO_EMAIL_LOGO_URL": "http://x/logo.png"}).logo_url == ""


# ---- sending through Graph ---------------------------------------------------------------------------
CONFIG = MailConfig(tenant_id=TENANT, client_id="app", client_secret="s3cret", sender="dialo@atlas.test")


def graph(calls, status=202):
    def handler(request: httpx.Request):
        calls.append(request)
        if "oauth2" in request.url.path:
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        return httpx.Response(status, text="" if status < 300 else '{"error":{"code":"ErrorAccessDenied"}}')
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_mail_goes_out_through_graph_as_the_sender_mailbox():
    calls = []
    mailer = GraphMailer(CONFIG, client=graph(calls))
    email = recap_email(stored(), "Asha", (), BRAND)
    mailer.send(email, ["asha@atlas.test"])
    mailer.send(email, ["asha@atlas.test"])
    token, send = calls[0], calls[1]
    assert f"/{TENANT}/oauth2/v2.0/token" in token.url.path and b"client_credentials" in token.content
    assert send.url.path == "/v1.0/users/dialo@atlas.test/sendMail"
    body = json.loads(send.content)
    assert body["message"]["toRecipients"] == [{"emailAddress": {"address": "asha@atlas.test"}}]
    assert body["message"]["body"]["contentType"] == "HTML" and body["saveToSentItems"] is False
    assert send.headers["authorization"] == "Bearer tok"
    assert len([c for c in calls if "oauth2" in c.url.path]) == 1          # the token is reused


def test_a_timeout_after_handing_the_email_over_is_uncertain():
    def handler(request):
        if "oauth2" in request.url.path:
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        raise httpx.ReadTimeout("slow")
    mailer = GraphMailer(CONFIG, client=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(MailUncertain):
        mailer.send(recap_email(stored(), "Asha", (), BRAND), ["asha@atlas.test"])


def test_a_refused_send_is_an_error_without_the_secret():
    mailer = GraphMailer(CONFIG, client=graph([], status=403))
    with pytest.raises(MailError) as error:
        mailer.send(recap_email(stored(), "Asha", (), BRAND), ["asha@atlas.test"])
    assert "403" in str(error.value) and "s3cret" not in str(error.value)


@pytest.mark.parametrize("to", [[], ["not-an-email"], ["a@b.test"] * 51])
def test_bad_recipients_are_refused_before_calling_graph(to):
    calls = []
    with pytest.raises(MailError):
        GraphMailer(CONFIG, client=graph(calls)).send(recap_email(stored(), "Asha", (), BRAND), to)
    assert calls == []


def test_an_unconfigured_mailer_refuses():
    with pytest.raises(MailError):
        GraphMailer(MailConfig()).send(recap_email(stored(), "Asha", (), BRAND), ["a@atlas.test"])


# ---- the log, settings and preferences -----------------------------------------------------------------
def test_a_send_is_claimed_first_so_it_cant_go_twice(tmp_path):
    log = EmailLog(tmp_path / "e.db")
    assert log.reserve("recap:6", "recap", ["asha@atlas.test"], "Notes", "auto", NOW) is None
    assert log.reserve("recap:6", "recap", ["asha@atlas.test"], "Notes", "auto", NOW) == "sending"
    log.finish("recap:6", True, now=NOW)
    assert log.already_sent("recap:6") and log.reserve("recap:6", "recap", [], "Notes", "auto", NOW) == "sent"
    assert log.entries()[0]["ok"] is True
    assert [e["key"] for e in log.entries(email="asha@atlas.test")] == ["recap:6"]
    assert log.entries(email="ben@atlas.test") == []


def test_failures_back_off_then_give_up(tmp_path):
    log = EmailLog(tmp_path / "e.db")
    at = NOW
    for wait in (timedelta(minutes=5), timedelta(minutes=30), timedelta(hours=2)):
        assert log.reserve("recap:6", "recap", ["a@atlas.test"], "Notes", "auto", at) is None
        log.finish("recap:6", False, "403", now=at)
        assert log.reserve("recap:6", "recap", ["a@atlas.test"], "Notes", "auto", at + wait / 2) == "waiting"
        at = at + wait
    assert log.reserve("recap:6", "recap", ["a@atlas.test"], "Notes", "auto", at) is None
    log.finish("recap:6", False, "403", now=at)
    assert log.send_state("recap:6")["status"] == "gave_up"
    assert log.reserve("recap:6", "recap", [], "Notes", "auto", at + timedelta(days=1)) == "gave up"
    assert log.reserve("recap:6", "recap", [], "Notes", "admin", at, manual=True) is None


def test_an_unknown_outcome_waits_for_an_admin(tmp_path):
    log = EmailLog(tmp_path / "e.db")
    log.reserve("recap:6", "recap", ["a@atlas.test"], "Notes", "auto", NOW)
    log.finish("recap:6", False, "timed out", now=NOW, uncertain=True)
    later = NOW + timedelta(hours=1)
    assert log.reserve("recap:6", "recap", [], "Notes", "auto", later) == "sending"
    assert [u["key"] for u in log.unsettled(later)] == ["recap:6"]
    assert log.reserve("recap:6", "recap", ["a@atlas.test"], "Notes", "admin", later, manual=True) is None


def test_one_automatic_sender_at_a_time(tmp_path):
    log = EmailLog(tmp_path / "e.db")
    lease = timedelta(minutes=5)
    assert log.acquire_lease("a", lease, NOW) and log.acquire_lease("a", lease, NOW)
    assert not log.acquire_lease("b", lease, NOW)
    assert log.acquire_lease("b", lease, NOW + timedelta(minutes=6))        # a stopped renewing
    log.release_lease("b")
    assert log.acquire_lease("a", lease, NOW + timedelta(minutes=6))


def test_settings_and_preferences_default_safely(tmp_path):
    log = EmailLog(tmp_path / "e.db")
    assert log.settings() == {"auto_recaps": False, "recap_audience": "rep", "auto_weekly": False,
                              "auto_prep": False, "prep_hours": 24, "prep_half_hour": False}
    log.save_settings(auto_recaps=True, recap_audience="attendees", auto_weekly=False)
    assert log.settings()["recap_audience"] == "attendees"
    assert log.preferences(3) == {"recaps": True, "weekly": True, "prep": True}
    log.save_preferences(3, recaps=False, weekly=True)
    assert log.preferences(3)["recaps"] is False
