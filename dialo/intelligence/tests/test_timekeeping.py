"""Timekeeping on the live page: time left from the scheduled end, a halfway nudge, a five-minute warning."""
from datetime import datetime, timedelta, timezone

from dialo_intel.timekeeping import timing

START = datetime(2026, 12, 9, 14, 0, tzinfo=timezone.utc)
END = START + timedelta(minutes=60)
OPEN = ("Pricing", "Security review", "Next steps")


def at(minutes: float):
    return START + timedelta(minutes=minutes)


def test_early_in_the_call_it_only_shows_time_left():
    t = timing(START, END, at(10), OPEN)
    assert (t.phase, t.minutes_left, t.minutes_in, t.nudge) == ("on", 50, 10, "")
    assert t.label == "50 min left"


def test_past_halfway_it_lists_what_is_still_open():
    t = timing(START, END, at(31), OPEN)
    assert t.phase == "midway" and t.minutes_left == 29
    assert t.nudge == "Past halfway. Still to cover: Pricing, Security review and Next steps."
    done = timing(START, END, at(31), ())
    assert done.phase == "midway" and done.nudge == ""


def test_the_last_five_minutes_say_agree_next_steps():
    t = timing(START, END, at(55.5), OPEN)
    assert t.phase == "wrap" and t.minutes_left == 5
    assert t.nudge == "5 min left: agree next steps and who does what."
    last = timing(START, END, at(59.2), OPEN)
    assert last.minutes_left == 1 and last.nudge.startswith("1 min left")


def test_after_the_end_it_says_how_far_over():
    t = timing(START, END, at(67), OPEN)
    assert t.phase == "over" and t.minutes_left == 0 and t.label == "7 min over"
    assert "agree next steps" in t.nudge
    assert timing(START, END, at(60.5), OPEN).label == "Time's up"          # never "0 min over"


def test_without_an_end_only_the_time_in_the_call_shows():
    t = timing(START, None, at(12), OPEN)
    assert (t.phase, t.minutes_left, t.minutes_in, t.nudge, t.label) == ("unknown", None, 12, "", "12 min in")
    assert timing(None, None, at(12), OPEN).label == ""
    early = timing(START, END, START - timedelta(minutes=3), OPEN)
    assert early.phase == "on" and early.minutes_in == 0 and early.minutes_left == 63      # joined a little early
