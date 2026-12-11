"""Each person's own time zone: saved from their browser (or chosen on Profile), and used for their routines, their
weekly emails, recap times and what counts as today or overdue. Clocks are frozen; DST changes are crossed."""
from datetime import date, datetime, timedelta, timezone
from html import unescape
from zoneinfo import available_timezones

import pytest

from dialo_intel.digest import group_actions
from dialo_intel.email_log import EmailLog
from dialo_intel.email_worker import EmailWorker
from dialo_intel.models import ActionItem, Analysis, MeetingRef, StoredAnalysis
from dialo_intel.notify import Brand, recap_email
from dialo_intel.routines import RoutineRunner, next_run
from dialo_intel.routines_store import RoutineStore, Spec
from dialo_intel.user_tz import TZ_COOKIE, person_zone, zone_named
from dialo_intel.web_meetings import MeetingAccess
from tests.fakes import ORIGIN, World
from tests.test_analyze import SAMPLE
from tests.test_notify_web import FakeMailer

needs_zones = pytest.mark.skipif(not available_timezones(), reason="no time zone database on this machine")
ADMIN, ASHA, BEN = "admin@example.test", "asha@example.test", "ben@example.test"
KOLKATA, NEW_YORK = "Asia/Kolkata", "America/New_York"
IST = timezone(timedelta(hours=5, minutes=30))


def spec(**changes) -> Spec:
    base = dict(name="Follow-ups", question="What do I owe?", scope="mine", account="", cadence="daily", weekday=0,
                at="08:30", email=False)
    return Spec(**{**base, **changes})


def utc(*parts) -> datetime:
    return datetime(*parts, tzinfo=timezone.utc)


@pytest.fixture
def world(tmp_path):
    made = World(tmp_path)
    for email in (ADMIN, ASHA, BEN):
        made.sign_in(email)
    return made


def person(world, email):
    return world.accounts.users.by_email(email)


# ---- the saved zone ---------------------------------------------------------------------------------------
def test_a_zone_is_saved_on_the_account(world):
    asha = person(world, ASHA)
    assert asha.time_zone == "" and not asha.time_zone_chosen
    world.accounts.users.set_time_zone(asha.id, "Asia/Kolkata", chosen=True)
    saved = person(world, ASHA)
    assert saved.time_zone == "Asia/Kolkata" and saved.time_zone_chosen


def test_a_late_browser_report_never_replaces_a_zone_chosen_on_profile(world):
    asha = person(world, ASHA)                                    # a page request that loaded Asha before she chose
    world.accounts.users.set_time_zone(asha.id, KOLKATA, chosen=True)
    world.accounts.users.remember_browser_zone(asha.id, NEW_YORK)
    saved = person(world, ASHA)
    assert saved.time_zone == KOLKATA and saved.time_zone_chosen
    world.accounts.users.set_time_zone(asha.id, KOLKATA, chosen=False)
    world.accounts.users.remember_browser_zone(asha.id, NEW_YORK)
    assert person(world, ASHA).time_zone == NEW_YORK and not person(world, ASHA).time_zone_chosen


def test_without_a_saved_zone_the_fallback_is_used(world):
    assert person_zone(person(world, ASHA), IST) is IST


@needs_zones
def test_the_browser_zone_is_remembered_until_the_person_chooses_one(world):
    browser = world.client(ASHA)
    browser.cookies.set(TZ_COOKIE, NEW_YORK)
    browser.get("/home")
    assert person(world, ASHA).time_zone == NEW_YORK and not person(world, ASHA).time_zone_chosen
    browser.post("/profile/time-zone", data={"zone": KOLKATA}, headers=ORIGIN)
    browser.get("/home")                                                  # the browser still says New York
    assert person(world, ASHA).time_zone == KOLKATA and person(world, ASHA).time_zone_chosen
    browser.cookies.set(TZ_COOKIE, "Mars/Base")
    assert str(person_zone(person(world, ASHA))) == KOLKATA


@needs_zones
def test_profile_offers_the_zone_and_refuses_a_made_up_one(world):
    browser = world.client(BEN)
    page = browser.get("/profile").text
    assert 'action="/profile/time-zone"' in page and "/static/time-zone.js" in page
    refused = browser.post("/profile/time-zone", data={"zone": "Mars/Base"}, headers=ORIGIN)
    assert "isn't a time zone" in unescape(refused.text) and person(world, BEN).time_zone == ""
    browser.post("/profile/time-zone", data={"zone": NEW_YORK}, headers=ORIGIN)
    browser.post("/profile/time-zone", data={"zone": "", "automatic": "on"}, headers=ORIGIN)
    assert not person(world, BEN).time_zone_chosen


def test_profile_says_so_when_the_server_has_no_time_zone_list(world, monkeypatch):
    monkeypatch.setattr("dialo_intel.web_time_zone.zones_known", lambda: False)
    refused = world.client(BEN).post("/profile/time-zone", data={"zone": NEW_YORK}, headers=ORIGIN)
    assert "no list of time zones" in unescape(refused.text) and person(world, BEN).time_zone == ""


@needs_zones
def test_a_chosen_zone_wins_over_the_browser_on_pages(world):
    browser = world.client(ASHA)
    browser.post("/profile/time-zone", data={"zone": KOLKATA}, headers=ORIGIN)
    browser.cookies.set(TZ_COOKIE, NEW_YORK)
    page = browser.get("/routines").text
    assert "Asia/Kolkata" in page and "this computer's local time" not in page


# ---- routines --------------------------------------------------------------------------------------------
def test_routines_run_at_the_owners_wall_clock_time_with_a_fixed_offset():
    assert next_run(spec(), utc(2026, 12, 7, 2, 0), IST) == utc(2026, 12, 7, 3, 0)          # 08:30 in India
    assert next_run(spec(), utc(2026, 12, 7, 3, 0), IST) == utc(2026, 12, 8, 3, 0)


@needs_zones
def test_a_new_york_routine_keeps_0830_local_across_the_dst_change():
    zone = zone_named(NEW_YORK)
    before = next_run(spec(), utc(2026, 3, 7, 12, 0), zone)                 # Saturday, still EST
    assert before == utc(2026, 3, 7, 13, 30)
    after = next_run(spec(), before, zone)                                  # Sunday 8 March: EDT starts at 02:00
    assert after == utc(2026, 3, 8, 12, 30) and after.astimezone(zone).strftime("%H:%M") == "08:30"
    weekly = next_run(spec(cadence="weekly", weekday=0), utc(2026, 3, 6, 0, 0), zone)
    assert weekly == utc(2026, 3, 9, 12, 30)                                # Monday 08:30 EDT


@needs_zones
def test_the_runner_schedules_each_routine_in_its_owners_zone(world, tmp_path):
    world.accounts.users.set_time_zone(person(world, ASHA).id, KOLKATA, chosen=True)
    runner = RoutineRunner(world.service, world.accounts, world.settings, RoutineStore(tmp_path / "r.db"),
                           MeetingAccess(world.service, world.accounts))
    world.service.ask_llm = type("Llm", (), {"complete_json": lambda self, **k: {"answer": "None.", "citations": []}})()
    routine = runner.store.add(person(world, ASHA).id, spec(), "2026-12-07T01:00:00+00:00")
    assert runner.run_due(utc(2026, 12, 7, 3, 0)) == 1
    moved = runner.store.routine(person(world, ASHA).id, routine.id)
    assert moved.next_run_at == utc(2026, 12, 8, 3, 0).isoformat()          # 08:30 the next day in India


@needs_zones
def test_a_new_routine_from_the_page_uses_the_persons_zone(world):
    browser = world.client(ASHA)
    browser.post("/profile/time-zone", data={"zone": KOLKATA}, headers=ORIGIN)
    browser.post("/routines", headers=ORIGIN, data={"name": "Owed", "question": "What do I owe?", "scope": "mine",
                                                    "account": "", "cadence": "daily", "weekday": "0", "at": "08:30"})
    store = RoutineStore(world.settings.data_dir / "dialo.db")
    made = store.routines(person(world, ASHA).id)[0]
    assert made.next_run_at.endswith("+00:00")
    assert datetime.fromisoformat(made.next_run_at).astimezone(zone_named(KOLKATA)).strftime("%H:%M") == "08:30"


# ---- weekly emails ---------------------------------------------------------------------------------------
def weekly_worker(world, tmp_path, mailer):
    worker = EmailWorker(world.service, world.accounts, world.settings, EmailLog(tmp_path / "e.db"), mailer,
                         Brand("http://dialo.example.test"), local_tz=timezone.utc)
    worker.log.save_settings(auto_recaps=False, recap_audience="rep", auto_weekly=True)
    for email in (ADMIN, BEN):                                              # only Asha wants the weekly email
        worker.log.save_preferences(person(world, email).id, recaps=False, weekly=False)
    worker.log.save_preferences(person(world, ASHA).id, recaps=False, weekly=True)
    return worker


@needs_zones
def test_weekly_emails_go_at_nine_on_monday_in_each_recipients_zone_once_per_local_week(world, tmp_path):
    world.accounts.users.set_time_zone(person(world, ASHA).id, KOLKATA, chosen=False)
    mailer = FakeMailer()
    worker = weekly_worker(world, tmp_path, mailer)
    assert worker.run_once(utc(2026, 12, 7, 3, 15)) == 0                   # Monday 08:45 in India
    assert worker.run_once(utc(2026, 12, 7, 3, 45)) == 1                   # Monday 09:15 in India
    assert mailer.sent[0][0].key.endswith("2026-W50") and mailer.sent[0][1] == [ASHA]
    assert worker.run_once(utc(2026, 12, 7, 20, 0)) == 0                   # still that week
    assert worker.run_once(utc(2026, 12, 14, 3, 45)) == 1                  # the next local week


@needs_zones
def test_a_new_york_reader_gets_theirs_after_nine_new_york_time(world, tmp_path):
    world.accounts.users.set_time_zone(person(world, ASHA).id, NEW_YORK, chosen=True)
    mailer = FakeMailer()
    worker = weekly_worker(world, tmp_path, mailer)
    assert worker.run_once(utc(2026, 12, 7, 9, 30)) == 0                   # Monday 04:30 in New York
    assert worker.run_once(utc(2026, 12, 7, 14, 5)) == 1                   # Monday 09:05 EST
    assert worker.run_once(utc(2026, 12, 8, 2, 0)) == 0                    # Monday night there, same week


@needs_zones
def test_the_weekly_email_follows_new_york_across_the_dst_change(world, tmp_path):
    world.accounts.users.set_time_zone(person(world, ASHA).id, NEW_YORK, chosen=True)
    mailer = FakeMailer()
    worker = weekly_worker(world, tmp_path, mailer)
    assert worker.run_once(utc(2026, 3, 2, 13, 30)) == 0                   # Monday 2 March 08:30 EST
    assert worker.run_once(utc(2026, 3, 2, 14, 5)) == 1                    # 09:05 EST
    assert worker.run_once(utc(2026, 3, 9, 12, 30)) == 0                   # Monday 9 March 08:30 EDT
    assert worker.run_once(utc(2026, 3, 9, 13, 5)) == 1                    # 09:05 EDT: an hour earlier in UTC
    assert [sent[0].key[-8:] for sent in mailer.sent] == ["2026-W10", "2026-W11"]


def test_without_a_saved_zone_the_workers_zone_decides(world, tmp_path):
    mailer = FakeMailer()
    worker = weekly_worker(world, tmp_path, mailer)
    worker.local_tz = IST
    assert worker.run_once(utc(2026, 12, 7, 3, 15)) == 0
    assert worker.run_once(utc(2026, 12, 7, 3, 45)) == 1


# ---- recap times and what counts as overdue --------------------------------------------------------------
def stored_meeting(started: datetime, due: str = "today") -> StoredAnalysis:
    analysis = Analysis.model_validate({**SAMPLE, "action_items": [
        {"owner": "Asha", "task": "Send the pricing", "due": due, "quote": "I'll send it today"}]})
    return StoredAnalysis(meeting=MeetingRef(platform="teams", native_id="1", meeting_id=6, owner_id=1,
                                             title="Fabrikam pricing", started_at=started),
                          transcript_source="whisper", analysis=analysis, analyzed_at=started)


def test_recap_dates_are_in_the_recipients_zone():
    late = stored_meeting(utc(2026, 12, 8, 20, 0))                          # 9 Dec, 01:30 in India
    email = recap_email(late, "Asha", ("asha@example.test",), Brand("http://x"), zone=IST)
    assert "Dec 09, 2026" in email.subject and "09 Dec, 2026" in email.text
    assert "Dec 08, 2026" in recap_email(late, "Asha", (), Brand("http://x")).subject


def test_due_today_becomes_overdue_at_local_midnight():
    meeting = stored_meeting(utc(2026, 12, 8, 20, 0))                       # said on 9 Dec in India
    items = [(meeting, meeting.analysis.action_items[0])]
    before = group_actions(items, "Asha", utc(2026, 12, 9, 18, 25).astimezone(IST).date(), zone=IST)
    after = group_actions(items, "Asha", utc(2026, 12, 9, 18, 35).astimezone(IST).date(), zone=IST)
    assert before[0].rows[0].due_on == date(2026, 12, 9) and not before[0].rows[0].overdue
    assert after[0].rows[0].overdue


def test_the_digest_page_counts_overdue_in_the_readers_zone(world):
    now = datetime.now(timezone.utc)
    world.service.store.save(stored_meeting(now - timedelta(hours=1), due=f"{now - timedelta(days=3):%Y-%m-%d}"))
    page = world.client(ADMIN).get("/digest")
    assert page.status_code == 200 and "Send the pricing" in page.text and "1 overdue" in page.text
