"""/readyz and the background loops' heartbeats: a stalled loop, a locked database or an engine that doesn't answer
make Dialo "not ready", without a session and without showing an address or a secret. Shutdown waits for the
background workers (with a deadline) and says so in the log."""
import logging
import sqlite3
import threading
import time
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from dialo_intel import health_probe, heartbeat, web, web_notify, web_ready
from dialo_intel.email_worker import EmailWorker
from dialo_intel.heartbeat import Heartbeats, watchdog
from dialo_intel.routines import RoutineRunner
from dialo_intel.routines_store import RoutineStore
from dialo_intel.web_meetings import MeetingAccess
from dialo_intel.workers import Workers
from tests.fakes import World
from tests.test_notify_web import FakeMailer, make_world, worker_for
from tests.test_routines import AnswerLlm, report, spec

ADMIN = "admin@example.test"


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch):
    found = Clock()
    monkeypatch.setattr(heartbeat, "HEARTBEATS", Heartbeats(clock=found))
    return found


@pytest.fixture
def probes(monkeypatch):
    calls = []

    def engine_up(url, timeout_s=2.0, transport=None):
        calls.append(url)
        return health_probe.Probe(True, 4, 200, {}, "")
    monkeypatch.setattr(health_probe, "probe", engine_up)
    monkeypatch.setattr(web_ready, "CACHE_S", 0)
    return calls


@pytest.fixture
def world(tmp_path, clock, probes):
    return World(tmp_path, rows=[])


def ready(world: World):
    response = TestClient(world.app, base_url="http://127.0.0.1:3220").get("/readyz", follow_redirects=False)
    return response.status_code, response.json()


def test_dialo_is_ready_when_the_database_the_engine_and_every_loop_are_fine(world, clock):
    heartbeat.beat("recording planner", 60)
    clock.now += 100
    status, body = ready(world)
    assert status == 200 and body["ok"] is True
    assert body["checks"]["database"]["ok"] and body["checks"]["engine"]["ok"] and body["checks"]["loops"]["ok"]


def test_readyz_opens_without_a_session(world):
    response = TestClient(world.app, base_url="http://127.0.0.1:3220").get("/readyz", follow_redirects=False)
    assert response.status_code == 200 and response.headers["content-type"].startswith("application/json")


def test_a_loop_without_a_pass_for_three_intervals_makes_dialo_not_ready(world, clock):
    heartbeat.beat("recording planner", 60)
    heartbeat.beat("automatic analysis", 60, stale_after_s=3600)     # long AI passes: its own, longer limit
    clock.now += 181
    status, body = ready(world)
    assert status == 503 and body["ok"] is False
    assert body["checks"]["loops"] == {"ok": False, "stalled": ["recording planner"]}
    heartbeat.beat("recording planner", 60)                           # the next pass: ready again
    assert ready(world)[0] == 200


def test_a_finished_loop_is_forgotten_and_never_counts_as_stalled(world, clock):
    heartbeat.beat("live notes 42", 90)
    heartbeat.forget("live notes 42")
    clock.now += 10_000
    assert ready(world)[0] == 200


def test_a_stalled_meetings_loop_is_named_without_its_meeting(world, clock):
    heartbeat.beat("live notes 4242", 90, stale_after_s=900)
    clock.now += 901
    status, body = ready(world)
    assert status == 503 and body["checks"]["loops"]["stalled"] == ["live notes"]
    assert "4242" not in str(body)


def test_a_locked_database_makes_dialo_not_ready(world, monkeypatch, tmp_path):
    monkeypatch.setattr(web_ready, "DB_TIMEOUT_S", 0.2)
    holder = sqlite3.connect(str(tmp_path / "dialo.db"), isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        status, body = ready(world)
        assert status == 503 and body["checks"]["database"]["ok"] is False
        assert body["checks"]["database"]["error"] == "OperationalError"
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert ready(world)[0] == 200


def test_an_engine_that_doesnt_answer_makes_dialo_not_ready_and_no_address_shows(world, monkeypatch, tmp_path):
    monkeypatch.setattr(health_probe, "probe",
                        lambda url, timeout_s=2.0, transport=None: health_probe.Probe(False, 2000, None, {}, "ConnectTimeout"))
    response = TestClient(world.app, base_url="http://127.0.0.1:3220").get("/readyz")
    assert response.status_code == 503
    assert response.json()["checks"]["engine"] == {"ok": False, "ms": 2000, "error": "ConnectTimeout"}
    assert "18056" not in response.text and str(tmp_path) not in response.text and "127.0.0.1" not in response.text


def test_readyz_answers_from_a_short_cache_so_it_cant_be_used_to_hammer_the_engine(world, monkeypatch, probes):
    monkeypatch.setattr(web_ready, "CACHE_S", 30)
    browser = TestClient(world.app, base_url="http://127.0.0.1:3220")
    assert browser.get("/readyz").status_code == browser.get("/readyz").status_code == 200
    assert len(probes) == 1


def test_while_a_slow_check_runs_other_callers_get_the_last_answer_without_waiting(world, monkeypatch):
    assert ready(world)[0] == 200                      # the last answer: ready
    slow, release = threading.Event(), threading.Event()

    def engine_hangs(url, timeout_s=2.0, transport=None):
        slow.set()
        release.wait(5)
        return health_probe.Probe(False, 2000, None, {}, "ReadTimeout")
    monkeypatch.setattr(health_probe, "probe", engine_hangs)
    checking = threading.Thread(target=ready, args=(world,))
    checking.start()
    try:
        assert slow.wait(5)                             # a check is now waiting on the engine
        started = time.monotonic()
        status, body = ready(world)
        assert time.monotonic() - started < 1.0 and status == 200 and body["ok"] is True
    finally:
        release.set()
        checking.join(5)
    assert ready(world)[0] == 503                       # the slow check's own answer, once it is in


# ---- heartbeats themselves ---------------------------------------------------------------------------------------
def test_heartbeats_list_every_loop_with_its_last_pass():
    clock = Clock()
    beats = Heartbeats(clock=clock)
    beats.beat("routines", 60)
    clock.now += 30
    beats.beat("emails", 120)
    clock.now += 200
    rows = {b.name: b for b in beats.all()}
    assert set(rows) == {"routines", "emails"}
    assert rows["routines"].stale(clock.now) and not rows["emails"].stale(clock.now)
    assert [b.name for b in beats.stale()] == ["routines"]
    assert rows["emails"].when is not None and rows["emails"].stale_after_s == 360


def test_the_watchdog_stops_dialo_once_a_loop_has_stalled():
    clock, stopped, done = Clock(), [], threading.Event()
    beats = Heartbeats(clock=clock)
    beats.beat("recording planner", 60)
    clock.now += 500
    watchdog(done, lambda: stopped.append(True), every_s=0.01, beats=beats)
    assert stopped == [True]


def test_the_watchdog_leaves_healthy_loops_alone():
    clock, stopped, done = Clock(), [], threading.Event()
    beats = Heartbeats(clock=clock)
    beats.beat("recording planner", 60)
    threading.Timer(0.1, done.set).start()
    watchdog(done, lambda: stopped.append(True), every_s=0.01, beats=beats)
    assert stopped == []


def test_a_long_routines_pass_that_keeps_finishing_routines_never_counts_as_stalled(tmp_path, clock, probes):
    world = World(tmp_path)
    world.client(ADMIN)
    world.service.store.save(report())

    class SlowLlm(AnswerLlm):                         # every answer takes Claude ten minutes
        def complete_json(self, **kwargs):
            clock.now += 600
            return super().complete_json(**kwargs)
    world.service.ask_llm = SlowLlm()
    runner = RoutineRunner(world.service, world.accounts, world.settings, RoutineStore(tmp_path / "r.db"),
                           MeetingAccess(world.service, world.accounts))
    owner = world.accounts.users.by_email(ADMIN).id
    for n in range(5):
        runner.store.add(owner, spec(name=f"Routine {n}"), "2026-12-07T01:00:00+00:00")
    heartbeat.beat("routines", 60, stale_after_s=1800)      # the pass starts, as routines_loop does
    assert runner.run_due(datetime(2026, 12, 7, 2, tzinfo=timezone.utc)) == 5
    assert heartbeat.HEARTBEATS.stale() == []                # 50 minutes in, but a routine finished just now


def test_a_long_email_pass_that_keeps_sending_never_counts_as_stalled(tmp_path, clock, probes):
    world = make_world(tmp_path)                       # two recaps are due

    class SlowMailer(FakeMailer):                      # every email takes the mail service ten minutes
        def send(self, email, to):
            clock.now += 600
            super().send(email, to)
    worker = worker_for(world, tmp_path, SlowMailer())
    worker.log.save_settings(auto_recaps=True, recap_audience="rep", auto_weekly=False)
    heartbeat.beat("emails", 120, stale_after_s=900)          # the pass starts, as worker_loop does
    assert worker.run_once() == 2
    assert heartbeat.HEARTBEATS.stale() == []                 # 20 minutes in, but an email just went


def test_a_pass_that_stops_moving_still_stalls():
    clock = Clock()
    beats = Heartbeats(clock=clock)
    beats.beat("routines", 60, stale_after_s=1800)
    clock.now += 1000
    beats.progress("routines")
    clock.now += 1801
    assert [b.name for b in beats.stale()] == ["routines"]
    beats.progress("emails")                                  # a loop that never started a pass isn't made up
    assert [b.name for b in beats.all()] == ["routines"]


# ---- shutdown waits for the workers ------------------------------------------------------------------------------
def test_workers_are_joined_with_a_deadline_and_named_when_they_dont_stop(caplog):
    done, stuck = threading.Event(), threading.Event()
    workers = Workers()
    workers.start("dialo-quick", done.wait)
    workers.start("dialo-stuck", stuck.wait)
    done.set()
    with caplog.at_level(logging.INFO, logger="dialo.workers"):
        left = workers.join_all(timeout_s=0.3)
    stuck.set()
    assert left == ["dialo-stuck"]
    text = caplog.text
    assert "waiting up to" in text and "dialo-quick" in text and "still running" in text and "dialo-stuck" in text


def test_stopping_dialo_waits_for_its_background_workers_and_logs_it(tmp_path, clock, probes, caplog):
    world = World(tmp_path, rows=[], plan_recordings=True)
    passing = threading.Event()                       # the planner is in the middle of a pass when Dialo stops
    world.planner.run_once = lambda: passing.wait(5)
    with caplog.at_level(logging.INFO, logger="dialo.workers"):
        with TestClient(world.app, base_url="http://127.0.0.1:3220"):
            planner = next(t for t in threading.enumerate() if t.name == "dialo-recording-planner")
            threading.Timer(0.3, passing.set).start()     # the pass ends while shutdown waits for it
    assert not planner.is_alive() and passing.is_set()
    assert "waiting up to" in caplog.text and "dialo-recording-planner" in caplog.text
    assert "background workers stopped" in caplog.text


def test_the_email_sender_is_joined_with_the_other_workers_when_dialo_stops(tmp_path, clock, probes, monkeypatch,
                                                                            caplog):
    for name in ("DIALO_MAIL_TRANSPORT", "DIALO_GRAPH_ENV_FILE", "DIALO_MS_ENV_PREFIX"):
        monkeypatch.delenv(name, raising=False)
    for name, value in {"DIALO_GRAPH_TENANT_ID": "11111111-2222-3333-4444-555555555555",
                        "DIALO_GRAPH_CLIENT_ID": "app", "DIALO_GRAPH_CLIENT_SECRET": "not-a-real-secret",
                        "DIALO_MAIL_SENDER": "dialo@example.test"}.items():
        monkeypatch.setenv(name, value)
    sending, passing = threading.Event(), threading.Event()      # the sender is mid-pass when Dialo stops
    monkeypatch.setattr(web_notify, "WORKER_EVERY_S", 0.01)
    monkeypatch.setattr(EmailWorker, "run_once", lambda self, now=None: (sending.set(), passing.wait(5))[1])
    world = World(tmp_path, rows=[], plan_recordings=False)
    with caplog.at_level(logging.INFO, logger="dialo.workers"):
        with TestClient(world.app, base_url="http://127.0.0.1:3220"):
            sender = next(t for t in threading.enumerate() if t.name == "dialo-emails")
            assert sending.wait(5)
            threading.Timer(0.3, passing.set).start()     # the pass ends while shutdown waits for it
    assert not sender.is_alive() and passing.is_set()
    assert "dialo-emails" in caplog.text and "background workers stopped" in caplog.text


# ---- DIALO_EXIT_WHEN_STALLED ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("exit_when_stalled", [True, False])
def test_a_stalled_loop_stops_dialo_only_when_exit_when_stalled_is_on(tmp_path, clock, probes, monkeypatch,
                                                                     exit_when_stalled):
    stopped = threading.Event()
    monkeypatch.setattr(web, "_stop_dialo", stopped.set)
    monkeypatch.setattr(heartbeat, "WATCH_EVERY_S", 0.02)
    world = World(tmp_path, rows=[], exit_when_stalled=exit_when_stalled)
    heartbeat.beat("routines", 60)                    # a loop that hasn't passed for far longer than it should
    clock.now += 500
    with TestClient(world.app, base_url="http://127.0.0.1:3220"):
        assert stopped.wait(2 if exit_when_stalled else 0.3) is exit_when_stalled
