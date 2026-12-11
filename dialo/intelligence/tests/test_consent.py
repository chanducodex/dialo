"""The recording notice and guests' opt-out: the admin's notice on the live meeting and in the prep email, the
disclosure email to outside guests (claimed once each), and the signed "Please don't record me" link."""
from datetime import datetime, timedelta, timezone
from html import unescape

import pytest

from dialo_intel import audit_log
from dialo_intel.consent import ConsentStore, Notice
from dialo_intel.email_log import EmailLog
from dialo_intel.email_worker import EmailWorker
from dialo_intel.notifications_store import NotificationStore
from dialo_intel.notify import Brand
from dialo_intel.policy_store import PolicyStore
from dialo_intel.recording_plan import OBJECTED, Policy
from dialo_intel.scheduler import RecordingPlanner
from tests.fakes import ORIGIN, ROW, World
from tests.test_notify_web import FakeMailer

ADMIN, SAM = "admin@example.test", "sam@example.test"
GUEST, COLLEAGUE = "dana@northwind.test", "ben@example.test"
NOTICE = Notice(text="We record calls to keep accurate notes. Tell us if you'd rather not be recorded.",
                say="Quick note: Dialo Notetaker is recording this call. Is that OK?", contact="privacy@example.test",
                disclose=True)
LINK = "https://teams.microsoft.com/l/meetup-join/abc"


def now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def planned(row_id, account, at, guests=(GUEST, COLLEAGUE), title="Northwind follow-up", **row):
    data = {"scheduled_at": at.isoformat(), "title": title, "calendar_managed": True, "auto_join": True,
            "attendees": [{"email": g} for g in guests]}
    return {"id": row_id, "user_id": account, "platform": "teams", "native_meeting_id": f"n{row_id}",
            "status": "scheduled", "start_time": None, "end_time": None, "constructed_meeting_url": LINK,
            "data": data, **row}


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, rows=[ROW])
    w.client(ADMIN)
    return w


def consent(world) -> ConsentStore:
    return ConsentStore.at(world.settings.data_dir)


def worker_for(world, tmp_path):
    mailer = FakeMailer()
    worker = EmailWorker(world.service, world.accounts, world.settings, EmailLog(tmp_path / "e.db"), mailer,
                         Brand("http://dialo.localhost:3220"))
    return worker, mailer


def disclosures(mailer):
    return [(email, to) for email, to in mailer.sent if email.kind == "disclosure"]


def opt_out_link(email) -> str:
    start = email.text.index("/optout/")
    return email.text[start:].split()[0].rstrip(").")


# ---- the admin's notice -----------------------------------------------------------------------------------------
def test_an_admin_saves_the_notice_and_a_bad_contact_is_refused(world):
    admin = world.client(ADMIN)
    bad = admin.post("/settings/recording-policy/notice", data={"notice": "x", "contact": "not an address"},
                     headers=ORIGIN)
    assert "email address" in unescape(bad.text) and consent(world).notice() == Notice()
    admin.post("/settings/recording-policy/notice", headers=ORIGIN,
               data={"notice": NOTICE.text, "say": NOTICE.say, "contact": NOTICE.contact, "disclose": "on"})
    assert consent(world).notice() == NOTICE
    assert world.accounts.users.search_audit(action="changed the recording notice")
    sam = world.client(SAM)
    assert sam.post("/settings/recording-policy/notice", data={"notice": "x"}, headers=ORIGIN,
                    follow_redirects=False).status_code == 403


def test_the_live_meeting_shows_the_notice_and_what_to_say_with_a_copy_button(world):
    world.operator_engine.rows = [dict(ROW, status="active", end_time=None)]
    admin = world.client(ADMIN)
    assert "Recording notice" not in admin.get("/meetings/6").text           # no notice saved: nothing shown
    consent(world).save_notice(NOTICE)
    page = unescape(admin.get("/meetings/6").text)
    assert NOTICE.say in page and NOTICE.text in page and 'data-copy="recording-notice"' in page
    world.operator_engine.rows = [ROW]                                        # finished: no banner
    assert NOTICE.say not in unescape(admin.get("/meetings/6").text)


def test_the_prep_email_for_an_external_meeting_carries_the_notice(world, tmp_path):
    consent(world).save_notice(NOTICE)
    worker, _mailer = worker_for(world, tmp_path)
    admin = world.accounts.users.by_email(ADMIN)
    email = worker.prep.email(admin, planned(30, 1, now() + timedelta(hours=20)), "24h")
    assert NOTICE.say in email.text and NOTICE.text in email.text and "Recording notice" in unescape(email.html)


# ---- the disclosure email -------------------------------------------------------------------------------------------
def test_disclosure_emails_are_off_until_an_admin_turns_them_on(world, tmp_path):
    world.operator_engine.rows = [ROW, planned(30, 1, now() + timedelta(minutes=45))]
    consent(world).save_notice(Notice(text=NOTICE.text))
    worker, mailer = worker_for(world, tmp_path)
    worker.run_once(now())
    assert disclosures(mailer) == []


def test_each_outside_guest_gets_the_notice_once_before_the_call(world, tmp_path):
    world.operator_engine.rows = [ROW, planned(30, 1, now() + timedelta(minutes=45)),
                                  planned(31, 1, now() + timedelta(hours=5)),                 # not yet
                                  planned(32, 1, now() + timedelta(minutes=40), auto_join=False)]
    world.operator_engine.rows[3]["data"]["auto_join"] = False                                # not being recorded
    consent(world).save_notice(NOTICE)
    worker, mailer = worker_for(world, tmp_path)
    worker.run_once(now())
    sent = disclosures(mailer)
    assert [to for _e, to in sent] == [[GUEST]]                      # never a colleague, never twice
    email = sent[0][0]
    assert email.key.startswith("disclose:30:") and email.key.endswith(f":{GUEST}")
    assert NOTICE.text in email.text and "/optout/" in email.text and "Northwind follow-up" not in email.subject
    worker.run_once(now())
    worker.run_once(now() + timedelta(minutes=5))
    assert len(disclosures(mailer)) == 1


def test_a_guest_on_two_colleagues_copies_of_the_invite_gets_one_notice(world, tmp_path):
    at = now() + timedelta(minutes=45)
    world.client(SAM)
    sams = world.engine_of(SAM)
    world.operator_engine.rows = [ROW, planned(30, 1, at)]
    sams.rows = [planned(31, sams.account, at, native_meeting_id="n30")]         # both notetakers armed
    consent(world).save_notice(NOTICE)
    worker, mailer = worker_for(world, tmp_path)
    worker.run_once(now())
    worker.run_once(now() + timedelta(minutes=2))
    assert [to for _e, to in disclosures(mailer)] == [[GUEST]]


def test_a_meeting_the_policy_excludes_gets_no_disclosure(world, tmp_path):
    world.operator_engine.rows = [ROW, planned(30, 1, now() + timedelta(minutes=45), title="Legal review")]
    consent(world).save_notice(NOTICE)
    PolicyStore(world.settings.data_dir / "dialo.db").save(Policy(keywords=("legal",)))
    worker, mailer = worker_for(world, tmp_path)
    worker.run_once(now())
    assert disclosures(mailer) == []


def test_an_invite_with_too_many_outside_guests_gets_no_notice_emails_and_the_owner_is_told_once(world, tmp_path,
                                                                                                  caplog):
    import logging
    from dialo_intel.consent_email import MAX_GUESTS
    crowd = [f"guest{n}@outside{n}.test" for n in range(MAX_GUESTS + 1)]
    world.operator_engine.rows = [ROW, planned(30, 1, now() + timedelta(minutes=45), guests=crowd),
                                  planned(31, 1, now() + timedelta(minutes=50),          # one listed twice: still 25
                                          guests=[*crowd[:MAX_GUESTS], crowd[0]])]
    consent(world).save_notice(NOTICE)
    worker, mailer = worker_for(world, tmp_path)
    with caplog.at_level(logging.WARNING, logger="dialo.email"):
        worker.run_once(now())
        worker.run_once(now() + timedelta(minutes=2))
    sent = disclosures(mailer)
    assert len(sent) == MAX_GUESTS and {email.key.split(":")[1] for email, _to in sent} == {"31"}
    told = NotificationStore(world.settings.data_dir / "dialo.db").recent(world.accounts.users.by_email(ADMIN).id)
    assert len(told) == 1 and told[0].meeting_id == 30 and "start of the call" in told[0].text
    assert caplog.text.count("recording notices not emailed for meeting 30") == 1 and "outside0" not in caplog.text


# ---- the opt-out link ------------------------------------------------------------------------------------------------
def disclosed(world, tmp_path, at):
    consent(world).save_notice(NOTICE)
    world.operator_engine.rows = [ROW, planned(30, 1, at)]
    worker, mailer = worker_for(world, tmp_path)
    worker.run_once(min(now(), at - timedelta(minutes=30)))
    return opt_out_link(disclosures(mailer)[0][0])


def test_a_changed_link_is_refused(world, tmp_path):
    link = disclosed(world, tmp_path, now() + timedelta(minutes=45))
    guest = world.client()
    assert "Please don't record me" in guest.get(link).text
    number, signature = link.rsplit("/", 1)[1].split(".")
    for bad in (f"{int(number) + 1}.{signature}", f"{number}.{'0' * 32}", "junk", f"{number}"):
        page = guest.get(f"/optout/{bad}")
        assert page.status_code == 404 and "isn't valid" in unescape(page.text), bad
        assert guest.post(f"/optout/{bad}", headers=ORIGIN).status_code == 404
    assert consent(world).objections() == []


def test_an_objection_disarms_the_planned_meeting_and_not_recorded_says_why(world, tmp_path):
    at = now() - timedelta(hours=1)               # in the past for the list, still ahead of the planner's clock
    link = disclosed(world, tmp_path, at)
    done = world.client().post(link, headers=ORIGIN)
    assert done.status_code == 200 and "won't join" in unescape(done.text)
    row = next(r for r in world.operator_engine.rows if r["id"] == 30)
    assert row["data"]["auto_join"] is False and row["data"]["auto_join_user_set"] is True
    past = RecordingPlanner(world.accounts, world.planner.plans, world.settings, clock=lambda: at - timedelta(hours=1))
    past.run_once()
    assert world.planner.plans.decisions_for([(30, at)])[(30, at.isoformat())]["reason"] == OBJECTED
    assert OBJECTED in unescape(world.client(ADMIN).get("/").text)
    found = world.accounts.users.search_audit(action=audit_log.CONSENT_OBJECTION)
    assert len(found) == 1 and found[0]["meeting_id"] == 30 and found[0]["target"] == GUEST
    again = world.client().post(link, headers=ORIGIN)
    assert "already" in unescape(again.text) and len(consent(world).objections()) == 1


def test_an_objection_after_the_recording_is_flagged_to_the_owner_and_admins(world, tmp_path):
    link = disclosed(world, tmp_path, now() + timedelta(minutes=45))
    world.client(SAM)                                          # a member: not told
    world.operator_engine.rows = [ROW, {**planned(30, 1, now() - timedelta(minutes=30)), "status": "completed"}]
    done = unescape(world.client().post(link, headers=ORIGIN).text)
    assert "already recorded" in done.lower()
    bell = NotificationStore(world.settings.data_dir / "dialo.db")
    admin, sam = world.accounts.users.by_email(ADMIN), world.accounts.users.by_email(SAM)
    flagged = bell.recent(admin.id)
    assert len(flagged) == 1 and flagged[0].meeting_id == 30 and "asked not to be recorded" in flagged[0].text
    assert bell.recent(sam.id) == []
    assert consent(world).objections()[0].state == "recorded"


def test_the_guest_email_doesnt_send_the_guest_to_dialo_settings(world, tmp_path):
    world.operator_engine.rows = [ROW, planned(30, 1, now() + timedelta(minutes=45))]
    consent(world).save_notice(NOTICE)
    worker, mailer = worker_for(world, tmp_path)
    worker.run_once(now())
    email = disclosures(mailer)[0][0]
    for body in (email.text, unescape(email.html)):
        assert "Emails in Dialo" not in body and "invited to this call" in body


def test_the_opt_out_button_posts_with_the_pages_own_origin(world, tmp_path):
    """Browsers send "Origin: null" from a page that drops its referrer, and Dialo refuses that as cross-site; the
    app's same-origin referrer policy already keeps the link off other sites."""
    link = disclosed(world, tmp_path, now() + timedelta(minutes=45))
    page = world.client().get(link)
    assert page.headers["referrer-policy"] == "same-origin" and "no-referrer" not in page.text
    assert world.client().post(link, headers={"origin": "null"}).status_code == 403
    assert world.client().post(link, headers=ORIGIN).status_code == 200


def test_an_objection_while_the_engine_is_down_still_keeps_the_notetaker_out(world, tmp_path):
    link = disclosed(world, tmp_path, now() + timedelta(minutes=45))
    world.operator_engine.down = True
    done = unescape(world.client().post(link, headers=ORIGIN).text)
    assert "won't join" in done and consent(world).objections()[0].state == "planned"
    world.operator_engine.down = False
    world.planner.run_once()
    row = next(r for r in world.operator_engine.rows if r["id"] == 30)
    assert row["data"]["auto_join"] is False


def test_after_a_guest_objects_a_member_cant_send_the_notetaker_by_hand(world):
    sam, engine = world.client(SAM), world.engine_of(SAM)
    at = now() + timedelta(minutes=45)
    engine.rows = [planned(40, engine.account, at)]
    owner = world.accounts.users.by_email(SAM)
    store = consent(world)
    store.record_objection(store.disclose(row_id=40, owner_id=owner.id, platform="teams", native_id="n40", at=at,
                                          email=GUEST), "planned")
    refused = unescape(sam.post("/meetings/40/send-now", data={"override": "1"}, headers=ORIGIN).text)
    assert OBJECTED in refused and engine.sent == []
    pasted = unescape(sam.post("/join", data={"meeting_url": LINK, "language": "en", "override": "1"},
                               headers=ORIGIN).text)
    assert OBJECTED in pasted and engine.sent == []


MEET = "https://meet.google.com/abc-defg-hij"


def objected_on(world, email, row_id, at, native_id="abc-defg-hij"):
    """A guest's objection to the Meet call on `email`'s copy of the invite (row `row_id`)."""
    store, owner = consent(world), world.accounts.users.by_email(email)
    store.record_objection(store.disclose(row_id=row_id, owner_id=owner.id, platform="google_meet",
                                          native_id=native_id, at=at, email=GUEST), "planned")


def test_a_pasted_link_a_guest_objected_to_is_refused_when_it_isnt_on_the_senders_calendar(world):
    sam, engine = world.client(SAM), world.engine_of(SAM)
    engine.rows = []                                                  # only the admin's copy has the invite
    objected_on(world, ADMIN, 30, now() + timedelta(minutes=45))
    pasted = unescape(sam.post("/join", data={"meeting_url": MEET, "language": "en", "override": "1"},
                               headers=ORIGIN).text)
    assert OBJECTED in pasted and engine.sent == []


def test_an_objection_to_another_day_or_another_meeting_doesnt_stop_a_pasted_link(world):
    sam, engine = world.client(SAM), world.engine_of(SAM)
    engine.rows = []
    objected_on(world, ADMIN, 30, now() + timedelta(days=3))
    objected_on(world, ADMIN, 31, now() + timedelta(minutes=45), native_id="xyz-wxyz-xyz")
    sam.post("/join", data={"meeting_url": MEET, "language": "en"}, headers=ORIGIN)
    assert engine.sent == [(MEET, "Dialo Notetaker")]


def test_an_admin_may_send_a_pasted_link_a_guest_objected_to_and_the_override_is_on_record(world):
    world.client(SAM)
    objected_on(world, SAM, 41, now() + timedelta(minutes=45))       # not on the admin's own calendar
    admin = world.client(ADMIN)
    asked = unescape(admin.post("/join", data={"meeting_url": MEET, "language": "en"}, headers=ORIGIN).text)
    assert OBJECTED in asked and "Send anyway" in asked and world.operator_engine.sent == []
    admin.post("/join", data={"meeting_url": MEET, "language": "en", "override": "1", "anyway": "1"}, headers=ORIGIN)
    assert world.operator_engine.sent == [(MEET, "Dialo Notetaker")]
    found = world.accounts.users.search_audit(action="overrode the recording policy")
    assert len(found) == 1 and found[0]["meeting_id"] is None and found[0]["detail"] == "guest objection"


def test_a_guests_objection_also_holds_for_a_colleagues_copy_of_the_invite(world, tmp_path):
    at = now() + timedelta(minutes=45)
    link = disclosed(world, tmp_path, at)                            # the admin's copy, row 30
    world.client().post(link, headers=ORIGIN)
    sam, engine = world.client(SAM), world.engine_of(SAM)
    engine.rows = [planned(41, engine.account, at, native_meeting_id="n30")]
    refused = unescape(sam.post("/meetings/41/send-now", headers=ORIGIN).text)
    assert OBJECTED in refused and engine.sent == []


def test_an_admin_may_send_it_after_a_guest_objected_and_the_override_is_on_record(world, tmp_path):
    link = disclosed(world, tmp_path, now() + timedelta(minutes=45))
    world.client().post(link, headers=ORIGIN)
    admin = world.client(ADMIN)
    asked = unescape(admin.post("/meetings/30/send-now", headers=ORIGIN).text)
    assert OBJECTED in asked and "Send anyway" in asked and world.operator_engine.sent == []
    admin.post("/meetings/30/send-now", data={"override": "1", "anyway": "1"}, headers=ORIGIN)
    assert world.operator_engine.sent == [(LINK, "Dialo Notetaker")]
    found = world.accounts.users.search_audit(action="overrode the recording policy")
    assert len(found) == 1 and found[0]["meeting_id"] == 30 and found[0]["detail"] == "guest objection"


def test_opt_out_links_stay_out_of_the_server_logs(world, caplog):
    import logging
    secret = "0123456789abcdef0123456789abcdef"
    for name in ("uvicorn.access", "dialo.slow"):                # the access log, and slow requests
        with caplog.at_level(logging.INFO, logger=name):
            logging.getLogger(name).warning("%s", f"POST /optout/12.{secret} for 9s")
    assert secret not in caplog.text and caplog.text.count("/optout/") == 2


def test_opt_out_links_stay_out_of_every_app_log_line():
    import io
    import logging
    from dialo_intel.log_redact import install
    secret = "0123456789abcdef0123456789abcdef"
    stream = io.StringIO()
    handler, root = logging.StreamHandler(stream), logging.getLogger()
    root.addHandler(handler)
    access_filters = list(logging.getLogger("uvicorn.access").filters)
    handler_filters = {h: list(h.filters) for h in root.handlers}      # pytest's own capture handlers included
    try:
        install()
        logging.getLogger("dialo.anything").warning("opened %s", f"/optout/12.{secret}")
        logging.getLogger("dialo.other").warning(f"next=%2Foptout%2F12.{secret}")
    finally:
        root.removeHandler(handler)
        logging.getLogger("uvicorn.access").filters[:] = access_filters
        for each, filters in handler_filters.items():
            each.filters[:] = filters
    assert secret not in stream.getvalue() and "/optout/…" in stream.getvalue()


def test_an_opt_out_link_stays_out_of_the_log_when_the_database_is_busy(world, caplog, monkeypatch):
    import logging
    import sqlite3

    def locked(self, token):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(ConsentStore, "verify", locked)
    secret = "0123456789abcdef0123456789abcdef"
    with caplog.at_level(logging.WARNING, logger="dialo.web"):
        reply = world.client().get(f"/optout/12.{secret}")
    assert reply.status_code == 503 and "database busy" in caplog.text
    assert secret not in caplog.text and "/optout/…" in caplog.text


def test_the_opt_out_page_is_rate_limited(world, tmp_path, monkeypatch):
    from dialo_intel import web_consent
    from dialo_intel.login_limiter import LoginLimiter
    monkeypatch.setattr(web_consent, "VIEWS", LoginLimiter(attempts=3, window_s=600))
    link = disclosed(world, tmp_path, now() + timedelta(minutes=45))
    guest = world.client()
    assert [guest.get(link).status_code for _ in range(4)] == [200, 200, 200, 429]
