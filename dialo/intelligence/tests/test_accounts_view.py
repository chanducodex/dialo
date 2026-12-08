"""Accounts: analysed meetings grouped by the customer's company, with MEDDICC, risks, people and a prep brief."""
from datetime import date, datetime, timedelta, timezone

import pytest

from dialo_intel.account_prep import prep_brief
from dialo_intel.accounts_view import (MeetingFact, account_name, action_key, action_rows, build_accounts, due_date,
                                       find_account, is_known, outside_domains, own_domains, sparkline,
                                       suggested_questions, trend_chart)
from dialo_intel.models import Analysis, MeetingRef, StoredAnalysis
from tests.test_analyze import SAMPLE

T0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
OWN = frozenset({"atlas.test"})
NAMES = {1: "Asha", 2: "Ben"}


def stored(meeting_id, *, days=0, owner=1, score=60, sentiment="neutral", sentiment_score=50, meddicc=None,
           risks=(), signals=(), per_speaker=(), next_steps=("Send pricing",), title=None, native=None,
           actions=None):
    payload = {**SAMPLE, "meddicc": {**SAMPLE["meddicc"], **(meddicc or {})},
               "lead_score": {"score": score, "reasons": ["why"]},
               "sentiment": {"overall": sentiment, "score": sentiment_score,
                             "per_speaker": [{"speaker": s, "label": label} for s, label in per_speaker]},
               "risk_flags": [{"flag": f, "quote": q} for f, q in risks],
               "buying_signals": [{"signal": s, "quote": q} for s, q in signals],
               "next_steps": list(next_steps),
               **({"action_items": [{"owner": "Atlas", "task": t, "due": d, "quote": "I will"} for t, d in actions]}
                  if actions is not None else {})}
    when = T0 + timedelta(days=days)
    return StoredAnalysis(meeting=MeetingRef(platform="teams", native_id=native or str(meeting_id), meeting_id=meeting_id,
                                             owner_id=owner, title=title or f"Meeting {meeting_id}", started_at=when),
                          transcript_source="whisper", analysis=Analysis.model_validate(payload), analyzed_at=when)


def row(meeting_id, *guests, owner=1):
    return {"id": meeting_id, "user_id": owner, "platform": "teams", "native_meeting_id": str(meeting_id),
            "data": {"attendees": [g if isinstance(g, dict) else {"email": g} for g in guests]}}


def fact(meeting_id, *guests, deal_id=None, **kwargs):
    return MeetingFact(stored=stored(meeting_id, **kwargs), row=row(meeting_id, *guests), deal_id=deal_id)


# ---- domains and names ------------------------------------------------------------------------------
def test_own_domains_come_from_settings_and_accounts_but_never_public_mail():
    assert own_domains(("atlas.test",), ["a@Atlas.test", "b@atlas-labs.test", "c@gmail.com"]) == {
        "atlas.test", "atlas-labs.test"}


def test_outside_domains_are_customer_companies_only():
    guests = row(1, "me@atlas.test", "sam@acme-health.test", "ana@Acme-Health.test", "joe@gmail.com",
                 {"email": "x@globex.test", "partstat": "declined"})
    assert outside_domains(guests, OWN) == ("acme-health.test",)


@pytest.mark.parametrize("domain, name", [("acme-health.test", "Acme Health"), ("northwind.co.uk", "Northwind"),
                                          ("globex.com", "Globex")])
def test_account_names_come_from_the_domain(domain, name):
    assert account_name(domain) == name


@pytest.mark.parametrize("text, known", [("", False), ("not stated", False), ("Unknown", False),
                                         ("Not discussed", False), ("None identified", False), ("N/A", False),
                                         ("VP Operations", True), ("Northwind's CFO", True)])
def test_empty_answers_dont_count_as_known(text, known):
    assert is_known(text) is known


# ---- one account ------------------------------------------------------------------------------------
def test_meetings_are_grouped_by_customer_company_newest_first():
    facts = [fact(6, "sam@acme-health.test", days=0), fact(7, "sam@acme-health.test", days=3),
             fact(8, "kim@globex.test", days=1), fact(9, "me@atlas.test", days=2)]
    accounts = build_accounts(facts, OWN, NAMES)
    assert [a.domain for a in accounts] == ["acme-health.test", "globex.test"]       # last met first
    acme = find_account(accounts, "acme-health.test")
    assert [m.stored.meeting.meeting_id for m in acme.meetings] == [7, 6]
    assert acme.owners == ("Asha",) and find_account(accounts, "nobody.test") is None


def test_meddicc_merges_the_latest_known_answer_per_letter_with_its_meeting():
    facts = [fact(6, "sam@acme-health.test", days=0, meddicc={"champion": "Sam Ortiz", "metrics": "Cut backlog 50%"}),
             fact(7, "sam@acme-health.test", days=3, meddicc={"champion": "not stated", "metrics": "Cut backlog 60%"})]
    acme = build_accounts(facts, OWN, NAMES)[0]
    letters = {l.key: l for l in acme.letters}
    assert letters["metrics"].text == "Cut backlog 60%" and letters["metrics"].meeting_id == 7
    assert letters["champion"].text == "Sam Ortiz" and letters["champion"].meeting_id == 6
    assert letters["competition"].text == "" and "Who else" in letters["competition"].question
    # SAMPLE also knows economic buyer and pain: 4 of 7
    assert acme.coverage == 4 and [l.letter for l in acme.letters] == list("MEDDICC")


def test_a_falling_score_or_a_negative_call_puts_the_account_at_risk():
    falling = build_accounts([fact(6, "s@acme.test", days=0, score=80), fact(7, "s@acme.test", days=2, score=55)],
                             OWN, NAMES)[0]
    assert falling.health.label == "At risk" and any("80" in r and "55" in r for r in falling.health.reasons)
    assert falling.lead_change == -25
    sour = build_accounts([fact(6, "s@acme.test", score=75, sentiment="negative")], OWN, NAMES)[0]
    assert sour.health.label == "At risk"
    fine = build_accounts([fact(6, "s@acme.test", score=70, meddicc={"champion": "Sam", "metrics": "x",
                                                                    "decision_process": "board"})], OWN, NAMES,
                          now=T0 + timedelta(days=1))[0]
    assert fine.health.label == "On track" and fine.health.tone == "good"


def test_trend_runs_oldest_to_newest():
    acme = build_accounts([fact(7, "s@acme.test", days=3, score=70, sentiment_score=80),
                           fact(6, "s@acme.test", days=0, score=50, sentiment_score=40)], OWN, NAMES)[0]
    assert [(p.lead, p.sentiment) for p in acme.trend] == [(50, 40), (70, 80)]


def test_risks_and_signals_are_deduplicated_newest_first_with_their_quotes():
    acme = build_accounts([fact(6, "s@acme.test", days=0, risks=[("Budget not confirmed", "no budget yet")]),
                           fact(7, "s@acme.test", days=2, risks=[("budget not confirmed", "still no budget"),
                                                                ("Competitor named", "we also talk to Globex")],
                                signals=[("Asked for pricing", "what does it cost?")])], OWN, NAMES)[0]
    assert [(r.label, r.quote, r.meeting_id) for r in acme.risks] == [
        ("budget not confirmed", "still no budget", 7), ("Competitor named", "we also talk to Globex", 7)]
    assert acme.top_risk == "budget not confirmed" and acme.signals[0].quote == "what does it cost?"


def test_stakeholders_are_the_customers_people_with_roles_and_sentiment():
    facts = [fact(6, {"email": "sam@acme.test", "name": "Sam Ortiz"}, {"email": "me@atlas.test", "name": "Asha"},
                  days=0, meddicc={"champion": "Sam Ortiz (Director)"}, per_speaker=[("Sam Ortiz", "positive")]),
             fact(7, {"email": "vp@acme.test", "name": "Lee Park"}, days=2,
                  meddicc={"economic_buyer": "Lee Park, VP Operations"})]
    people = {p.email: p for p in build_accounts(facts, OWN, NAMES)[0].stakeholders}
    assert set(people) == {"sam@acme.test", "vp@acme.test"}
    assert people["sam@acme.test"].role == "Champion" and people["sam@acme.test"].sentiment == "positive"
    assert people["vp@acme.test"].role == "Economic buyer" and people["vp@acme.test"].last_met == T0 + timedelta(days=2)


def test_deal_ids_used_for_hubspot_are_kept():
    acme = build_accounts([fact(6, "s@acme.test", deal_id="1234"), fact(7, "s@acme.test", days=1)], OWN, NAMES)[0]
    assert acme.deal_ids == ("1234",)


# ---- prep brief -------------------------------------------------------------------------------------
def test_prep_for_a_known_account_recaps_and_lists_gaps_and_risks():
    accounts = build_accounts([fact(6, "sam@acme.test", risks=[("Budget not confirmed", "no budget")])], OWN, NAMES)
    upcoming = row(20, {"email": "sam@acme.test", "name": "Sam"}, "new@acme.test", "me@atlas.test")
    upcoming = {**upcoming, "data": {**upcoming["data"], "title": "Acme follow-up",
                                     "scheduled_at": "2026-12-09T10:00:00Z"}}
    brief = prep_brief(upcoming, accounts, OWN)
    assert brief.account.domain == "acme.test" and not brief.first_meeting
    assert brief.last_summary.startswith("Acme Health") and [g.email for g in brief.guests] == ["sam@acme.test",
                                                                                                  "new@acme.test"]
    assert brief.guests[0].last_met is not None and brief.guests[1].last_met is None
    assert any("Recap" in step for step in brief.agenda) and any(g.key == "champion" for g in brief.gaps)
    assert brief.risks[0].label == "Budget not confirmed" and brief.action_items


def test_the_prep_brief_lives_in_account_prep_only():
    from dialo_intel import accounts_view
    assert not any(hasattr(accounts_view, name) for name in ("Guest", "Prep", "prep_brief"))


def test_prep_for_a_new_company_is_a_discovery_brief():
    brief = prep_brief(row(20, "kim@globex.test"), [], OWN)
    assert brief.first_meeting and brief.account is None and len(brief.gaps) == 7
    assert brief.guests[0].email == "kim@globex.test"


def test_prep_for_an_internal_meeting_says_so():
    brief = prep_brief(row(20, "me@atlas.test"), [], OWN)
    assert brief.guests == () and brief.internal


# ---- drawing ----------------------------------------------------------------------------------------
def test_sparkline_points_span_the_box():
    assert sparkline([0, 100], width=100, height=40) == "0.0,40.0 100.0,0.0"
    assert sparkline([50], width=100, height=40) == "50.0,20.0"
    assert sparkline([], width=100, height=40) == ""


# ---- prospect response and follow-ups ---------------------------------------------------------------
def test_prospect_sentiment_counts_only_customer_speakers_and_flags_a_drop():
    facts = [fact(6, "sam@acme.test", days=0, per_speaker=[("Sam Ortiz", "positive"), ("Asha Rao", "positive")]),
             fact(7, "sam@acme.test", days=4, per_speaker=[("Sam Ortiz", "negative"), ("Asha Rao", "positive")])]
    acme = build_accounts(facts, OWN, NAMES, colleagues=("Asha Rao",))[0]
    assert (acme.prospect.positive, acme.prospect.neutral, acme.prospect.negative) == (50, 0, 50)
    assert [p.score for p in acme.prospect.by_meeting] == [100, 0]                    # oldest first
    assert acme.prospect.dropped and acme.prospect.latest == "negative"
    assert any("Prospect sentiment dropped" in r for r in acme.health.reasons)


def test_no_prospect_voices_means_no_prospect_sentiment():
    acme = build_accounts([fact(6, "s@acme.test", per_speaker=[("Asha Rao", "positive")])], OWN, NAMES,
                          colleagues=("Asha Rao",))[0]
    assert acme.prospect.total == 0 and not acme.prospect.dropped and acme.prospect.latest == ""


def test_follow_ups_count_later_meetings_and_time_to_the_first_one():
    acme = build_accounts([fact(6, "s@acme.test", days=0), fact(7, "s@acme.test", days=4),
                           fact(8, "s@acme.test", days=9)], OWN, NAMES, now=T0 + timedelta(days=10))[0]
    assert acme.follow_ups == 2 and acme.days_to_follow_up == 4 and not acme.awaiting_follow_up


def test_a_single_old_meeting_is_waiting_for_a_follow_up():
    old = build_accounts([fact(6, "s@acme.test", days=0)], OWN, NAMES, now=T0 + timedelta(days=9))[0]
    assert old.follow_ups == 0 and old.days_to_follow_up is None and old.awaiting_follow_up == 9
    fresh = build_accounts([fact(6, "s@acme.test", days=0)], OWN, NAMES, now=T0 + timedelta(days=3))[0]
    assert fresh.awaiting_follow_up is None


def test_a_rerun_or_a_meeting_hours_later_is_the_same_visit_not_a_follow_up():
    rerun = fact(7, "s@acme.test", days=10 / 1440, native="6")              # the notetaker re-joined 10 minutes on
    same_day = fact(8, "s@acme.test", days=5 / 24)                           # another call 5 hours later
    acme = build_accounts([fact(6, "s@acme.test", days=0), rerun, same_day], OWN, NAMES,
                          now=T0 + timedelta(days=9))[0]
    assert acme.follow_ups == 0 and acme.days_to_follow_up is None and acme.awaiting_follow_up == 9
    later = build_accounts([fact(6, "s@acme.test", days=0), rerun, fact(9, "s@acme.test", days=3)], OWN, NAMES,
                           now=T0 + timedelta(days=9))[0]
    assert later.follow_ups == 1 and later.days_to_follow_up == 3 and later.awaiting_follow_up is None


@pytest.mark.parametrize("label, expected", [("positive", "positive"), ("Enthusiastic champion", "positive"),
                                             ("Rigorous but supportive; conditional on the model", "positive"),
                                             ("Skeptical about mapping accuracy", "negative"),
                                             ("Skeptical but engaged", "neutral"), ("neutral", "neutral"),
                                             ("negative", "negative")])
def test_free_text_sentiment_labels_are_read_as_positive_neutral_or_negative(label, expected):
    from dialo_intel.account_people import mood
    assert mood(label) == expected


@pytest.mark.parametrize("label, expected", [("not interested", "negative"), ("Not happy with pricing", "negative"),
                                             ("never really engaged", "negative"), ("isn't keen yet", "negative"),
                                             ("Wasn’t impressed by the demo", "negative"),
                                             ("don't seem interested", "negative"), ("not worried about cost", "positive"),
                                             ("Not happy with pricing; keen on the pilot", "neutral"),
                                             ("No objections, very positive", "positive")])
def test_a_negated_cue_word_reads_the_other_way(label, expected):
    from dialo_intel.account_people import mood
    assert mood(label) == expected


def test_colleagues_are_matched_on_their_full_name():
    from dialo_intel.account_people import is_colleague
    assert is_colleague("Ben Kumar", ["Ben Kumar"]) and is_colleague("ben kumar (Atlas)", ["Ben Kumar"])
    assert is_colleague("Asha R", ["Asha Rao"])                                  # first name and initial
    assert not is_colleague("Ben Smith (Globex CFO)", ["Ben Kumar"])            # a customer who shares his first name
    assert not is_colleague("Ben Smith (Globex CFO)", ["ben"])                  # a colleague known only as "ben"
    assert not is_colleague("Benjamin Ortiz", ["Ben Kumar"]) and not is_colleague("Kim", ["Ben Kumar"])
    assert is_colleague("José García (Atlas)", ["José García"]) and is_colleague("李雷", ["李雷"])
    assert is_colleague("Ana", ["ana.lopez"]) and not is_colleague("Ana Ruiz", ["ana.lopez"])   # named by email


def test_a_first_name_alone_is_a_colleague_unless_a_customer_guest_shares_it():
    from dialo_intel.account_people import is_colleague
    customer_ben = ("Ben Smith", "ben.smith@globex.test")
    assert is_colleague("Ben (host)", ["Ben Kumar"])                             # no customer Ben on the invite
    assert not is_colleague("Ben (host)", ["Ben Kumar"], customer_ben)
    assert not is_colleague("Ben (host)", ["Ben Kumar"], ("ben.smith@globex.test",))   # known by email only
    assert is_colleague("Ben", ["Ben Kumar"], customer_ben)                     # just a first name: nothing else to go on


def test_a_customer_sharing_a_colleagues_first_name_counts_as_the_prospect():
    facts = [fact(6, {"email": "ben@acme.test", "name": "Ben Ortiz"}, days=0,
                  per_speaker=[("Ben (Acme)", "Not happy with pricing"), ("Ben Kumar", "positive")])]
    acme = build_accounts(facts, OWN, NAMES, colleagues=("Ben Kumar",))[0]
    assert acme.prospect.total == 1 and acme.prospect.negative == 100


def test_the_account_name_comes_from_meeting_titles_when_they_spell_the_domain():
    named = build_accounts([fact(6, "s@northwindhealth.example", title="Northwind Health Plan · PRIME demo")],
                           OWN, NAMES)[0]
    assert named.name == "Northwind Health"
    plain = build_accounts([fact(6, "s@globex.example", title="Quarterly review")], OWN, NAMES)[0]
    assert plain.name == "Globex"


# ---- the trend chart --------------------------------------------------------------------------------
def trend_of(*scores, mood=None):
    facts = [fact(n, "s@acme.test", days=n, score=score, sentiment_score=(mood or scores)[n - 1])
             for n, score in enumerate(scores, start=1)]
    return build_accounts(facts, OWN, NAMES)[0].trend


def test_the_trend_chart_has_a_point_per_meeting_and_says_the_change_in_words():
    chart = trend_chart(trend_of(50, 58, 62))
    lead = chart.series[0]
    assert lead.key == "lead" and [p.value for p in lead.points] == [50, 58, 62] and lead.latest == 62
    assert lead.words == "Lead score up 12 since the first call"
    assert [p.x for p in lead.points] == sorted(p.x for p in lead.points)
    assert lead.points[2].y < lead.points[0].y                              # higher score, higher on the page
    assert all(0 <= p.x <= chart.width and 0 <= p.y <= chart.height for s in chart.series for p in s.points)
    assert chart.series[1].key == "mood" and chart.series[1].words.startswith("Sentiment ")


def test_the_trend_chart_words_for_a_fall_and_for_no_change():
    assert trend_chart(trend_of(80, 55)).series[0].words == "Lead score down 25 since the first call"
    flat = trend_chart(trend_of(60, 60))
    assert flat.series[0].words == "Lead score unchanged at 60 since the first call"
    assert flat.series[0].points[0].y == flat.series[0].points[1].y                # and nothing divides by zero


def test_a_small_change_still_shows_on_the_chart_instead_of_a_flat_line():
    chart = trend_chart(trend_of(60, 66))
    ys = [p.y for p in chart.series[0].points]
    assert ys[0] - ys[1] > chart.height * 0.15


def test_the_latest_value_labels_never_sit_on_top_of_each_other():
    chart = trend_chart(trend_of(60, 62, mood=[60, 61]))
    lead, mood = chart.series
    assert abs(lead.label_y - mood.label_y) >= 11


def test_one_meeting_has_no_trend_to_draw():
    assert trend_chart(trend_of(60)) is None


# ---- suggested questions ----------------------------------------------------------------------------
def test_suggested_questions_come_from_risks_next_steps_and_competitors():
    account = build_accounts([fact(6, "s@acme.test", risks=[("Budget not confirmed", "no budget")],
                                   meddicc={"competition": "Evaluating CAQH ProView"},
                                   next_steps=("Book demo with VP Ops",))], OWN, NAMES)[0]
    found = suggested_questions(account)
    assert len(found) == 3
    assert "Budget not confirmed" in found[0].question and found[0].label.startswith("Risk")
    assert "Book demo with VP Ops" in found[1].question and found[1].label.startswith("Next step")
    assert "CAQH ProView" in found[2].question and found[2].label.startswith("Competition")


def test_suggested_questions_use_only_the_data_there_is_and_stay_short():
    account = build_accounts([fact(6, "s@acme.test", next_steps=("x" * 900,))], OWN, NAMES)[0]
    found = suggested_questions(account)
    assert 1 <= len(found) <= 3 and found[0].label.startswith("Next step")
    assert all(len(s.question) <= 300 and len(s.label) <= 70 for s in found)
    assert any("Acme" in s.question for s in found)                         # fillers name the account


# ---- action items: due dates, order and done --------------------------------------------------------
WED = date(2026, 12, 2)


@pytest.mark.parametrize("said,expected", [
    ("2026-12-04", date(2026, 12, 4)), ("Friday", date(2026, 12, 4)), ("by Friday", date(2026, 12, 4)),
    ("Wednesday", date(2026, 12, 9)), ("Dec 9", date(2026, 12, 9)), ("9 December", date(2026, 12, 9)),
    ("December 9th, 2027", date(2027, 12, 9)), ("tomorrow", date(2026, 12, 3)), ("today", WED),
    ("within the hour", WED), ("1 Dec", date(2026, 12, 1)),
    ("", None), ("not stated", None), ("soon", None), ("Feb 30", None)])
def test_due_dates_are_read_from_the_words_said_in_the_call(said, expected):
    assert due_date(said, WED) == expected


def test_a_month_and_day_without_a_year_means_the_next_one_after_the_meeting():
    assert due_date("Jan 5", date(2026, 12, 20)) == date(2027, 1, 5)


def test_open_overdue_items_come_first_then_dated_then_undated_and_done_last():
    mixed = [("Send contract", "2026-12-03"), ("Book demo", "2026-12-20"), ("Share deck", ""),
             ("Old thing", "2026-11-30"), ("Call back", "2026-12-01")]
    account = build_accounts([fact(6, "s@acme.test", actions=mixed)], OWN, NAMES)[0]
    meeting, items = account.latest, [i for _m, i in account.action_items]
    done = frozenset({action_key(meeting, items[3])})                       # "Old thing" is done
    rows = action_rows(account, done, date(2026, 12, 10))
    assert [r.item.task for r in rows] == ["Call back", "Send contract", "Book demo", "Share deck", "Old thing"]
    assert [r.overdue for r in rows] == [True, True, False, False, False]    # a done item is never overdue
    assert [r.done for r in rows] == [False, False, False, False, True]


def test_an_action_item_key_is_stable_and_tells_items_and_meetings_apart():
    account = build_accounts([fact(6, "s@acme.test", actions=[("Send proposal", "Friday"), ("Send deck", "")]),
                              fact(7, "s@acme.test", days=2, actions=[("Send proposal", "Friday")])], OWN, NAMES)[0]
    (m1, a), (m2, b), (m3, c) = account.action_items
    keys = {action_key(m, i) for m, i in account.action_items}
    assert len(keys) == 3 and action_key(m1, a) == action_key(m1, a)
    assert all(len(k) == 16 and k.isalnum() for k in keys)
