"""Pages and passes that need every person's engine account ask them all at once, with a deadline: team search,
Live notetakers, System health's calendars and the recording planner. Repeat runs are folded in linear time, and
answering from a search's moments doesn't run the search again."""
import random
import threading
import time
from datetime import datetime, timedelta, timezone
from html import unescape

import pytest

from dialo_intel import meeting_extras_view as extras
from dialo_intel import scheduler as scheduler_module
from dialo_intel import web_meeting_extras
from dialo_intel.plan_store import PlanStore
from dialo_intel.scheduler import RecordingPlanner
from dialo_intel.sharing import meeting_time
from tests.fakes import ORIGIN, ROW, World

ADMIN = "admin@example.test"
FETCH = {**ORIGIN, "x-requested-with": "fetch"}
HANG = threading.Event()                       # released at the end of every test, so hung calls end


@pytest.fixture(autouse=True)
def release_hung_calls():
    HANG.clear()
    yield
    HANG.set()


def hang(*_args, **_kwargs):
    HANG.wait(30)
    return []


def slow(result, seconds=0.1):
    def call(*_args, **_kwargs):
        time.sleep(seconds)
        return result() if callable(result) else result
    return call


def team_world(tmp_path, people: int):
    world = World(tmp_path)
    admin = world.client(ADMIN)
    for n in range(people):
        world.sign_in(f"rep{n}@example.test")
    colleagues = [world.engine_of(f"rep{n}@example.test") for n in range(people)]
    return world, admin, colleagues


def hit(meeting_id, text, native):
    return {"meeting_db_id": meeting_id, "platform": "teams", "native_meeting_id": native, "start": 12.5, "end": 16.5,
            "speaker": "Sam", "text": text, "snippet": "", "rank": 0.5}


# ---- folding repeat runs ------------------------------------------------------------------------------
def _same_run_reference(entries):
    """The fold as one pass comparing every pair: what group_runs must still give."""
    out = []
    for entry in entries:
        if entry.get("link") and not extras.is_planned(entry["row"]):
            leader = next((i for i, e in enumerate(out) if e.get("link") and extras._same_run(e["row"], entry["row"])),
                          None)
            if leader is not None:
                kept = out[leader]
                out[leader] = {**kept, "runs": kept["runs"] + 1, "other_runs": (*kept["other_runs"], entry["row"]["id"])}
                continue
        out.append({**entry, "runs": 1, "other_runs": ()})
    return out


def entries_for(count: int, seed: int = 7):
    pick, base = random.Random(seed), datetime(2026, 12, 8, 18, tzinfo=timezone.utc)
    rows = []
    for i in range(count):
        when = base - timedelta(minutes=pick.randint(0, 60 * 24 * 30))
        rows.append({**ROW, "id": i + 1, "user_id": pick.randint(1, 50), "native_meeting_id": str(pick.randint(1, 40)),
                     "status": pick.choice(["completed", "completed", "failed", "scheduled"]),
                     "start_time": None if pick.random() < 0.03 else when.strftime("%Y-%m-%dT%H:%M:%S")})
    rows.sort(key=lambda r: meeting_time(r) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return [{"row": r, "link": pick.random() > 0.05} for r in rows]


def test_repeat_runs_fold_exactly_as_before():
    entries = entries_for(800)
    assert extras.group_runs(entries) == _same_run_reference(entries)


def test_folding_a_big_team_list_is_quick():
    entries = entries_for(2500, seed=11)
    started = time.perf_counter()
    extras.group_runs(entries)
    assert time.perf_counter() - started < 0.1


# ---- team search --------------------------------------------------------------------------------------
def test_team_search_asks_everyone_at_once_and_shows_what_came_back(tmp_path, monkeypatch):
    monkeypatch.setattr(web_meeting_extras, "SEARCH_DEADLINE_S", 1.0)
    world, admin, colleagues = team_world(tmp_path, 30)
    world.operator_engine.hits = []
    read_rows = []
    for n, engine in enumerate(colleagues):
        meeting_id = 500 + n
        engine.rows = [dict(ROW, id=meeting_id, user_id=engine.account, native_meeting_id=str(meeting_id),
                            data={"title": f"Budget review {n}"})]
        world.service.store.remember_meetings(engine.rows)
        engine.search_transcripts = slow([hit(meeting_id, "the budget is fixed", str(meeting_id))])
        engine.meeting = read_rows.append
    colleagues[3].search_transcripts = colleagues[7].search_transcripts = hang
    started = time.monotonic()
    page = unescape(admin.get("/search", params={"q": "budget", "scope": "team"}).text)
    assert time.monotonic() - started < 2.5                     # 30 searches one after another: 3 s or more
    assert "Budget review 0" in page and "Budget review 29" in page
    assert "Budget review 3" not in page and "Budget review 7" not in page        # n < 30: no "Budget review 3x"
    assert "didn't answer in time" in page
    assert read_rows == []                                      # Dialo's own table named them: no row reads


def test_a_teammates_unknown_meeting_is_listed_from_the_hit_itself(tmp_path):
    world, admin, colleagues = team_world(tmp_path, 1)
    colleagues[0].hits = [hit(640, "pricing came up", "640")]
    colleagues[0].rows = [dict(ROW, id=640, user_id=colleagues[0].account, native_meeting_id="640")]
    read_rows = []
    colleagues[0].meeting = read_rows.append
    page = admin.get("/search", params={"q": "pricing", "scope": "team"}).text
    assert 'href="/meetings/640?t=12#transcript"' in page and read_rows == []


def test_answering_from_the_moments_reuses_the_search(tmp_path):
    world = World(tmp_path)
    world.operator_engine.hits = [hit(6, "Our budget is fixed until Q3.", "2908")]

    class Llm:
        def complete_json(self, **kwargs):
            return {"answer": "Fixed until Q3 (moment 1).", "citations": [{"where": "moment 1",
                                                                          "quote": "Our budget is fixed until Q3."}]}

    world.service.ask_llm = Llm()
    admin = world.client(ADMIN)
    admin.get("/search", params={"q": "budget"})
    searched = len(world.operator_engine.searches)
    reply = admin.post("/search/answer", data={"q": "budget"}, headers=FETCH)
    assert reply.status_code == 200 and "Fixed until Q3" in unescape(reply.text)
    assert len(world.operator_engine.searches) == searched              # no second search
    admin.post("/search/answer", data={"q": "pricing"}, headers=FETCH)
    assert len(world.operator_engine.searches) == searched + 1          # a different search is run


# ---- admin pages -------------------------------------------------------------------------------------
def test_live_notetakers_asks_everyone_at_once(tmp_path, monkeypatch):
    from dialo_intel import engine_fanout
    monkeypatch.setattr(engine_fanout, "PAGE_DEADLINE_S", 1.0)
    monkeypatch.setattr(engine_fanout.fan_out, "__defaults__", (1.0, engine_fanout.MAX_WORKERS))
    world, admin, colleagues = team_world(tmp_path, 20)
    for n, engine in enumerate(colleagues):
        engine.running_bots = slow([{"id": 900 + n, "user_id": engine.account, "status": "active", "platform": "teams",
                                     "native_meeting_id": str(900 + n)}])
    colleagues[5].running_bots = hang
    started = time.monotonic()
    page = admin.get("/admin/live").text
    assert time.monotonic() - started < 2.5
    assert 'href="/meetings/900"' in page and 'href="/meetings/919"' in page and 'href="/meetings/905"' not in page
    assert page.count("didn&#39;t answer in time") == 1


def test_one_engine_outage_is_reported_once_on_live_notetakers(tmp_path):
    world, admin, colleagues = team_world(tmp_path, 3)
    for engine in [world.operator_engine, *colleagues]:
        engine.down = True
    assert admin.get("/admin/live").text.count("Cannot reach") == 1


def test_health_calendars_are_read_side_by_side_and_a_slow_one_is_unknown(tmp_path, monkeypatch):
    from dialo_intel import engine_fanout, health_probe
    monkeypatch.setattr(engine_fanout.fan_out, "__defaults__", (1.0, engine_fanout.MAX_WORKERS))
    monkeypatch.setattr(health_probe, "probe",            # the engine's services answer at once: only calendars are timed
                        lambda url, timeout_s=2.0: health_probe.Probe(True, 1, 200, {}, ""))
    world, admin, colleagues = team_world(tmp_path, 12)
    for engine in colleagues:
        engine.calendars = slow([])
    colleagues[2].calendars = hang
    started = time.monotonic()
    page = admin.get("/admin/health").text
    assert time.monotonic() - started < 2.5
    assert "Didn&#39;t answer in time" in page and page.count("not connected") >= 11


# ---- the recording planner ----------------------------------------------------------------------------
def test_the_planner_reads_everyone_at_once_and_a_hung_account_counts_as_unreadable(tmp_path, monkeypatch):
    monkeypatch.setattr(scheduler_module, "READ_DEADLINE_S", 1.0)
    world, _admin, colleagues = team_world(tmp_path, 12)
    for engine in colleagues:
        engine.planned_meetings = slow([], seconds=0.2)
    colleagues[4].calendars = hang
    planner = RecordingPlanner(world.accounts, PlanStore(tmp_path / "plans.db"), world.settings)
    started = time.monotonic()
    run = planner.run_once()
    assert time.monotonic() - started < 2.0                     # 12 x 0.2 s one after another: 2.4 s
    assert run.failed == 1


def test_the_planner_still_counts_an_account_that_errs(tmp_path):
    world, _admin, colleagues = team_world(tmp_path, 2)
    colleagues[1].down = True
    planner = RecordingPlanner(world.accounts, PlanStore(tmp_path / "plans.db"), world.settings)
    assert planner.run_once().failed == 1


def test_a_kept_search_is_not_reused_once_a_meeting_in_it_turns_private(tmp_path):
    from dialo_intel.private_store import PrivateStore

    world, admin, colleagues = team_world(tmp_path, 1)
    world.operator_engine.hits = []
    rep = colleagues[0]
    rep.rows = [dict(ROW, id=650, user_id=rep.account, native_meeting_id="650", data={"title": "Pricing call"})]
    world.service.store.remember_meetings(rep.rows)
    rep.hits = [hit(650, "The discount is forty percent.", "650")]
    asked = []

    class Llm:
        def complete_json(self, **kwargs):
            asked.append(kwargs.get("stdin_text", ""))
            return {"answer": "Forty percent (moment 1).", "citations": []}

    world.service.ask_llm = Llm()
    assert "Pricing call" in unescape(admin.get("/search", params={"q": "discount", "scope": "team"}).text)
    owner = world.accounts.users.by_email("rep0@example.test")
    PrivateStore(world.settings.data_dir / "dialo.db").set_private(650, private=True, owner_engine_id=rep.account,
                                                                    by_user_id=owner.id)
    admin.post("/search/answer", data={"q": "discount", "scope": "team"}, headers=FETCH)
    assert not any("forty percent" in text.lower() for text in asked)
