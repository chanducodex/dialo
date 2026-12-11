"""The report search index (SQLite FTS5) and what a question names: its words, its period and its accounts."""
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from dialo_intel import search_index
from dialo_intel.models import Analysis, MeetingRef, StoredAnalysis
from dialo_intel.question_scope import key_terms, named_domains, period_in
from dialo_intel.search_index import SearchIndex, fts_query
from dialo_intel.store import Store
from tests.test_analyze import SAMPLE

NOW = datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc)
ACME, GLOBEX = "acme.example.test", "globex.example.test"


def report(meeting_id, summary="Weekly check-in.", when=NOW, owner=1, title=None, **extra):
    analysis = Analysis.model_validate({**SAMPLE, "summary": summary, "key_points": [], "decisions": [],
                                        "action_items": [], "next_steps": [], "risk_flags": [], "buying_signals": [],
                                        "custom_fields": {}, **extra})
    ref = MeetingRef(platform="teams", native_id=str(meeting_id), meeting_id=meeting_id, owner_id=owner,
                     title=title, started_at=when)
    return StoredAnalysis(meeting=ref, transcript_source="whisper", analysis=analysis, analyzed_at=when)


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "d.db")


# ---- the index follows the store ---------------------------------------------------------------------------
def test_a_saved_report_is_found_by_its_words_and_a_forgotten_one_is_gone(store):
    store.save(report(1, "Initech asked for SOC 2 Type II evidence."))
    store.save(report(2, "Globex wants a pricing sheet."))
    assert store.search.search(("soc", "evidence"), {"1", "2"}) == ["1"]
    store.forget_meeting(1)
    assert store.search.search(("soc", "evidence"), {"1", "2"}) == []


def test_saving_again_replaces_the_old_words(store):
    store.save(report(1, "They mentioned a pilot."))
    store.save(report(1, "They signed the contract."))
    assert store.search.search(("pilot",), {"1"}) == [] and store.search.search(("contract",), {"1"}) == ["1"]


def test_search_never_returns_a_meeting_outside_the_allowed_ones(store):
    for meeting_id in (1, 2, 3):
        store.save(report(meeting_id, "The renewal is at risk."))
    assert sorted(store.search.search(("renewal",), {"1", "3"})) == ["1", "3"]
    assert store.search.search(("renewal",), set()) == []


def test_better_matches_rank_first_and_every_part_of_the_report_counts(store):
    store.save(report(1, "A short call about the weather."))
    store.save(report(2, "Pricing, pricing and more pricing: the pricing sheet."))
    store.save(report(3, "Intro.", competitors=[{"name": "Umbrella Corp", "context": "they use it today"}]))
    store.save(report(4, "Intro.", custom_fields={"payer_type": "Medicaid managed care"}))
    store.save(report(5, "Intro.", action_items=[{"owner": "Priya", "task": "Send the BAA", "due": "", "quote": "x"}]))
    assert store.search.search(("pricing", "weather"), {str(i) for i in range(1, 6)})[0] == "2"
    assert store.search.search(("umbrella",), {"3"}) == ["3"]
    assert store.search.search(("medicaid",), {"4"}) == ["4"]
    assert store.search.search(("baa",), {"5"}) == ["5"]


def test_words_are_matched_by_their_stem(store):
    store.save(report(1, "The customer is credentialing providers."))
    assert store.search.search(("credentialed",), {"1"}) == ["1"]


def test_the_account_and_the_people_on_the_invite_are_searchable(store):
    store.remember_meetings([{"id": 7, "user_id": 1, "platform": "teams", "native_meeting_id": "7",
                              "data": {"attendees": [{"email": f"dana@{ACME}", "name": "Dana Scully"}]}}])
    store.save(report(7, "Intro."))
    assert store.search.search(("acme",), {"7"}) == ["7"] and store.search.search(("scully",), {"7"}) == ["7"]


def test_reports_saved_before_the_index_existed_are_indexed_when_the_store_opens(tmp_path):
    first = Store(tmp_path / "d.db")
    first.save(report(1, "Hooli wants single sign-on."))
    with sqlite3.connect(tmp_path / "d.db") as db:              # as a database from before the index
        db.executescript("DROP TABLE report_search; DROP TABLE report_search_rows; DROP TABLE report_search_meta;")
    assert Store(tmp_path / "d.db").search.search(("hooli",), {"1"}) == ["1"]


def test_a_build_cut_short_is_done_again_at_the_next_start(tmp_path, monkeypatch):
    Store(tmp_path / "d.db").save(report(1, "Hooli wants single sign-on."))
    with sqlite3.connect(tmp_path / "d.db") as db:              # as a database from before the index
        db.executescript("DROP TABLE report_search; DROP TABLE report_search_rows; DROP TABLE report_search_meta;")

    def broken(self, stored, row):
        raise sqlite3.OperationalError("disk I/O error")
    with monkeypatch.context() as patch:
        patch.setattr(SearchIndex, "_put", broken)
        assert Store(tmp_path / "d.db").search.search(("hooli",), {"1"}) == []     # the first build failed
    assert Store(tmp_path / "d.db").search.search(("hooli",), {"1"}) == ["1"]


def test_an_engine_row_without_a_usable_invite_is_indexed_without_one(store):
    store.remember_meetings([{"id": 8, "user_id": 1, "platform": "teams", "native_meeting_id": "8", "data": "odd"},
                             {"id": 9, "user_id": 1, "platform": "teams", "native_meeting_id": "9",
                              "data": {"attendees": "dana@acme.example.test"}}])
    store.save(report(8, "Renewal call."))
    store.save(report(9, "Renewal call."))
    assert sorted(store.search.search(("renewal",), {"8", "9"})) == ["8", "9"]


def test_a_failing_index_never_stops_a_report_being_saved_or_forgotten(store, monkeypatch):
    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(SearchIndex, "_put", broken)
    monkeypatch.setattr(SearchIndex, "_drop", broken)
    store.save(report(1, "Saved all the same."))
    assert store.get(1).analysis.summary == "Saved all the same."
    store.forget_meeting(1)
    assert store.get(1) is None


def test_without_fts5_nothing_breaks_and_search_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(search_index, "fts5_available", lambda db: False)
    store = Store(tmp_path / "d.db")
    store.save(report(1, "Anything."))
    store.forget_meeting(1)
    assert store.search.available is False and store.search.search(("anything",), {"1"}) is None


def test_the_question_can_not_inject_fts_syntax():
    query = fts_query(('soc"', "near(", "a*", "or", "-x"))
    assert query.count('"') % 2 == 0 and " OR " in query
    index = SearchIndex(":memory:")
    assert index.search(('evil" OR "x', "*", "near("), {"1"}) == []


# ---- what a question names ------------------------------------------------------------------------------------
def test_key_terms_drop_question_words_and_the_period():
    assert key_terms("Which prospects raised CAQH concerns this month?") == ("prospects", "raised", "caqh", "concerns")
    assert key_terms("What did they say about the SOC 2 report last week?") == ("soc", "report")
    assert key_terms("   ") == ()


def test_periods_are_whole_days_in_the_persons_zone():
    month = period_in("Which deals moved this month?", NOW)
    assert (month.start, month.end) == (datetime(2026, 12, 1, tzinfo=timezone.utc), datetime(2027, 1, 1, tzinfo=timezone.utc))
    week = period_in("What happened last week?", NOW)                         # 9 Dec 2026 is a Wednesday
    assert (week.start, week.end) == (datetime(2026, 11, 30, tzinfo=timezone.utc), datetime(2026, 12, 7, tzinfo=timezone.utc))
    yesterday = period_in("Any news from yesterday", NOW)
    assert yesterday.start == datetime(2026, 12, 8, tzinfo=timezone.utc) and yesterday.label == "yesterday"
    assert period_in("in the last 30 days", NOW).start == datetime(2026, 11, 10, tzinfo=timezone.utc)
    assert period_in("since 2026-06-01, who asked?", NOW).start == datetime(2026, 6, 1, tzinfo=timezone.utc)
    june = period_in("What did Acme say in June?", NOW)
    assert (june.start, june.end) == (datetime(2026, 6, 1, tzinfo=timezone.utc), datetime(2026, 7, 1, tzinfo=timezone.utc))
    assert period_in("What happened this quarter?", NOW).start == datetime(2026, 10, 1, tzinfo=timezone.utc)


def test_today_and_yesterday_are_the_persons_own_days():
    sydney = NOW.astimezone(timezone(timedelta(hours=10)))                   # already 10 Dec there
    yesterday = period_in("What happened yesterday?", sydney)
    assert (yesterday.start, yesterday.end) == (datetime(2026, 12, 8, 14, tzinfo=timezone.utc),
                                                datetime(2026, 12, 9, 14, tzinfo=timezone.utc))
    assert period_in("today", sydney).start == datetime(2026, 12, 9, 14, tzinfo=timezone.utc)


def test_a_named_month_is_labelled_with_its_year():
    assert period_in("What did Acme say in june?", NOW).label == "June 2026"
    assert period_in("Who raised pricing since March?", NOW).label == "since March 2026"


def test_a_question_without_a_period_has_none_and_may_is_not_a_month():
    assert period_in("What may block the deal?", NOW) is None
    assert period_in("Who owns the next step?", NOW) is None


def test_a_month_still_to_come_this_year_means_last_years():
    assert period_in("in December", NOW).start.year == 2026
    assert period_in("during March", datetime(2026, 2, 1, tzinfo=timezone.utc)).start == datetime(2025, 3, 1, tzinfo=timezone.utc)


def test_accounts_are_named_by_domain_or_by_name():
    known = (ACME, GLOBEX, "initech-health.example.test")
    assert named_domains("What did Acme push back on?", known) == (ACME,)
    assert named_domains(f"Show me {GLOBEX} risks", known) == (GLOBEX,)
    assert named_domains("Initech Health pricing?", known) == ("initech-health.example.test",)
    assert named_domains("What did customers say?", known) == ()
    assert named_domains("What did Acmeville say?", known) == ()                # whole words only


def test_an_account_named_like_a_plain_word_needs_its_domain():
    known = ("today.example.test", "this.example.test")
    assert named_domains("What happened today with this deal?", known) == ()
    assert named_domains("What did today.example.test ask for?", known) == ("today.example.test",)
