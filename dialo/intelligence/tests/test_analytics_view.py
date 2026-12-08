"""Leadership and rep analytics: pure calculations over stored analyses and cached talk stats."""
from datetime import datetime, timedelta, timezone

import pytest

from dialo_intel.analytics_view import (Filters, Rep, bar_chart, competitors, dimensions, heatmap, known, kpis,
                                        leaderboard, line_chart, matches_metric, parse_filters, rep_tokens, select,
                                        speaker_for, top_risks, weekly_series)
from dialo_intel.models import Analysis, MeetingRef, StoredAnalysis
from dialo_intel.stats_store import CachedStats, SpeakerFact

SAMPLE = {     # an analysis as Claude returns it (kept here so these tests don't depend on the prompt code)
    "meeting_type": "discovery", "summary": "Acme Health wants faster provider credentialing.",
    "key_points": ["400 providers"], "decisions": [], "next_steps": ["Book demo"],
    "action_items": [{"owner": "Atlas", "task": "Send proposal", "due": "Friday", "quote": "I'll send it"}],
    "bant": {"budget": "not stated", "authority": "VP Operations", "need": "credentialing backlog", "timeline": "Q2"},
    "meddicc": {"metrics": "", "economic_buyer": "VP Operations", "decision_criteria": "", "decision_process": "",
                "identify_pain": "CAQH backlog", "champion": "", "competition": ""},
    "lead_score": {"score": 60, "reasons": ["clear pain"]},
    "sentiment": {"overall": "positive", "score": 60, "per_speaker": []},
    "risk_flags": [], "buying_signals": [], "products_discussed": ["PRIME"], "custom_fields": {},
    "follow_up_email": {"subject": "Next steps", "body": "Hi Sam"},
}

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
ASHA = Rep(user_id=1, engine_user_id=11, name="Asha Rao", tokens=rep_tokens("Asha Rao", "asha.rao@atlas.test"))
BEN = Rep(user_id=2, engine_user_id=12, name="Ben", tokens=rep_tokens(None, "ben.k@atlas.test"))


def stored(mid, owner=11, *, score=60, sentiment="positive", days_ago=1, meeting_type="discovery",
           products=("PRIME",), risks=0, competition="", champion="", email_body="Hi"):
    data = {**SAMPLE, "meeting_type": meeting_type, "products_discussed": list(products),
            "lead_score": {"score": score, "reasons": ["r"]},
            "sentiment": {"overall": sentiment, "score": 50, "per_speaker": []},
            "risk_flags": [{"flag": f"risk {i}", "quote": "q"} for i in range(risks)],
            "meddicc": {**SAMPLE["meddicc"], "competition": competition, "champion": champion},
            "follow_up_email": {"subject": "s", "body": email_body}}
    at = NOW - timedelta(days=days_ago)
    return StoredAnalysis(meeting=MeetingRef(platform="teams", native_id=str(mid), meeting_id=mid, owner_id=owner,
                                             title=f"Call {mid}", started_at=at),
                          transcript_source="whisper", analysis=Analysis.model_validate(data), analyzed_at=at)


def stats(*speakers, questions=4):
    facts = tuple(SpeakerFact(name, talk, share, 100, q, longest) for name, talk, share, q, longest in speakers)
    return CachedStats(total_ms=600_000, questions=questions, switches=10, speakers=facts)


# ---- small rules ---------------------------------------------------------------------------------
@pytest.mark.parametrize("text, expected", [("VP Operations", True), ("not stated", False), ("", False),
                                            ("Unknown", False), ("N/A", False), ("none", False), ("Q2", True),
                                            ("No competing vendor was named.", False), ("no competitor named", False)])
def test_known_ignores_placeholders(text, expected):
    assert known(text) is expected


def test_dimensions_read_bant_and_meddicc_together():
    found = dimensions(stored(1, champion="Dr Lee", competition="Availity").analysis)
    assert found == {"budget": False, "authority": True, "need": True, "timeline": True, "champion": True,
                     "process": False, "competition": True}


@pytest.mark.parametrize("days, rep, product, kind, expected", [
    ("30", "2", "PRIME", "demo", Filters(30, 2, "PRIME", "demo")),
    ("5", "x", "", "", Filters(30, None, "", "")),
    ("90", "", "a" * 200, "", Filters(90, None, "a" * 60, "")),
])
def test_filters_are_validated(days, rep, product, kind, expected):
    assert parse_filters(days, rep, product, kind) == expected


def test_select_splits_the_window_from_the_one_before_and_applies_filters():
    rows = [stored(1, days_ago=1), stored(2, days_ago=10), stored(3, owner=12, days_ago=2),
            stored(4, days_ago=3, products=("ComplyScore",)), stored(5, days_ago=4, meeting_type="internal")]
    current, previous = select(rows, Filters(7, None, "", ""), [ASHA, BEN], NOW)
    assert [s.meeting.meeting_id for s in current] == [1, 3, 4, 5] and [s.meeting.meeting_id for s in previous] == [2]
    mine, _ = select(rows, Filters(7, 2, "", ""), [ASHA, BEN], NOW)
    assert [s.meeting.meeting_id for s in mine] == [3]
    prime, _ = select(rows, Filters(7, None, "prime", "discovery"), [ASHA, BEN], NOW)
    assert [s.meeting.meeting_id for s in prime] == [1, 3]


# ---- rep speaker matching -----------------------------------------------------------------------------
def test_reps_are_matched_to_speakers_by_name_tokens():
    assert speaker_for(ASHA.tokens, ["Sam Lee", "Asha Rao (Guest)"]) == "Asha Rao (Guest)"
    assert speaker_for(rep_tokens(None, "jane.doe@atlas.test"), ["Jane Doe"]) == "Jane Doe"


def test_an_unclear_or_partial_match_is_no_match():
    assert speaker_for(ASHA.tokens, ["Asha Menon"]) is None          # one shared first name is not enough
    sam = rep_tokens("Sam", "sam@atlas.test")
    assert speaker_for(sam, ["Sam", "Sam"]) == "Sam"
    assert speaker_for(sam, ["Sam Lee", "Sam Ortiz"]) is None


# ---- the leaderboard ---------------------------------------------------------------------------------
def test_leaderboard_rows_carry_scores_coverage_sentiment_and_talk():
    current = [stored(1, score=80, competition="Availity"), stored(2, score=40, sentiment="negative"),
               stored(3, owner=12, score=70, email_body="")]
    previous = [stored(4, score=50, days_ago=9)]
    cache = {1: stats(("Asha Rao", 240_000, 40, 3, 90_000), ("Sam", 360_000, 60, 1, 120_000)),
             3: stats(("Ben K", 300_000, 50, 5, 60_000))}
    rows = {r.user_id: r for r in leaderboard(current, previous, [ASHA, BEN], cache, "score")}
    asha = rows[1]
    assert (asha.meetings, asha.avg_score, asha.positive_pct, asha.negative_pct) == (2, 60, 50, 50)
    assert asha.talk_share == 40 and asha.questions_per_call == 3.0 and asha.longest_ms == 90_000
    assert asha.followups == 2 and asha.trend == "up" and asha.score_delta == 10
    assert rows[2].followups == 0 and rows[2].talk_share == 50 and rows[2].trend is None
    assert 0 < asha.meddicc_pct <= 100


def test_leaderboard_sorts_by_the_chosen_column_and_skips_reps_without_meetings():
    current = [stored(1, score=80), stored(2, owner=12, score=90), stored(3, owner=12, score=10)]
    by_score = leaderboard(current, [], [ASHA, BEN, Rep(3, 13, "Idle", frozenset({"idle"}))], {}, "score")
    assert [r.user_id for r in by_score] == [1, 2]
    by_meetings = leaderboard(current, [], [ASHA, BEN], {}, "meetings")
    assert [r.user_id for r in by_meetings] == [2, 1]
    assert by_meetings[0].talk_share is None and by_meetings[0].questions_per_call is None


# ---- KPIs, heat map, risks ---------------------------------------------------------------------------
def test_kpis_compare_with_the_previous_period():
    current = [stored(1, score=80), stored(2, score=40, sentiment="negative", risks=2),
               stored(3, meeting_type="internal", score=60)]
    previous = [stored(4, score=50, days_ago=9)]
    tiles = {k.key: k for k in kpis(current, previous, {1: stats(questions=6), 2: stats(questions=2)})}
    assert tiles["meetings"].value == 3 and tiles["meetings"].delta == 2
    assert tiles["external"].value == 2 and tiles["score"].value == 60 and tiles["score"].delta == 10
    assert tiles["positive"].value == 67 and tiles["risk"].value == 1 and tiles["questions"].value == 4.0
    assert tiles["questions"].metric == "all" and tiles["risk"].metric == "at_risk"


def test_kpis_show_nothing_rather_than_zero_without_data():
    tiles = {k.key: k for k in kpis([], [], {})}
    assert tiles["score"].value is None and tiles["questions"].value is None and tiles["meetings"].value == 0


def test_heatmap_gives_each_rep_the_share_of_calls_covering_each_dimension():
    current = [stored(1, champion="Dr Lee"), stored(2), stored(3, owner=12)]
    grid = dict(heatmap(current, [ASHA, BEN]))
    assert dict(grid[ASHA])["champion"] == 50 and dict(grid[ASHA])["need"] == 100
    assert dict(grid[BEN])["champion"] == 0


def test_top_risks_and_competitors_are_counted():
    current = [stored(1, risks=2, competition="Availity"), stored(2, risks=1, competition="availity "),
               stored(3, competition="not mentioned")]
    assert top_risks(current)[0] == ("risk 0", 2)
    assert competitors(current) == [("Availity", 2)]


@pytest.mark.parametrize("metric, ids", [("all", [1, 2, 3]), ("external", [1, 2]), ("positive", [1, 3]),
                                         ("at_risk", [2]), ("followup", [1, 2]), ("nonsense", [1, 2, 3])])
def test_click_through_metrics(metric, ids):
    rows = [stored(1), stored(2, sentiment="negative", risks=1, score=30), stored(3, meeting_type="internal", email_body="")]
    assert [s.meeting.meeting_id for s in rows if matches_metric(s, metric)] == ids


# ---- charts ------------------------------------------------------------------------------------------------
def test_weekly_series_counts_meetings_and_average_score_per_week():
    rows = [stored(1, score=80, days_ago=1), stored(2, score=40, days_ago=2), stored(3, score=50, days_ago=8)]
    weeks = weekly_series(rows, NOW, weeks=3)
    assert [w.meetings for w in weeks] == [0, 1, 2] and weeks[-1].avg_score == 60 and weeks[0].avg_score is None


def test_bar_chart_scales_to_the_tallest_bar():
    bars = bar_chart([("a", 2), ("b", 4), ("c", 0)], width=300, height=100)
    assert bars[1].h == pytest.approx(100 - 20) and bars[0].h == pytest.approx(40) and bars[2].h == 0
    assert bars[0].x < bars[1].x < bars[2].x


def test_line_chart_puts_high_scores_near_the_top():
    chart = line_chart([(NOW - timedelta(days=2), 20), (NOW - timedelta(days=1), 80)], width=200, height=100)
    first, last = chart.dots
    assert first.x < last.x and last.y < first.y and chart.path.startswith("M")
    assert line_chart([], 200, 100).dots == ()
