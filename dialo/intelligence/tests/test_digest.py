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


# ---- action items grouped by owner -------------------------------------------------------------------------
def with_actions(native_id, days_ago, items):
    payload = dict(SAMPLE, action_items=[{"owner": o, "task": t, "due": d, "quote": "I will"} for o, t, d in items])
    return StoredAnalysis(meeting=MeetingRef(platform="teams", native_id=native_id, meeting_id=int(native_id[1:])),
                          transcript_source="whisper", analysis=Analysis.model_validate(payload),
                          analyzed_at=NOW - timedelta(days=days_ago))


def owed():
    return build_digest([with_actions("m1", 1, [("Atlas", "Send proposal", "2026-12-20"),
                                                ("Sam Rivera", "Book the demo", "2026-12-01"),
                                                ("", "Find a room", "")]),
                         with_actions("m2", 2, [("atlas", "Share the ROI model", "2026-12-02"),
                                                ("Sam Rivera", "Call Priya", "2026-12-30"),
                                                ("Lee", "Review the contract", "")])], now=NOW)


def test_action_items_are_grouped_by_owner_whatever_the_case():
    groups = owed().grouped_actions(today=NOW.date())
    owners = {g.owner: [r.item.task for r in g.rows] for g in groups}
    assert set(owners) == {"Atlas", "Sam Rivera", "Lee", "Unassigned"}
    assert sorted(owners["Atlas"]) == ["Send proposal", "Share the ROI model"]
    assert owners["Unassigned"] == ["Find a room"]


def test_overdue_comes_first_in_each_group_and_groups_with_overdue_come_before_the_rest():
    groups = owed().grouped_actions(today=NOW.date())
    atlas = next(g for g in groups if g.owner == "Atlas")
    assert [(r.item.task, r.overdue) for r in atlas.rows] == [("Share the ROI model", True), ("Send proposal", False)]
    assert atlas.overdue == 1
    assert [g.owner for g in groups][:2] == ["Atlas", "Sam Rivera"] or [g.owner for g in groups][:2] == ["Sam Rivera", "Atlas"]
    assert [g.overdue for g in groups] == sorted((g.overdue for g in groups), reverse=True)
    assert [g.owner for g in groups][-2:] == ["Lee", "Unassigned"] or [g.owner for g in groups][-2:] == ["Unassigned", "Lee"]


def test_my_own_items_come_first():
    groups = owed().grouped_actions(mine="Sam Rivera", today=NOW.date())
    assert groups[0].owner == "Sam Rivera" and groups[0].mine and not any(g.mine for g in groups[1:])
    assert not any(g.mine for g in owed().grouped_actions(mine="Sam Lee", today=NOW.date()))   # a surname is not enough
    assert groups[0].rows[0].overdue and groups[0].rows[0].item.task == "Book the demo"
    first_name_only = owed().grouped_actions(mine="Lee Park", today=NOW.date())
    assert first_name_only[0].owner == "Lee"                 # the owner written as the person's first name


def test_items_marked_done_leave_the_digest():
    from dialo_intel.accounts_view import MeetingFact, action_key
    stored_ones = [with_actions("m1", 1, [("Atlas", "Send proposal", "2026-12-20"), ("Sam", "Book the demo", "")])]
    done = frozenset({action_key(MeetingFact(stored=stored_ones[0], row=None), stored_ones[0].analysis.action_items[0])})
    digest = build_digest(stored_ones, now=NOW, done=done)
    assert [i.task for _s, i in digest.action_items] == ["Book the demo"]


def test_a_due_date_in_words_counts_from_the_meeting_day():
    digest = build_digest([with_actions("m1", 5, [("Atlas", "Send it", "Friday")])], now=NOW)
    row = digest.grouped_actions(today=NOW.date())[0].rows[0]
    assert row.due_on is not None and row.overdue                 # the Friday after a meeting 5 days ago has passed
