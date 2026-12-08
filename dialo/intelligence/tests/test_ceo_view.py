"""What the CEO asked for: calls and hours per rep, follow-ups, and how prospects responded."""
from datetime import datetime, timedelta, timezone

import pytest

from dialo_intel.accounts_view import MeetingFact, build_accounts
from dialo_intel.analytics_view import Rep, rep_tokens
from dialo_intel.ceo_view import (calls_by_meeting, ceo_tiles, dropped_accounts, follow_up_rate, median_days,
                                  rep_calls, rep_follow_ups, rep_prospects, waiting_accounts)
from dialo_intel.models import Analysis, MeetingRef, StoredAnalysis
from dialo_intel.stats_store import CachedStats, SpeakerFact
from tests.test_analytics_view import SAMPLE

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
OWN = frozenset({"atlas.test"})
ASHA = Rep(1, 11, "Asha Rao", rep_tokens("Asha Rao", "asha@atlas.test"))
BEN = Rep(2, 12, "Ben Kumar", rep_tokens("Ben Kumar", "ben@atlas.test"))
COLLEAGUES = ("Asha Rao", "Ben Kumar")
NAMES = {11: "Asha Rao", 12: "Ben Kumar"}


def fact(mid, owner=11, *, days_ago=1.0, minutes=30, guests=("sam@northwind.test",), moods=(("Sam", "positive"),),
         meeting_type="discovery", row=True, native=None):
    start = NOW - timedelta(days=days_ago)
    data = {**SAMPLE, "meeting_type": meeting_type,
            "sentiment": {"overall": "positive", "score": 60,
                          "per_speaker": [{"speaker": s, "label": l} for s, l in moods]}}
    stored = StoredAnalysis(meeting=MeetingRef(platform="teams", native_id=native or str(mid), meeting_id=mid, owner_id=owner,
                                               title=f"Call {mid}", started_at=start,
                                               ended_at=start + timedelta(minutes=minutes) if minutes else None),
                            transcript_source="whisper", analysis=Analysis.model_validate(data), analyzed_at=start)
    people = [{"email": g} if isinstance(g, str) else {"email": g[0], "name": g[1]} for g in ("asha@atlas.test", *guests)]
    invite = {"id": mid, "data": {"attendees": people}} if row else None
    return MeetingFact(stored=stored, row=invite)


def world(facts, stats=None, now=NOW):
    accounts = build_accounts(facts, OWN, NAMES, COLLEAGUES, now=now)
    return accounts, calls_by_meeting(facts, accounts, COLLEAGUES, stats or {})


# ---- one call as the CEO sees it ----------------------------------------------------------------------
def test_follow_ups_are_later_meetings_with_the_same_account():
    facts = [fact(1, days_ago=20), fact(2, days_ago=15), fact(3, days_ago=2, guests=("kim@globex.test",)),
             fact(4, days_ago=1, guests=("sam@northwind.test", "kim@globex.test"))]
    _, calls = world(facts)
    assert [calls[i].follow_up for i in (1, 2, 3, 4)] == [False, True, False, True]
    assert calls[1].gap == timedelta(days=5) and calls[2].gap == timedelta(days=14) and calls[3].gap == timedelta(days=1)
    assert calls[4].gap is None and calls[4].accounts == ("northwind.test", "globex.test")


def test_internal_meetings_are_not_customer_calls_and_rows_without_invites_use_the_meeting_type():
    facts = [fact(1, guests=("ben@atlas.test",)), fact(2, row=False), fact(3, row=False, meeting_type="internal")]
    _, calls = world(facts)
    assert [calls[i].customer for i in (1, 2, 3)] == [False, True, False]


def test_minutes_come_from_the_meeting_times_else_the_transcript():
    facts = [fact(1, minutes=45), fact(2, minutes=0), fact(3, minutes=0)]
    _, calls = world(facts, {2: CachedStats(1_200_000, 3, 4, ())})
    assert calls[1].minutes == 45 and calls[2].minutes == 20 and calls[3].minutes is None


def test_prospect_sentiment_and_talk_leave_colleagues_out():
    facts = [fact(1, moods=(("Asha Rao", "Enthusiastic champion"), ("Sam Lee", "skeptical about price")))]
    cached = CachedStats(600_000, 5, 6, (SpeakerFact("Asha Rao", 400_000, 66, 900, 4, 120_000),
                                         SpeakerFact("Sam Lee", 200_000, 34, 450, 3, 60_000)))
    _, calls = world(facts, {1: cached})
    call = calls[1]
    assert call.prospect_score == 0 and call.prospect_share == 34 and call.prospect_questions == 3


def test_a_call_where_only_colleagues_spoke_has_no_prospect_numbers():
    _, calls = world([fact(1, moods=(("Ben Kumar", "positive"),))])
    assert calls[1].prospect_score is None and calls[1].prospect_share is None


# ---- follow-up rate and timing ----------------------------------------------------------------------------
def test_follow_up_rate_counts_only_calls_whose_two_weeks_are_up():
    facts = [fact(1, days_ago=30), fact(2, days_ago=25),                            # followed after 5 days
             fact(3, days_ago=40, guests=("kim@globex.test",)), fact(4, days_ago=20, guests=("kim@globex.test",)),
             fact(5, days_ago=18, guests=("li@initech.test",)),                       # never followed: a miss
             fact(6, days_ago=3, guests=("jo@umbrella.test",))]                       # too recent to judge
    _, calls = world(facts)
    subject = [calls[i] for i in (1, 3, 5, 6)]
    assert follow_up_rate(subject, NOW) == 33                  # 1 of 3 judged: 3 was followed after 20 days
    assert median_days(subject) == 12.5
    assert follow_up_rate([calls[6]], NOW) is None and median_days([calls[6]]) is None


def test_a_recent_call_already_followed_up_does_not_lift_the_rate():
    # the last 7 days: four customer accounts, one of them already met again. No call's two weeks are up, so
    # counting the followed one alone would read 100%
    facts = [fact(1, days_ago=6), fact(2, days_ago=2), fact(3, days_ago=5, guests=("kim@globex.test",)),
             fact(4, days_ago=4, guests=("li@initech.test",)), fact(5, days_ago=3, guests=("jo@umbrella.test",))]
    _, calls = world(facts)
    week = [calls[i] for i in (1, 2, 3, 4, 5)]
    assert follow_up_rate(week, NOW) is None
    tile = next(t for t in ceo_tiles(week, [], 0, 0, NOW, NOW - timedelta(days=7)) if t.key == "follow_up")
    assert tile.value is None and tile.delta is None and "14 days old" in tile.note
    # 20 days ago with no follow-up, 10 days ago followed 2 days later: only the first can be judged yet
    facts = [fact(1, days_ago=20), fact(2, days_ago=10, guests=("kim@globex.test",)),
             fact(3, days_ago=8, guests=("kim@globex.test",))]
    _, calls = world(facts)
    assert follow_up_rate([calls[1], calls[2]], NOW) == 0


def test_the_previous_period_is_judged_as_of_its_own_end():
    # 30 days ended 30 days ago. Call 1 was 5 days old then (followed 2 days later, but its two weeks weren't up);
    # call 3 was 20 days old and never followed
    facts = [fact(1, days_ago=35), fact(2, days_ago=33), fact(3, days_ago=50, guests=("kim@globex.test",))]
    _, calls = world(facts)
    assert follow_up_rate([calls[1], calls[3]], NOW - timedelta(days=30)) == 0
    assert follow_up_rate([calls[1]], NOW - timedelta(days=30)) is None


# ---- re-runs and same-day meetings are one visit, not a follow-up ------------------------------------------
def test_a_rerun_of_the_same_call_is_not_a_follow_up():
    rerun = fact(2, days_ago=20 - 10 / 1440, native="1")          # the notetaker re-joined 10 minutes later
    _, calls = world([fact(1, days_ago=20), rerun])
    assert not calls[2].follow_up and calls[1].gap is None and calls[2].gap is None
    assert follow_up_rate([calls[1], calls[2]], NOW) == 0          # it was never followed up


def test_another_meeting_hours_later_is_not_a_follow_up():
    facts = [fact(1, days_ago=20), fact(2, days_ago=20 - 3 / 24), fact(3, days_ago=15)]
    _, calls = world(facts)
    assert [calls[i].follow_up for i in (1, 2, 3)] == [False, False, True]
    assert calls[1].gap == calls[2].gap == timedelta(days=5)        # from the visit to the next one


# ---- colleagues are matched on their full name --------------------------------------------------------------
def test_a_customer_who_shares_a_colleagues_first_name_is_a_prospect():
    facts = [fact(1, guests=(("ben.smith@northwind.test", "Ben Smith"),),
                  moods=(("Ben Smith (Northwind CFO)", "not interested"), ("Ben", "positive")))]
    cached = CachedStats(600_000, 5, 6, (SpeakerFact("Ben Smith", 400_000, 66, 900, 4, 120_000),
                                         SpeakerFact("Ben Kumar", 200_000, 34, 450, 3, 60_000)))
    _, calls = world(facts, {1: cached})
    assert calls[1].prospect_labels == ("negative",) and calls[1].prospect_share == 66


# ---- per rep tables ------------------------------------------------------------------------------------------
def test_calls_and_hours_per_rep_sort_and_skip_reps_without_calls():
    facts = [fact(1, minutes=60), fact(2, minutes=30, guests=("ben@atlas.test",)), fact(3, owner=12, minutes=90),
             fact(4, owner=12, minutes=30), fact(5, owner=12, minutes=30)]
    _, calls = world(facts)
    rows = rep_calls(list(calls.values()), [ASHA, BEN, Rep(3, 13, "Idle", frozenset())], "calls")
    assert [r.user_id for r in rows] == [2, 1]
    ben, asha = rows
    assert (ben.calls, ben.customer_calls, ben.hours, ben.customer_hours, ben.avg_minutes) == (3, 3, 2.5, 2.5, 50)
    assert (asha.calls, asha.customer_calls, asha.hours, asha.customer_hours) == (2, 1, 1.5, 1.0)
    assert [r.user_id for r in rep_calls(list(calls.values()), [ASHA, BEN], "length")] == [2, 1]


def test_follow_ups_per_rep_with_waiting_accounts():
    facts = [fact(1, days_ago=30), fact(2, owner=12, days_ago=26),
             fact(3, days_ago=12, guests=("li@initech.test",)), fact(4, owner=12, days_ago=2, guests=("jo@umbrella.test",))]
    accounts, calls = world(facts)
    waiting = waiting_accounts(accounts, NAMES, NOW)
    assert [(w.domain, w.days, w.owner) for w in waiting] == [("initech.test", 12, "Asha Rao")]
    rows = {r.user_id: r for r in rep_follow_ups(list(calls.values()), [ASHA, BEN], waiting, NOW)}
    # Asha: call 1 was followed after 4 days; call 3 is only 12 days old, so not judged yet
    assert (rows[1].follow_up_calls, rows[1].rate, rows[1].median_days, rows[1].waiting) == (0, 100, 4.0, 1)
    # Ben: call 2 was itself a follow-up, and nothing followed it in 26 days; call 4 is too recent
    assert (rows[2].follow_up_calls, rows[2].rate, rows[2].median_days, rows[2].waiting) == (1, 0, None, 0)


def test_prospect_sentiment_per_rep_and_accounts_that_cooled():
    facts = [fact(1, days_ago=10, moods=(("Sam", "positive"),)), fact(2, days_ago=3, moods=(("Sam", "frustrated"),)),
             fact(3, owner=12, days_ago=2, guests=("kim@globex.test",), moods=(("Kim", "neutral"), ("Ben Kumar", "upbeat")))]
    accounts, calls = world(facts)
    drops = dropped_accounts(accounts, NAMES)
    assert [(d.domain, d.before, d.after, d.owner, d.meeting_id) for d in drops] == [
        ("northwind.test", "positive", "negative", "Asha Rao", 2)]
    assert (drops[0].before_score, drops[0].after_score) == (100, 0)      # shown, since a label can stay the same
    rows = {r.user_id: r for r in rep_prospects(list(calls.values()), [ASHA, BEN], drops)}
    assert (rows[1].score, rows[1].label, rows[1].positive, rows[1].negative, rows[1].drops) == (50, "neutral", 50, 50, 1)
    assert (rows[2].score, rows[2].label, rows[2].drops) == (50, "neutral", 0)


# ---- the summary strip ---------------------------------------------------------------------------------------
def test_the_ceo_strip_compares_with_the_previous_period():
    facts = [fact(1, days_ago=58, minutes=60), fact(2, days_ago=50, minutes=60),     # 2 followed 1; nothing followed 2
             fact(3, days_ago=20, guests=("kim@globex.test",), minutes=30, moods=(("Kim", "negative"),)),
             fact(4, days_ago=5, minutes=90, guests=("li@initech.test",))]
    _, calls = world(facts)
    tiles = {t.key: t for t in ceo_tiles([calls[3], calls[4]], [calls[1], calls[2]], 1, 0, NOW, NOW - timedelta(days=30))}
    assert tiles["calls"].value == 2 and tiles["calls"].delta == 0
    assert tiles["hours"].value == 2.0 and tiles["hours"].delta == 0.0
    assert tiles["follow_up"].value == 0 and tiles["follow_up"].delta == -50 and "14 days old" in tiles["follow_up"].note
    assert tiles["prospect"].value == 50 and tiles["prospect"].delta == -50
    assert tiles["risk"].value == 1 and tiles["risk"].delta == 1 and tiles["risk"].up_is_good is False


def test_the_strip_has_no_deltas_without_an_earlier_period():
    tiles = {t.key: t for t in ceo_tiles([], [], 0, 0, NOW, NOW - timedelta(days=30))}
    assert tiles["calls"].value == 0 and tiles["calls"].delta is None
    assert tiles["prospect"].value is None and tiles["follow_up"].value is None


@pytest.mark.parametrize("said, word", [("Keen to start", "positive"), ("listening", "neutral"),
                                         ("worried about cost", "negative")])
def test_prospect_tile_says_the_mood_in_words(said, word):
    _, calls = world([fact(1, moods=(("Sam", said),))])
    tile = next(t for t in ceo_tiles([calls[1]], [], 0, 0, NOW, NOW - timedelta(days=30)) if t.key == "prospect")
    assert tile.note == word
