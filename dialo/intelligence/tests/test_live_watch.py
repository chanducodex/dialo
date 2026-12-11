"""The planner pass watches each person's live notetakers: one bell alert when one waits in a lobby or needs help
(and an email for people who asked), and live notes that start by themselves for people who want them in every call."""
from datetime import datetime, timedelta, timezone

import pytest

from dialo_intel.live_notes import LiveNotesStore
from dialo_intel.live_prefs import LivePrefs
from dialo_intel.live_watch import LiveWatch
from dialo_intel.notifications_store import NotificationStore
from dialo_intel.plan_store import PlanStore
from dialo_intel.scheduler import RecordingPlanner
from tests.fakes import World

NOW = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
ASHA, BEN = "asha@atlas.test", "ben@atlas.test"


def run(row_id, account, status, platform="teams", title="Renewal with Globex"):
    return {"id": row_id, "user_id": account, "platform": platform, "native_meeting_id": f"n{row_id}",
            "status": status, "start_time": (NOW - timedelta(minutes=2)).isoformat(), "end_time": None,
            "data": {"title": title}}


class FakeRunner:
    def __init__(self, store):
        self.store, self.started = store, []

    def start(self, meeting_id, owner_id):
        self.started.append((meeting_id, owner_id))


class FakeMailer:
    def __init__(self):
        self.sent, self.titles = [], []

    def send_later(self, user, text, meeting_id, title=""):
        self.sent.append((user.email, meeting_id, text))
        self.titles.append(title)


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, rows=[])
    w.sign_in(ASHA)
    w.accounts.invite(w.accounts.users.by_email(ASHA), BEN, "member")
    w.sign_in(BEN)
    data = tmp_path / "watch.db"
    w.bell, w.prefs = NotificationStore(data), LivePrefs(data)
    w.runner, w.mailer = FakeRunner(LiveNotesStore(data)), FakeMailer()
    w.planner = RecordingPlanner(w.accounts, PlanStore(data), w.settings, clock=lambda: NOW)
    w.planner.watch = LiveWatch(w.bell, w.prefs, w.runner, "Dialo Notetaker", mailer=w.mailer)
    return w


def person(world, email):
    return world.accounts.users.by_email(email)


def test_a_notetaker_in_the_lobby_raises_one_alert_per_run(world):
    asha = world.engine_of(ASHA)
    asha.rows = [run(40, asha.account, "awaiting_admission")]
    world.planner.run_once()
    world.planner.run_once()                                       # still waiting a minute later: no second alert
    [alert] = world.bell.recent(person(world, ASHA).id)
    assert alert.kind == "notetaker" and alert.link == "/meetings/40"
    assert alert.text == ("Renewal with Globex: admit Dialo Notetaker from the Teams lobby (look under Suspected "
                          "threats); it leaves in 15 minutes.")
    asha.rows = [run(40, asha.account, "awaiting_admission"), run(41, asha.account, "awaiting_admission")]
    world.planner.run_once()                                       # a new run is a new alert
    assert [n.meeting_id for n in world.bell.recent(person(world, ASHA).id)] == [41, 40]
    assert world.bell.recent(person(world, BEN).id) == []


def test_other_platforms_name_their_own_lobby_and_needs_help_has_its_own_alert(world):
    asha = world.engine_of(ASHA)
    asha.rows = [run(50, asha.account, "awaiting_admission", platform="google_meet", title="Weekly sync"),
                 run(51, asha.account, "needs_help", title="Pilot review")]
    world.planner.run_once()
    texts = {n.meeting_id: n.text for n in world.bell.recent(person(world, ASHA).id)}
    assert "Google Meet" in texts[50] and "Suspected threats" not in texts[50]
    assert texts[51].startswith("Dialo Notetaker needs help to get into Pilot review")


def test_the_lobby_email_goes_only_to_people_who_asked_and_only_once(world):
    asha = world.engine_of(ASHA)
    asha.rows = [run(40, asha.account, "awaiting_admission")]
    world.planner.run_once()
    assert world.mailer.sent == []
    world.prefs.set_lobby_email(person(world, ASHA).id, True)
    asha.rows = [run(40, asha.account, "awaiting_admission"), run(42, asha.account, "awaiting_admission")]
    world.planner.run_once()
    world.planner.run_once()
    assert [(to, meeting) for to, meeting, _text in world.mailer.sent] == [(ASHA, 42)]


def test_the_lobby_alert_is_marked_read_once_the_notetaker_is_let_in(world):
    asha = world.engine_of(ASHA)
    me = person(world, ASHA).id
    asha.rows = [run(40, asha.account, "awaiting_admission"), run(43, asha.account, "awaiting_admission")]
    world.planner.run_once()
    assert world.bell.unread_count(me) == 2
    asha.rows = [run(40, asha.account, "active"), run(43, asha.account, "awaiting_admission")]
    world.planner.run_once()
    # no "admit it" alert for a notetaker that is already in; the one still waiting stays unread
    assert {n.meeting_id: n.read for n in world.bell.recent(me)} == {40: True, 43: False}


def test_the_lobby_email_names_the_meeting_in_its_subject(world):
    from dialo_intel.live_watch import LobbyMailer
    user = person(world, ASHA)
    email = LobbyMailer(None, "https://dialo.example.test").email(user, "Renewal with Globex: admit it", 40,
                                                                    title="Renewal with Globex")
    assert email.subject == "Your notetaker is waiting to be let in: Renewal with Globex"
    assert "https://dialo.example.test/meetings/40" in email.html
    asha = world.engine_of(ASHA)
    world.prefs.set_lobby_email(user.id, True)
    asha.rows = [run(44, asha.account, "awaiting_admission", title="Pilot kickoff")]
    world.planner.run_once()
    assert world.mailer.titles == ["Pilot kickoff"]


def test_live_notes_start_by_themselves_for_people_who_want_them_in_every_call(world):
    asha, ben = world.engine_of(ASHA), world.engine_of(BEN)
    asha.rows, ben.rows = [run(60, asha.account, "active")], [run(70, ben.account, "active")]
    world.planner.run_once()
    assert world.runner.started == []                              # nobody chose it, and the default is off
    world.prefs.set_live_notes(person(world, ASHA).id, True)
    world.planner.run_once()
    world.planner.run_once()
    assert world.runner.started == [(60, asha.account)]
    state = world.runner.store.state(60)
    assert state.status == "on" and state.turned_on_by == person(world, ASHA).id


def test_the_admin_default_applies_to_people_who_have_not_chosen_and_switched_off_stays_off(world):
    asha, ben = world.engine_of(ASHA), world.engine_of(BEN)
    asha.rows, ben.rows = [run(60, asha.account, "active")], [run(70, ben.account, "active")]
    world.prefs.set_default(True)
    world.prefs.set_live_notes(person(world, BEN).id, False)
    world.runner.store.turn_on(60, 1, asha.account)
    world.runner.store.set_status(60, "off")                       # someone switched them off in this call
    world.planner.run_once()
    assert world.runner.started == []
    asha.rows = [run(61, asha.account, "active")]
    world.planner.run_once()
    assert world.runner.started == [(61, asha.account)]


def test_a_broken_watcher_never_stops_planning(world):
    asha = world.engine_of(ASHA)
    asha.rows = [run(40, asha.account, "awaiting_admission")]
    world.planner.watch = LiveWatch(None, world.prefs, world.runner, "Dialo Notetaker")      # no bell to write to
    assert world.planner.run_once().failed == 0


def test_the_app_wires_the_watcher_into_its_planner(tmp_path):
    w = World(tmp_path, rows=[])
    w.client("admin@example.test")
    admin = w.accounts.users.by_email("admin@example.test")
    engine = w.accounts.engine_for(admin)
    engine.rows = [run(80, engine.account, "awaiting_admission")]
    w.planner.run_once()
    [alert] = NotificationStore(w.settings.data_dir / "dialo.db").recent(admin.id)
    assert alert.meeting_id == 80 and "Suspected threats" in alert.text
