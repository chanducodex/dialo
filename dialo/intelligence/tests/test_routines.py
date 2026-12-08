"""Routines: schedules, one runner across processes, results, emails once, and owner-only pages."""
from datetime import datetime, timedelta, timezone
from html import unescape

import pytest

from dialo_intel.email_log import EmailLog
from dialo_intel.mailer import MailError
from dialo_intel.models import Analysis, MeetingRef, StoredAnalysis
from dialo_intel.routines import RoutineRunner, clean_spec, next_run, schedule_text
from dialo_intel.routines_store import RoutineStore, Spec
from dialo_intel.web_common import Pages, make_templates
from dialo_intel.web_meetings import MeetingAccess
from dialo_intel.web_routines import mail_delivery, routines_router
from tests.fakes import ORIGIN, World
from tests.test_analyze import SAMPLE

ADMIN, SAM = "admin@example.test", "sam@example.test"
LOCAL = datetime.now().astimezone().tzinfo


def spec(**changes) -> Spec:
    base = dict(name="Risks", question="Which deals are at risk?", scope="mine", account="", cadence="weekly",
                weekday=0, at="09:00", email=False)
    return Spec(**{**base, **changes})


class AnswerLlm:
    def __init__(self, fail=False):
        self.fail, self.calls = fail, []

    def complete_json(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError("timeout")
        return {"answer": "Acme is at risk.", "citations": [{"where": "meeting 1", "quote": "budget is not decided"}]}


def report(meeting_id=6, owner=1):
    return StoredAnalysis(meeting=MeetingRef(platform="teams", native_id="2908", meeting_id=meeting_id, owner_id=owner,
                                             title="Acme", started_at=datetime(2026, 12, 7, tzinfo=timezone.utc)),
                          transcript_source="whisper", analysis=Analysis.model_validate(SAMPLE),
                          analyzed_at=datetime(2026, 12, 7, 1, tzinfo=timezone.utc))


# ---- schedules ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("fields, problem", [
    ({"name": ""}, "name"), ({"question": " "}, "question"), ({"scope": "everyone"}, "reads"),
    ({"scope": "team"}, "managers"), ({"scope": "account", "account": "not a domain"}, "domain"),
    ({"cadence": "hourly"}, "daily or weekly"), ({"weekday": "7"}, "weekday"), ({"weekday": "²"}, "weekday"),
    ({"at": "25:00"}, "time"),
])
def test_bad_routines_say_what_to_fix(fields, problem):
    form = {"name": "Risks", "question": "q", "scope": "mine", "account": "", "cadence": "weekly", "weekday": "0",
            "at": "09:00", "email": False, "can_team": False, **fields}
    found = clean_spec(**form)
    assert isinstance(found, str) and problem in found.lower()


def test_a_good_routine_is_cleaned():
    found = clean_spec(" Acme  check ", "What changed?", "account", "", "daily", "3", "07:30", True, False)
    assert isinstance(found, str)                                    # an account routine needs its domain
    found = clean_spec(" Acme  check ", "What changed?", "account", "Acme.example", "daily", "3", "07:30", True, False)
    assert found == Spec("Acme check", "What changed?", "account", "acme.example", "daily", 3, "07:30", True)


def test_next_runs_are_strictly_later_in_local_time():
    monday_8 = datetime(2026, 12, 7, 8, 0, tzinfo=LOCAL)             # 7 Dec 2026 is a Monday
    assert next_run(spec(), monday_8).astimezone(LOCAL) == datetime(2026, 12, 7, 9, 0, tzinfo=LOCAL)
    assert next_run(spec(), monday_8.replace(hour=9)).astimezone(LOCAL) == datetime(2026, 12, 14, 9, 0, tzinfo=LOCAL)
    assert next_run(spec(cadence="daily"), monday_8.replace(hour=10)).astimezone(LOCAL) == datetime(2026, 12, 8, 9, 0, tzinfo=LOCAL)
    assert next_run(spec(weekday=4), monday_8).astimezone(LOCAL).weekday() == 4
    assert schedule_text(spec()) == "Every Monday at 09:00" and schedule_text(spec(cadence="daily")) == "Every day at 09:00"


# ---- the store ---------------------------------------------------------------------------------------
def test_the_store_is_owner_only_and_keeps_recent_runs(tmp_path):
    store = RoutineStore(tmp_path / "r.db")
    mine = store.add(1, spec(), "2026-12-07T01:00:00+00:00")
    assert store.routine(2, mine.id) is None and not store.update(2, mine.id, spec(), "x") and not store.delete(2, mine.id)
    assert store.runs(2, mine.id) == []
    for n in range(35):
        store.record_run(mine.id, True, {"answer": str(n)})
    assert len(store.runs(1, mine.id, limit=100)) == 30 and store.runs(1, mine.id)[0].answer == {"answer": "34"}
    assert [r.id for r in store.due(datetime(2026, 12, 7, 2, tzinfo=timezone.utc))] == [mine.id]
    assert store.due(datetime(2026, 12, 7, 0, tzinfo=timezone.utc)) == []
    store.set_enabled(1, mine.id, False, None)
    assert store.due(datetime(2027, 1, 1, tzinfo=timezone.utc)) == []
    for n in range(19):
        assert store.add(1, spec(name=str(n)), "x") is not None
    assert store.add(1, spec(name="too many"), "x") is None


def test_only_one_process_holds_the_lease(tmp_path):
    store, now = RoutineStore(tmp_path / "r.db"), datetime(2026, 12, 7, tzinfo=timezone.utc)
    assert store.lease("routines", "a", timedelta(minutes=5), now)
    assert not store.lease("routines", "b", timedelta(minutes=5), now + timedelta(minutes=1))
    assert store.lease("routines", "a", timedelta(minutes=5), now + timedelta(minutes=2))
    assert store.lease("routines", "b", timedelta(minutes=5), now + timedelta(minutes=8))


# ---- running -----------------------------------------------------------------------------------------
@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.client(ADMIN)
    w.service.ask_llm = AnswerLlm()
    w.service.store.save(report())
    w.sent = []
    w.runner = RoutineRunner(w.service, w.accounts, w.settings, RoutineStore(tmp_path / "r.db"),
                             MeetingAccess(w.service, w.accounts),
                             deliver=lambda user, routine, run: w.sent.append((user.email, routine.id, run.id)) or True)
    w.use_router(routines_router(w.service, w.accounts, w.settings, Pages(make_templates()),
                                         MeetingAccess(w.service, w.accounts), w.runner))
    return w


def admin_id(world):
    return world.accounts.users.by_email(ADMIN).id


def test_a_run_answers_from_the_owners_meetings_and_emails_when_asked(world):
    routine = world.runner.store.add(admin_id(world), spec(email=True), "2026-12-07T01:00:00+00:00")
    run = world.runner.run(routine)
    assert run.ok and run.answer["answer"] == "Acme is at risk." and run.answer["meeting_ids"] == [6]
    assert "MEETING REPORTS" in world.service.ask_llm.calls[0]["stdin_text"]
    assert world.sent == [(ADMIN, routine.id, run.id)] and world.runner.store.runs(admin_id(world), routine.id)[0].emailed


def test_failures_are_recorded_not_raised(world):
    routine = world.runner.store.add(admin_id(world), spec(), "x")
    world.service.ask_llm = AnswerLlm(fail=True)
    run = world.runner.run(routine)
    assert not run.ok and "couldn't answer" in run.error and world.sent == []
    world.runner.deliver = lambda *a: (_ for _ in ()).throw(MailError("boom"))
    world.service.ask_llm = AnswerLlm()
    emailed = world.runner.run(world.runner.store.add(admin_id(world), spec(email=True, name="e"), "x"))
    assert emailed.ok and not world.runner.store.runs(admin_id(world), emailed.routine_id)[0].emailed


def test_due_routines_run_once_and_move_to_their_next_time(world):
    now = datetime(2026, 12, 7, 2, tzinfo=timezone.utc)
    routine = world.runner.store.add(admin_id(world), spec(), "2026-12-07T01:00:00+00:00")
    assert world.runner.run_due(now) == 1 and world.runner.run_due(now) == 0
    moved = world.runner.store.routine(admin_id(world), routine.id)
    assert moved.next_run_at > now.isoformat() and moved.last_run_at == now.isoformat()
    other = RoutineRunner(world.service, world.accounts, world.settings, world.runner.store, world.runner.access)
    world.runner.store.scheduled(routine.id, "2026-12-07T01:00:00+00:00")
    assert other.run_due(now + timedelta(minutes=1)) == 0                 # the first process still holds the lease


def test_routines_of_turned_off_people_record_why(world):
    world.client(SAM)
    sam = world.accounts.users.by_email(SAM)
    routine = world.runner.store.add(sam.id, spec(), "x")
    world.accounts.set_active(world.accounts.users.by_email(ADMIN), sam.id, False)
    run = world.runner.run(routine)
    assert not run.ok and "turned off" in run.error and world.service.ask_llm.calls == []


def test_mail_delivery_sends_each_result_once(tmp_path, world):
    class Mailer:
        def __init__(self):
            self.sent = []

        def send(self, email, to):
            self.sent.append((email.subject, tuple(to)))

    mailer, log = Mailer(), EmailLog(tmp_path / "m.db")
    deliver = mail_delivery(world.settings, email_log=log, mailer=mailer)
    routine = world.runner.store.add(admin_id(world), spec(email=True), "x")
    run = world.runner.store.record_run(routine.id, True, {"answer": "Fine <b>now</b>", "citations": []})
    user = world.accounts.users.by_email(ADMIN)
    assert deliver(user, routine, run) and not deliver(user, routine, run)
    assert mailer.sent == [("Dialo: Risks", (ADMIN,))]
    assert mail_delivery(world.settings) is None                      # no Microsoft 365 mail set up here


# ---- the page ----------------------------------------------------------------------------------------
def make(browser, **fields):
    form = {"name": "Risks", "question": "Which deals are at risk?", "scope": "mine", "cadence": "weekly",
            "weekday": "0", "at": "09:00", **fields}
    return browser.post("/routines", data=form, headers=ORIGIN, follow_redirects=False)


def test_people_make_run_pause_and_delete_their_routines(world):
    browser = world.client(ADMIN)
    assert "Weekly deal risk review" in unescape(browser.get("/routines").text)
    made = make(browser)
    path = made.headers["location"].split("?")[0]
    assert path.startswith("/routines/") and "Every Monday at 09:00" in unescape(browser.get(path).text)
    ran = unescape(browser.post(f"{path}/run", headers=ORIGIN).text)
    assert "Acme is at risk." in ran and "budget is not decided" in ran and 'href="/meetings/6"' in ran
    assert "Paused" in unescape(browser.post(f"{path}/toggle", headers=ORIGIN).text)
    assert "deleted" in unescape(browser.post(f"{path}/delete", headers=ORIGIN).text)


def test_routines_are_private_and_team_scope_needs_a_manager(world):
    path = make(world.client(ADMIN)).headers["location"].split("?")[0]
    sam = world.client(SAM)
    assert "Risks" not in sam.get("/routines").text
    for action in ("run", "toggle", "delete"):
        assert "isn't yours" in unescape(sam.post(f"{path}/{action}", headers=ORIGIN).text)
    refused = unescape(sam.post("/routines", data={"name": "All", "question": "q", "scope": "team", "cadence": "daily",
                                                   "weekday": "0", "at": "09:00"}, headers=ORIGIN).text)
    assert "managers and admins" in refused
