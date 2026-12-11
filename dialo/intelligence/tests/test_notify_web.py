"""The Emails pages and automatic sending, with a fake mailer (no email ever leaves the test)."""
from datetime import datetime, timedelta, timezone
from html import unescape

import pytest
from fastapi.testclient import TestClient

from dialo_intel.email_log import EmailLog
from dialo_intel.email_worker import EmailWorker
from dialo_intel.mailer import MailConfig, MailError
from dialo_intel.models import Analysis, MeetingRef, StoredAnalysis
from dialo_intel.notify import Brand, recap_email
from dialo_intel import web_notify
from tests.fakes import ORIGIN, ROW, World
from tests.test_analyze import SAMPLE

ADMIN, SAM = "admin@example.test", "sam@example.test"
CONFIGURED = MailConfig(tenant_id="11111111-2222-3333-4444-555555555555", client_id="app", client_secret="s",
                        sender="dialo@example.test")


class FakeMailer:
    def __init__(self, fail=False, explode_on=None):
        self.config, self.sent, self.fail, self.explode_on = CONFIGURED, [], fail, explode_on

    def send(self, email, to):
        if self.fail:
            raise MailError("Microsoft Graph refused the email (403: ErrorAccessDenied).")
        if email.key == self.explode_on:
            raise RuntimeError("something unexpected")
        self.sent.append((email, list(to)))


def save(world, meeting_id, owner, title, when=None, analysed=None):
    when = when or datetime.now(timezone.utc)
    world.service.store.save(StoredAnalysis(
        meeting=MeetingRef(platform="teams", native_id=str(meeting_id), title=title, meeting_id=meeting_id,
                           owner_id=owner, started_at=when),
        transcript_source="whisper", analysis=Analysis.model_validate(SAMPLE), analyzed_at=analysed or when))


def make_world(tmp_path, monkeypatch=None, mailer=None, config=CONFIGURED):
    if mailer is not None:
        monkeypatch.setattr("dialo_intel.web_notify.load_mail_config", lambda: config)
        monkeypatch.setattr("dialo_intel.web_notify.make_mailer", lambda config: mailer)
    world = World(tmp_path)
    world.sign_in(ADMIN)
    world.sign_in(SAM)
    sam_account = world.accounts.users.by_email(SAM).engine_user_id
    save(world, 6, 1, "Acme renewal")
    save(world, 7, sam_account, "Globex pricing")
    return world


@pytest.fixture
def world(tmp_path):
    return make_world(tmp_path)


def test_members_see_and_preview_only_their_own_recaps(world):
    sam = world.client(SAM)
    page = unescape(sam.get("/emails").text)
    assert "Globex pricing" in page and "Acme renewal" not in page and "Preview only" in page
    assert "Leadership digest" not in page
    assert "Meeting Notes for Globex pricing" in unescape(sam.get("/emails/recap/7").text)
    assert sam.get("/emails/recap/6").status_code == 404
    assert sam.get("/emails/weekly/leadership").status_code == 404
    assert "Your week" in unescape(sam.get("/emails/weekly/rep").text)
    assert "Next steps" in sam.get("/emails/customer/7").text


def test_admins_see_everything_and_the_digests(world):
    admin = world.client(ADMIN)
    page = unescape(admin.get("/emails").text)
    assert "Acme renewal" in page and "Globex pricing" in page and "Automatic sending" in page
    assert "Your team's week" in unescape(admin.get("/emails/weekly/manager").text)
    assert "The week in sales" in unescape(admin.get("/emails/weekly/leadership").text)


def test_nothing_can_be_sent_until_email_is_set_up(world):
    admin = world.client(ADMIN)
    refused = admin.post("/emails/test", data={"kind": "recap", "ref": "6"}, headers=ORIGIN)
    assert "isn't set up" in unescape(refused.text)
    assert world.client(SAM).post("/emails/test", data={"kind": "recap", "ref": "7"}, headers=ORIGIN).status_code == 403


def test_a_test_goes_only_to_the_admin_and_is_logged(tmp_path, monkeypatch):
    mailer = FakeMailer()
    world = make_world(tmp_path, monkeypatch, mailer)
    admin = world.client(ADMIN)
    done = admin.post("/emails/test", data={"kind": "recap", "ref": "7"}, headers=ORIGIN, follow_redirects=False)
    assert "Test+sent" in done.headers["location"] and "example.test" not in done.headers["location"]
    assert [to for _, to in mailer.sent] == [[ADMIN]]
    assert "Sent" in admin.get("/emails").text
    log = EmailLog(tmp_path / "dialo.db")
    assert not log.already_sent("recap:7")            # a test doesn't count as the real recap


def test_only_admins_change_automatic_sending_and_everyone_sets_their_own_choices(world):
    admin = world.client(ADMIN)
    admin.post("/emails/settings", data={"auto_recaps": "on", "recap_audience": "attendees"}, headers=ORIGIN)
    log = EmailLog(world.settings.data_dir / "dialo.db")
    assert log.settings() == {"auto_recaps": True, "recap_audience": "attendees", "auto_weekly": False,
                              "auto_prep": False, "prep_hours": 24, "prep_half_hour": False}
    sam = world.client(SAM)
    assert sam.post("/emails/settings", data={"auto_recaps": ""}, headers=ORIGIN).status_code == 403
    sam.post("/emails/preferences", data={"weekly": "on"}, headers=ORIGIN)
    assert log.preferences(world.accounts.users.by_email(SAM).id) == {"recaps": False, "weekly": True, "prep": False}


# ---- automatic sending ---------------------------------------------------------------------------------
def worker_for(world, tmp_path, mailer):
    return EmailWorker(world.service, world.accounts, world.settings, EmailLog(tmp_path / "e.db"), mailer,
                       Brand("http://dialo.localhost:3220"))


def test_automatic_recaps_are_off_until_an_admin_turns_them_on(world, tmp_path):
    mailer = FakeMailer()
    worker = worker_for(world, tmp_path, mailer)
    assert worker.run_once() == 0 and mailer.sent == []


def test_recaps_go_to_the_rep_and_invited_colleagues_with_accounts_once(world, tmp_path):
    world.sign_in("dee@example.test")
    world.operator_engine.rows = [{**ROW, "data": {"attendees": [
        {"email": SAM}, {"email": "buyer@acme.test"}, {"email": "all-staff@example.test"},
        {"email": "dee@example.test", "partstat": "declined"}]}}]
    mailer = FakeMailer()
    worker = worker_for(world, tmp_path, mailer)
    worker.log.save_settings(auto_recaps=True, recap_audience="attendees", auto_weekly=False)
    assert worker.run_once() == 2
    to = {email.key: recipients for email, recipients in mailer.sent}
    assert to["recap:6"] == [ADMIN, SAM]                 # the customer is never emailed
    assert to["recap:7"] == [SAM]
    assert worker.run_once() == 0                       # never twice


def test_people_who_switched_recaps_off_dont_get_them(world, tmp_path):
    mailer = FakeMailer()
    worker = worker_for(world, tmp_path, mailer)
    worker.log.save_settings(auto_recaps=True, recap_audience="rep", auto_weekly=False)
    worker.log.save_preferences(world.accounts.users.by_email(SAM).id, recaps=False, weekly=True)
    worker.run_once()
    assert [email.key for email, _ in mailer.sent] == ["recap:6"]


def test_a_failed_send_is_logged_and_tried_again_next_time(world, tmp_path):
    worker = worker_for(world, tmp_path, FakeMailer(fail=True))
    worker.log.save_settings(auto_recaps=True, recap_audience="rep", auto_weekly=False)
    assert worker.run_once() == 0
    assert worker.log.entries()[0]["ok"] is False and "403" in worker.log.entries()[0]["error"]
    worker.mailer = FakeMailer()
    assert worker.run_once() == 0                             # backing off
    assert worker.run_once(datetime.now(timezone.utc) + timedelta(minutes=6)) == 2


def test_weekly_emails_go_out_on_monday_morning_local_time_once_per_person(world, tmp_path):
    mailer = FakeMailer()
    worker = EmailWorker(world.service, world.accounts, world.settings, EmailLog(tmp_path / "e.db"), mailer,
                         Brand("http://x"), local_tz=timezone(timedelta(hours=10)))
    worker.log.save_settings(auto_recaps=False, recap_audience="rep", auto_weekly=True)
    assert worker.run_once(datetime(2026, 12, 6, 22, 0, tzinfo=timezone.utc)) == 0      # Monday 08:00 there
    sent = worker.run_once(datetime(2026, 12, 6, 23, 30, tzinfo=timezone.utc))          # Monday 09:30 there
    kinds = sorted(email.kind for email, _ in mailer.sent)
    assert sent == 4 and kinds == ["leadership_weekly", "manager_weekly", "rep_weekly", "rep_weekly"]
    assert worker.run_once(datetime(2026, 12, 7, 0, 30, tzinfo=timezone.utc)) == 0      # a new UTC day, same week


def test_an_old_meeting_analysed_again_gets_no_recap(world, tmp_path):
    save(world, 9, 1, "Old call", when=datetime.now(timezone.utc) - timedelta(days=3),
         analysed=datetime.now(timezone.utc))
    mailer = FakeMailer()
    worker = worker_for(world, tmp_path, mailer)
    worker.log.save_settings(auto_recaps=True, recap_audience="rep", auto_weekly=False)
    worker.run_once()
    assert "recap:9" not in [email.key for email, _ in mailer.sent]


def test_a_send_cut_short_is_not_sent_again_by_itself(tmp_path, monkeypatch):
    mailer = FakeMailer()
    world = make_world(tmp_path, monkeypatch, mailer)
    worker = worker_for(world, tmp_path / "w", mailer)
    worker.log = EmailLog(tmp_path / "dialo.db")                              # the page's log
    worker.log.save_settings(auto_recaps=True, recap_audience="rep", auto_weekly=False)
    worker.log.reserve("recap:6", "recap", [ADMIN], "Notes", "automatic")    # a crash mid-send
    worker.run_once()
    assert [email.key for email, _ in mailer.sent] == ["recap:7"]
    later = datetime.now(timezone.utc) + timedelta(minutes=5)
    assert [u["key"] for u in worker.log.unsettled(later)] == ["recap:6"]
    admin = world.client(ADMIN)
    done = admin.post("/emails/retry", data={"key": "recap:6"}, headers=ORIGIN)
    assert "Sent again" in done.text and [e.key for e, _ in mailer.sent] == ["recap:7", "recap:6"]
    assert world.client(SAM).post("/emails/retry", data={"key": "recap:6"}, headers=ORIGIN).status_code == 403


def test_an_unexpected_error_doesnt_stop_the_pass(world, tmp_path):
    mailer = FakeMailer(explode_on="recap:6")
    worker = worker_for(world, tmp_path, mailer)
    worker.log.save_settings(auto_recaps=True, recap_audience="rep", auto_weekly=False)
    assert worker.run_once() == 1 and [e.key for e, _ in mailer.sent] == ["recap:7"]
    assert worker.log.send_state("recap:6")["status"] == "failed"


def test_one_bad_address_doesnt_stop_the_others(world, tmp_path):
    mailer = FakeMailer()
    worker = worker_for(world, tmp_path, mailer)
    email = recap_email(world.service.store.get(6), "Asha", (), Brand("http://x"))
    assert worker.send(email, [ADMIN, "not an address"], "test")[0]
    assert mailer.sent[0][1] == [ADMIN]
    assert any("not an address" in e["to"] for e in worker.log.entries())


def test_only_one_process_sends_at_a_time(world, tmp_path):
    first, second = FakeMailer(), FakeMailer()
    one, two = worker_for(world, tmp_path, first), worker_for(world, tmp_path, second)
    one.log.save_settings(auto_recaps=True, recap_audience="rep", auto_weekly=False)
    assert one.run_once() == 2 and two.run_once() == 0 and second.sent == []


def test_odd_digits_in_a_link_are_refused(world):
    admin = world.client(ADMIN)
    assert admin.get("/emails/recap/\u00b2").status_code == 404
    refused = admin.post("/emails/test", data={"kind": "recap", "ref": "\u00b2"}, headers=ORIGIN)
    assert "isn't set up" in unescape(refused.text) or "doesn't exist" in unescape(refused.text)


def test_borrowed_credentials_are_flagged_to_admins(tmp_path, monkeypatch):
    borrowed = MailConfig(tenant_id=CONFIGURED.tenant_id, client_id="dlp", client_secret="s",
                          sender="dialo@example.test", borrowed=True)
    world = make_world(tmp_path, monkeypatch, FakeMailer(), config=borrowed)
    assert "belong to another app" in world.client(ADMIN).get("/emails").text
    assert "belong to another app" not in world.client(SAM).get("/emails").text


def test_the_sender_runs_with_the_app_and_only_once_per_process(tmp_path, monkeypatch):
    world = make_world(tmp_path / "a", monkeypatch, FakeMailer())
    other = make_world(tmp_path / "b", monkeypatch, FakeMailer())
    assert not web_notify._RUNNING
    with TestClient(world.app):
        assert web_notify._RUNNING
        with TestClient(other.app):
            assert len(web_notify._RUNNING) == 1                       # the second app doesn't start one
        assert web_notify._RUNNING
    assert not web_notify._RUNNING


def test_the_emails_page_names_the_active_transport_and_never_prints_secrets(tmp_path, monkeypatch):
    from dialo_intel.gmail_mailer import GmailCredentials
    secrets = GmailCredentials("fake-refresh-token-9", "fake-client-id-9", "fake-client-secret-9")
    gmail = MailConfig(transport="gmail", gmail=secrets, sender="")
    world = make_world(tmp_path, monkeypatch, FakeMailer(), config=gmail)
    page = unescape(world.client(ADMIN).get("/emails").text)
    assert "Email is set up" in page and "through Gmail" in page and "the authorised Gmail mailbox" in page
    assert "Mail transport: Gmail" in page
    assert not any(value in page for value in ("fake-refresh-token-9", "fake-client-id-9", "fake-client-secret-9"))
    assert "Mail transport" not in unescape(world.client(SAM).get("/emails").text)


def test_the_emails_page_tells_admins_what_gmail_needs_when_it_is_not_set_up(tmp_path, monkeypatch):
    world = make_world(tmp_path / "a", monkeypatch, FakeMailer(), config=MailConfig(transport="gmail"))
    page = unescape(world.client(ADMIN).get("/emails").text)
    assert "Preview only" in page and "DIALO_GMAIL_TOKEN_FILE" in page and "Mail transport: Gmail" in page
    odd = make_world(tmp_path / "b", monkeypatch, FakeMailer(), config=MailConfig(transport="invalid"))
    assert "DIALO_MAIL_TRANSPORT" in unescape(odd.client(ADMIN).get("/emails").text)
