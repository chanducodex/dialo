"""Sending the notetaker without surprises: one per meeting across the team, and a stuck start cleared."""
import threading
import time
from datetime import datetime, timedelta, timezone
from html import unescape
from urllib.parse import unquote_plus

import pytest

from dialo_intel import send_guard
from dialo_intel.engine_client import EngineError
from dialo_intel.meeting_link import parse_meeting_url
from dialo_intel.private_store import PrivateStore
from dialo_intel.send_guard import Resender, colleague_in, own_existing
from dialo_intel.store import Store
from tests.fakes import ORIGIN, ROW, World

ADMIN, SAM, PAT = "admin@example.test", "sam@example.test", "pat@example.test"
TEAMS = "https://teams.microsoft.com/meet/2908751753843158?p=abc123"
NATIVE = "2908751753843158"
NOW = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)


# ---- the link parser (the engine's own rules, so ids match the engine's) ------------------------------------------
@pytest.mark.parametrize(("url", "parsed"), [
    ("https://meet.google.com/pqs-afxa-ycq", ("google_meet", "pqs-afxa-ycq")),
    ("https://meet.google.com/PQS-AFXA-YCQ?authuser=0", ("google_meet", "pqs-afxa-ycq")),
    (TEAMS, ("teams", "2908751753843158")),
    ("https://teams.microsoft.com/l/meetup-join/19%3ameeting_ABC123def%40thread.v2/0?context=x",
     ("teams", "19:meeting_ABC123def@thread.v2")),
    ("https://us02web.zoom.us/j/81234567890?pwd=xyz", ("zoom", "81234567890")),
    ("https://zoom-lfx.platform.example.org/meeting/9876543210?password=abc", ("zoom", "9876543210")),
    ("https://meet.jit.si/dialo-check", ("jitsi", "dialo-check")),
    ("https://meet.example.org/standup", ("jitsi", "standup@meet.example.org")),
])
def test_meeting_links_parse_like_the_engine(url, parsed):
    assert parse_meeting_url(url) == parsed


@pytest.mark.parametrize("url", ["", "https://teams.microsoft.com.evil.example/meet/123", "https://example.com/meeting/12",
                                 "https://meet.google.com/not-a-code", "https://evil-teams.live.com/meet/1",
                                 "https://teams.microsoft.com/" + "19:meeting_" + "a" * 5000])
def test_links_that_are_not_meetings_parse_to_nothing(url):
    assert parse_meeting_url(url) is None


# ---- one notetaker per meeting across the team ----------------------------------------------------------------------
@pytest.fixture
def world(tmp_path):
    world = World(tmp_path)
    world.client(ADMIN)                                     # the first sign-in: admin
    return world


def colleague_live(world: World) -> None:
    """Sam's notetaker is recording the Teams meeting right now."""
    sam = world.client(SAM)
    del sam
    world.engine_of(SAM).rows = [dict(ROW, id=41, platform="teams", native_meeting_id="2908751753843158",
                                      status="active", end_time=None)]


def test_a_colleagues_notetaker_in_the_call_means_dialo_asks_first(world):
    colleague_live(world)
    admin = world.client(ADMIN)
    page = admin.post("/join", data={"meeting_url": TEAMS}, headers=ORIGIN)
    assert page.status_code == 200
    assert "already in this meeting" in page.text and "Send mine anyway" in page.text
    assert 'action="/join"' in page.text and 'name="meeting_url"' in page.text
    assert world.operator_engine.sent == []                 # nothing sent yet
    again = admin.post("/join", data={"meeting_url": TEAMS, "anyway": "1"}, headers=ORIGIN, follow_redirects=False)
    assert again.status_code == 303 and world.operator_engine.sent == [(TEAMS, world.settings.bot_name)]


def test_no_colleague_in_the_call_sends_straight_away(world):
    admin = world.client(ADMIN)
    sent = admin.post("/join", data={"meeting_url": TEAMS}, headers=ORIGIN, follow_redirects=False)
    assert sent.status_code == 303 and len(world.operator_engine.sent) == 1


SAMS_NAME = "Samira Quell"


def sams_notetaker_live(world: World) -> None:
    """Sam (Samira Quell) has a notetaker recording the Teams meeting right now: row 41 on Sam's own account."""
    world.client(SAM)
    sam = world.accounts.users.by_email(SAM)
    world.accounts.users.update(sam.id, name=SAMS_NAME)
    world.engine_of(SAM).rows = [dict(ROW, id=41, user_id=sam.engine_user_id, platform="teams",
                                      native_meeting_id=NATIVE, status="active", end_time=None)]


def test_people_who_may_open_the_colleagues_meeting_see_who_is_recording(world):
    sams_notetaker_live(world)
    page = unescape(world.client(ADMIN).post("/join", data={"meeting_url": TEAMS}, headers=ORIGIN).text)
    assert f"{SAMS_NAME}'s" in page and "already in this meeting" in page


def test_people_who_may_not_open_it_only_learn_that_a_colleague_is_recording(world):
    sams_notetaker_live(world)
    page = unescape(world.client(PAT).post("/join", data={"meeting_url": TEAMS}, headers=ORIGIN).text)
    assert "A colleague's" in page and "Send mine anyway" in page and "Samira" not in page


def test_a_private_meeting_never_names_its_recorder_not_even_to_an_admin(world):
    sams_notetaker_live(world)
    sam = world.accounts.users.by_email(SAM)
    PrivateStore(world.settings.data_dir / "dialo.db").set_private(41, private=True, owner_engine_id=sam.engine_user_id,
                                                                   by_user_id=sam.id)
    page = unescape(world.client(ADMIN).post("/join", data={"meeting_url": TEAMS}, headers=ORIGIN).text)
    assert "A colleague's" in page and "Samira" not in page


def test_a_colleagues_engine_that_hangs_doesnt_hold_up_the_send(world, monkeypatch):
    sams_notetaker_live(world)
    hang = threading.Event()
    world.engine_of(SAM).running_bots = lambda: (hang.wait(10), [])[1]
    monkeypatch.setattr(send_guard, "CHECK_DEADLINE_S", 0.4)
    admin = world.client(ADMIN)
    try:
        started = time.monotonic()
        sent = admin.post("/join", data={"meeting_url": TEAMS}, headers=ORIGIN, follow_redirects=False)
        assert sent.status_code == 303 and len(world.operator_engine.sent) == 1     # can't tell: it goes ahead
        assert time.monotonic() - started < 2
    finally:
        hang.set()


def asks_then_sends_anyway(world: World, path: str) -> None:
    admin = world.client(ADMIN)
    page = admin.post(path, headers=ORIGIN)
    assert page.status_code == 200 and "already in this meeting" in page.text and "Send mine anyway" in page.text
    assert f'action="{path}"' in page.text and world.operator_engine.sent == []
    again = admin.post(path, data={"anyway": "1"}, headers=ORIGIN, follow_redirects=False)
    assert again.status_code == 303 and world.operator_engine.sent == [(TEAMS, world.settings.bot_name)]


def planned_teams_call(meeting_id: int = 7) -> dict:
    soon = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    return {**ROW, "id": meeting_id, "status": "scheduled", "constructed_meeting_url": TEAMS,
            "data": {"scheduled_at": soon}}


def test_send_now_asks_first_when_a_colleagues_notetaker_is_in(world):
    sams_notetaker_live(world)
    world.operator_engine.rows = [ROW, planned_teams_call()]
    asks_then_sends_anyway(world, "/meetings/7/send-now")


def test_send_again_asks_first_when_a_colleagues_notetaker_is_in(world):
    sams_notetaker_live(world)
    recent = (datetime.now(timezone.utc) - timedelta(minutes=30)).replace(tzinfo=None).isoformat()
    world.operator_engine.rows = [{**ROW, "status": "failed", "start_time": recent, "constructed_meeting_url": TEAMS}]
    asks_then_sends_anyway(world, "/meetings/6/send-again")


# ---- the colleague check itself: everyone at once, within a deadline, likeliest first -------------------------------
class Person:
    """A Dialo user, as the colleague check reads one."""

    def __init__(self, uid: int):
        self.id, self.display_name, self.engine_user_id = uid, f"person{uid}", 100 + uid
        self.active, self.engine_key = True, f"key-{uid}"


class Bots:
    """One colleague's engine answering /bots/status, in the engine's own row shape (`id`, never `meeting_id`)."""

    def __init__(self, *running: int, delay: float = 0.0, hang: threading.Event | None = None):
        self.running = [{"id": row_id, "platform": "teams", "native_meeting_id": NATIVE, "status": "active"}
                        for row_id in running]
        self.delay, self.hang, self.calls = delay, hang, 0

    def running_bots(self, timeout=None):
        self.calls += 1
        if self.hang is not None:
            self.hang.wait(10)
        time.sleep(self.delay)
        return self.running


class Team:
    """Accounts: person1 is sending, each colleague (person2, person3, ...) has one engine."""

    def __init__(self, *engines: Bots):
        self.people = [Person(uid) for uid in range(1, len(engines) + 2)]
        self.engines = {person.id: engine for person, engine in zip(self.people[1:], engines)}
        self.users = self

    def all(self):
        return self.people

    def engine_for(self, person):
        return self.engines[person.id]

    @property
    def me(self):
        return self.people[0]

    def calls(self) -> list[int]:
        return [engine.calls for engine in self.engines.values()]


def test_the_colleagues_meeting_is_read_from_the_engines_row_id():
    team = Team(Bots(), Bots(41))
    assert colleague_in(team, team.me, "teams", NATIVE) == send_guard.Colleague("person3", 41)


def test_colleagues_are_asked_all_at_once_not_one_after_another():
    team = Team(*[Bots(delay=0.3) for _ in range(6)])
    started = time.monotonic()
    assert colleague_in(team, team.me, "teams", NATIVE) is None
    assert time.monotonic() - started < 1.0 and team.calls() == [1] * 6      # one after another: 1.8 s


def test_a_hanging_engine_cant_hold_a_send_past_the_deadline():
    hang = threading.Event()
    team = Team(Bots(hang=hang), Bots())
    try:
        started = time.monotonic()
        assert colleague_in(team, team.me, "teams", NATIVE, deadline_s=0.4) is None     # can't tell: send
        assert time.monotonic() - started < 1.5
    finally:
        hang.set()


def test_a_colleague_found_while_another_engine_hangs_is_reported_straight_away():
    hang = threading.Event()
    team = Team(Bots(hang=hang), Bots(41))
    try:
        started = time.monotonic()
        assert colleague_in(team, team.me, "teams", NATIVE, deadline_s=5).meeting_id == 41
        assert time.monotonic() - started < 1.0
    finally:
        hang.set()


def remembered(store: Store, owner: Person, row_id: int, **row) -> None:
    store.remember_meetings([{"id": row_id, "user_id": owner.engine_user_id, "platform": "teams",
                              "native_meeting_id": NATIVE, "status": "active", "start_time": NOW.isoformat(), **row}])


def test_colleagues_with_a_recent_row_for_that_meeting_are_asked_first(tmp_path):
    team, store = Team(Bots(), Bots(41), Bots()), Store(tmp_path / "d.db")
    remembered(store, team.people[2], 41)
    assert colleague_in(team, team.me, "teams", NATIVE, store=store, now=NOW).meeting_id == 41
    assert team.calls() == [0, 1, 0]                                            # nobody else was asked


def test_everyone_else_is_still_asked_when_the_likely_colleagues_arent_in_it(tmp_path):
    team, store = Team(Bots(), Bots(), Bots(52)), Store(tmp_path / "d.db")      # person4 went in from a calendar
    remembered(store, team.people[2], 41, status="completed")                 # person3 recorded it this morning
    found = colleague_in(team, team.me, "teams", NATIVE, store=store, now=NOW + timedelta(hours=2))
    assert found == send_guard.Colleague("person4", 52) and team.calls() == [1, 1, 1]
    assert store.meeting_owner(52) == team.people[3].engine_user_id            # so access checks can find it


# ---- your own notetaker is already there, or got stuck --------------------------------------------------------------
def conflict(world: World):
    def refuse(url, name, language="en", passcode=None):
        raise EngineError("The bot could not be sent (409: a Dialo bot is already in that meeting).", 409)
    world.operator_engine.send_bot = refuse


def own_row(status: str, age_s: int) -> dict:
    created = (datetime.now(timezone.utc) - timedelta(seconds=age_s)).isoformat()
    return dict(ROW, id=19, platform="teams", native_meeting_id="2908751753843158", status=status, end_time=None,
                created_at=created, start_time=None)


def test_your_notetaker_already_there_takes_you_to_it(world):
    world.operator_engine.rows = [own_row("active", 600)]
    conflict(world)
    response = world.client(ADMIN).post("/join", data={"meeting_url": TEAMS}, headers=ORIGIN, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"].startswith("/meetings/19?")
    assert "already" in unquote_plus(response.headers["location"])


def test_a_stuck_start_is_cleared_and_a_new_notetaker_sent(world, monkeypatch):
    world.operator_engine.rows = [own_row("requested", 400)]
    conflict(world)
    started = []
    monkeypatch.setattr(Resender, "start", lambda self, *args, **kw: started.append((args, kw)) or True)
    response = world.client(ADMIN).post("/join", data={"meeting_url": TEAMS}, headers=ORIGIN, follow_redirects=False)
    assert response.status_code == 303 and "stuck" in unquote_plus(response.headers["location"])
    assert world.operator_engine.stopped == ("teams", "2908751753843158")
    assert len(started) == 1


def test_a_start_that_is_only_just_requested_is_left_alone(world):
    world.operator_engine.rows = [own_row("requested", 20)]
    conflict(world)
    response = world.client(ADMIN).post("/join", data={"meeting_url": TEAMS}, headers=ORIGIN, follow_redirects=False)
    assert world.operator_engine.stopped is None and "on its way" in unquote_plus(response.headers["location"])


def test_own_existing_picks_the_newest_unfinished_run():
    class Engine:
        def meetings(self, limit=100):
            return [dict(own_row("completed", 900), id=17), own_row("requested", 400), dict(own_row("active", 5), id=3,
                                                                                            native_meeting_id="other")]
    found = own_existing(Engine(), "teams", "2908751753843158", now=datetime.now(timezone.utc))
    assert found.row["id"] == 19 and found.stuck


def test_join_and_send_now_hand_stuck_starts_to_one_resender(world, monkeypatch):
    world.operator_engine.rows = [own_row("requested", 400), planned_teams_call()]
    conflict(world)
    used = []
    monkeypatch.setattr(Resender, "start", lambda self, *args, **kw: used.append(self) or True)
    admin = world.client(ADMIN)
    admin.post("/join", data={"meeting_url": TEAMS}, headers=ORIGIN)
    admin.post("/meetings/7/send-now", headers=ORIGIN)
    assert len(used) == 2 and used[0] is used[1]             # one "one resend per meeting" for the whole app


# ---- the background resend ------------------------------------------------------------------------------------------
class SlowEngine:
    def __init__(self, statuses, send_fails=False, conflict=False, gone=False, runs=()):
        self.statuses, self.sent, self.send_fails = list(statuses), [], send_fails
        self.conflict, self.gone, self.runs = conflict, gone, list(runs)

    def meeting(self, meeting_id):
        if self.gone:
            raise EngineError("The Dialo meeting engine answered 404 for /meetings.", 404)
        return {"id": meeting_id, "status": self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]}

    def meetings(self, limit=100):
        return list(self.runs)

    def send_bot(self, url, name, language="en", passcode=None):
        if self.send_fails:
            raise EngineError("The bot could not be sent (403: the bot limit was reached).", 403)
        if self.conflict:
            raise EngineError("The bot could not be sent (409: a Dialo bot is already in that meeting).", 409)
        self.sent.append((url, name, language, passcode))


def resender(notes):
    clock = iter(range(0, 100_000, 5))
    return Resender(lambda user_id, text, meeting_id: notes.append((user_id, text, meeting_id)),
                    sleep=lambda s: None, clock=lambda: next(clock), run=lambda work: work())


def test_the_new_notetaker_goes_once_the_old_one_has_let_go():
    notes, engine = [], SlowEngine(["stopping", "stopping", "completed"])
    assert resender(notes).start(1, engine, 19, TEAMS, "Dialo Notetaker", "en", None)
    assert engine.sent == [(TEAMS, "Dialo Notetaker", "en", None)] and notes == []


def test_a_resend_that_fails_tells_the_person():
    notes, engine = [], SlowEngine(["completed"], send_fails=True)
    resender(notes).start(1, engine, 19, TEAMS, "Dialo Notetaker", "en", None)
    assert engine.sent == [] and notes and "bot limit" in notes[0][1] and notes[0][2] == 19


def test_an_old_run_that_never_lets_go_tells_the_person_instead_of_waiting_for_ever():
    notes, engine = [], SlowEngine(["stopping"])
    resender(notes).start(1, engine, 19, TEAMS, "Dialo Notetaker", "en", None)
    assert engine.sent == [] and "send it again" in notes[0][1].lower()


def test_one_resend_at_a_time_per_meeting():
    held = []
    r = Resender(lambda *a: None, sleep=lambda s: None, clock=lambda: 0, run=lambda work: held.append(work))
    assert r.start(1, SlowEngine(["completed"]), 19, TEAMS, "D", "en", None)
    assert not r.start(1, SlowEngine(["completed"]), 19, TEAMS, "D", "en", None)


def test_a_resend_refused_because_a_notetaker_is_already_on_its_way_is_not_a_failure():
    notes = []
    engine = SlowEngine(["completed"], conflict=True, runs=[dict(own_row("joining", 10), id=20)])
    resender(notes).start(1, engine, 19, TEAMS, "Dialo Notetaker", "en", None)
    assert notes == []


def test_a_resend_refused_with_nothing_on_its_way_still_tells_the_person():
    notes, engine = [], SlowEngine(["completed"], conflict=True)
    resender(notes).start(1, engine, 19, TEAMS, "Dialo Notetaker", "en", None)
    assert len(notes) == 1 and notes[0][2] == 19


def test_an_old_run_the_engine_no_longer_has_counts_as_let_go():
    notes, slept, engine, clock = [], [], SlowEngine(["stopping"], gone=True), iter(range(0, 100_000, 5))
    Resender(lambda *a: notes.append(a), sleep=slept.append, clock=lambda: next(clock), run=lambda work: work()).start(
        1, engine, 19, TEAMS, "Dialo Notetaker", "en", None)
    assert engine.sent == [(TEAMS, "Dialo Notetaker", "en", None)] and notes == [] and slept == []
