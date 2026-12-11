"""The analytics pages and their stores: leadership dashboard, rep views, click-through, talk-stats cache."""
from datetime import date, datetime, timedelta, timezone
from html import unescape

import pytest

from dialo_intel.models import Analysis, Line, MeetingRef, StoredAnalysis
from dialo_intel.stats_store import CachedStats, SpeakerFact, StatsStore, facts_from, week_of
from tests.fakes import World
from tests.test_analytics_view import SAMPLE

ADMIN, ASHA, BEN = "admin@atlas.test", "asha.rao@atlas.test", "ben.k@atlas.test"


def report(mid, owner, *, score=60, sentiment="positive", days_ago=1, risks=0, competition="", title=None):
    data = {**SAMPLE, "lead_score": {"score": score, "reasons": ["r"]},
            "sentiment": {"overall": sentiment, "score": 50, "per_speaker": []},
            "risk_flags": [{"flag": "budget not confirmed", "quote": "q"}] * risks,
            "meddicc": {**SAMPLE["meddicc"], "competition": competition}}
    at = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return StoredAnalysis(meeting=MeetingRef(platform="teams", native_id=str(mid), meeting_id=mid, owner_id=owner,
                                             title=title or f"Northwind call {mid}", started_at=at),
                          transcript_source="whisper", analysis=Analysis.model_validate(data), analyzed_at=at)


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.sign_in(ADMIN)
    w.sign_in(ASHA)
    w.sign_in(BEN)
    asha, ben = w.accounts.users.by_email(ASHA), w.accounts.users.by_email(BEN)
    for stored in (report(101, asha.engine_user_id, score=82, competition="Availity"),
                   report(102, asha.engine_user_id, score=35, sentiment="negative", risks=1, title="Globex renewal"),
                   report(103, ben.engine_user_id, score=64),
                   report(104, asha.engine_user_id, score=50, days_ago=40)):
        w.service.store.save(stored)
    return w


def ids_of(email, world):
    return world.accounts.users.by_email(email).id


# ---- the leadership dashboard ------------------------------------------------------------------------
def test_leaders_see_tiles_leaderboard_heat_map_risks_and_competitors(world):
    page = unescape(world.client(ADMIN).get("/analytics").text)
    assert "<h1" in page and ">Dashboard</h1>" in page and "Rep leaderboard" in page and "Qualification skills" in page
    assert "asha.rao" in page and "ben.k" in page and "Availity" in page and "budget not confirmed" in page
    assert "Average lead score" in page and "/analytics/meetings?days=30&amp;metric=at_risk" not in page
    assert "/analytics/meetings?days=30&metric=at_risk" in page            # every number clicks through
    assert f"/analytics/rep/{ids_of(ASHA, world)}" in page


def test_the_leaderboard_sorts_and_filters(world):
    browser = world.client(ADMIN)
    board = lambda url: browser.get(url).text.split("Rep leaderboard", 1)[1]       # skip the rep filter list
    by_meetings = board("/analytics?sort=meetings")
    assert by_meetings.index("asha.rao") < by_meetings.index("ben.k")
    by_score = board("/analytics?sort=score&days=7")
    assert by_score.index("ben.k") < by_score.index("asha.rao")             # 64 beats (82 + 35) / 2
    only_ben = browser.get(f"/analytics?rep={ids_of(BEN, world)}").text
    assert "Globex" not in only_ben and browser.get("/analytics?sort=nonsense").status_code == 200


def test_a_weekly_snapshot_is_kept(world, tmp_path):
    world.service.store.save(report(105, world.accounts.users.by_email(BEN).engine_user_id, days_ago=0))
    world.client(ADMIN).get("/analytics")
    weeks = StatsStore(tmp_path / "dialo.db").snapshots("team")
    assert weeks and weeks[0][0] == week_of(datetime.now(timezone.utc).date()) and weeks[0][1]["meetings"] >= 1
    assert weeks[0][1]["reps"][0]["name"] == "ben.k"


# ---- rep views and permissions ------------------------------------------------------------------------
def test_members_are_sent_to_their_own_rep_view(world):
    browser = world.client(ASHA)
    first = browser.get("/analytics", follow_redirects=False)
    assert first.status_code == 303 and first.headers["location"] == f"/analytics/rep/{ids_of(ASHA, world)}"
    mine = unescape(browser.get(first.headers["location"]).text)
    assert "Lead score over time" in mine and "Globex renewal" in mine and "Qualification skills against the team" in mine
    assert browser.get(f"/analytics/rep/{ids_of(BEN, world)}").status_code == 403


def test_leaders_can_open_any_rep_and_unknown_people_are_404(world):
    browser = world.client(ADMIN)
    assert "Northwind call 103" in browser.get(f"/analytics/rep/{ids_of(BEN, world)}").text
    assert browser.get("/analytics/rep/999").status_code == 404


def test_a_rep_without_meetings_gets_a_friendly_page(world):
    admin = world.accounts.users.by_email(ADMIN)
    assert "No analysed meetings" in world.client(ADMIN).get(f"/analytics/rep/{admin.id}").text


# ---- the meetings behind a number ----------------------------------------------------------------------
def test_click_through_lists_the_meetings_behind_a_number(world):
    browser = world.client(ADMIN)
    risky = unescape(browser.get("/analytics/meetings?metric=at_risk").text)
    assert "Globex renewal" in risky and "Northwind call 101" not in risky and "Calls with risks" in risky
    all_ = browser.get("/analytics/meetings?days=90").text
    assert "Northwind call 104" in all_


def test_members_only_see_their_own_meetings_behind_numbers(world):
    page = world.client(BEN).get(f"/analytics/meetings?rep={ids_of(ASHA, world)}").text
    assert "Northwind call 103" in page and "Globex" not in page and "Northwind call 101" not in page


# ---- the talk-stats cache ----------------------------------------------------------------------------------
def test_an_analysis_keeps_its_talk_stats(world, tmp_path):
    world.client(ADMIN)                       # the app (and its analytics router) is built with the world
    world.service.analyze(world.operator_engine, 6)
    cached = StatsStore(tmp_path / "dialo.db").get_many([6])
    assert 6 in cached and cached[6].speakers[0].name == "Sam"


def test_stats_round_trip_and_bad_rows_are_ignored(tmp_path):
    store = StatsStore(tmp_path / "s.db")
    facts = CachedStats(60_000, 3, 4, (SpeakerFact("Asha Rao", 30_000, 50, 80, 2, 12_000),))
    store.save(7, "whisper", facts)
    assert store.get_many([7, 8]) == {7: facts}
    store._db.execute("INSERT INTO call_stats VALUES (9, 'x', 'not json', 'now')")
    assert store.get_many([9]) == {}
    store.forget(7)
    assert store.get_many([7]) == {}


def test_stats_are_read_for_any_number_of_meetings(tmp_path):
    import json
    import sqlite3
    from dataclasses import asdict
    store = StatsStore(tmp_path / "s.db")
    store._db.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)         # all SQLite before 3.32 allows
    facts = CachedStats(60_000, 3, 4, (SpeakerFact("Asha Rao", 30_000, 50, 80, 2, 12_000),))
    with store._db:
        store._db.executemany("INSERT INTO call_stats VALUES (?, 'whisper', ?, 'now')",
                              [(i, json.dumps(asdict(facts))) for i in range(1, 1203)])
    found = store.get_many(range(1, 1203))
    assert len(found) == 1202 and found[1202] == facts


def test_remembering_never_breaks_an_analysis(tmp_path):
    store = StatsStore(tmp_path / "s.db")
    store.remember(5, "whisper", None)        # nonsense in, nothing kept, no exception
    store.remember(6, "whisper", [])
    assert store.get_many([5, 6]) == {}


def test_facts_keep_each_speakers_longest_stretch():
    lines = [Line(speaker="Asha", text="one two three four five six seven eight nine ten", start_ms=0),
             Line(speaker="Sam", text="yes", start_ms=4000)]
    facts = facts_from(lines, "whisper")
    asha = next(s for s in facts.speakers if s.name == "Asha")
    assert asha.longest_ms == 4000 and facts.switches == 1


def test_past_weeks_are_frozen_and_this_week_updates(tmp_path):
    store = StatsStore(tmp_path / "s.db")
    old = date.today() - timedelta(days=21)
    store.snapshot(old, "team", {"meetings": 1})
    store.snapshot(old, "team", {"meetings": 9})
    store.snapshot(date.today(), "team", {"meetings": 2})
    store.snapshot(date.today(), "team", {"meetings": 3})
    weeks = dict(store.snapshots("team"))
    assert weeks[week_of(old)] == {"meetings": 1} and weeks[week_of(date.today())] == {"meetings": 3}
