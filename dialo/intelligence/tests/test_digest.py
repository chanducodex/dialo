from datetime import datetime, timedelta, timezone

from dialo_intel.digest import build_digest
from dialo_intel.models import Analysis, MeetingRef, StoredAnalysis
from tests.test_analyze import SAMPLE

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)


def stored(native_id, days_ago, score):
    payload = dict(SAMPLE, lead_score={"score": score, "reasons": []})
    return StoredAnalysis(meeting=MeetingRef(platform="teams", native_id=native_id),
                          transcript_source="whisper", analysis=Analysis.model_validate(payload),
                          analyzed_at=NOW - timedelta(days=days_ago))


def test_digest_covers_only_the_last_seven_days():
    digest = build_digest([stored("a", 1, 80), stored("b", 10, 90)], now=NOW)
    assert [m.meeting.native_id for m in digest.meetings] == ["a"]


def test_digest_collects_open_action_items_and_risks_and_ranks_hot_deals():
    digest = build_digest([stored("a", 1, 40), stored("b", 2, 85)], now=NOW)
    assert digest.meeting_count == 2
    assert len(digest.action_items) == 2
    assert digest.top_risks[0][0] == "budget not confirmed" and digest.top_risks[0][1] == 2
    assert [m.meeting.native_id for m in digest.hottest] == ["b", "a"]
