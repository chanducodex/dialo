"""Home, "your day": the greeting, today's calls, what needs attention, and the week so far."""
from datetime import date, datetime, timedelta, timezone
from html import unescape
from types import SimpleNamespace

import pytest

from dialo_intel.user_tz import server_zone      # the page's 'today' is the reader's (here the server's) day
from dialo_intel import home_view as view
from dialo_intel.followup_store import SENT, FollowUpStore
from dialo_intel.models import Analysis, MeetingRef, StoredAnalysis
from tests.fakes import ORIGIN, ROW, World
from tests.test_analyze import SAMPLE

ADMIN = "admin@example.test"
NOW = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)


def report(meeting_id=7, days_ago=1, score=80, sentiment="positive", risks=True, kind="discovery", owner=1, now=None,
           actions=None):
    data = {**SAMPLE, "meeting_type": kind, "lead_score": {"score": score, "reasons": ["x"]},
            "sentiment": {**SAMPLE["sentiment"], "overall": sentiment},
            "risk_flags": SAMPLE["risk_flags"] if risks else []}
    if actions is not None:
        data["action_items"] = [{"owner": o, "task": t, "due": d, "quote": "said so"} for o, t, d in actions]
    when = (now or NOW) - timedelta(days=days_ago)
    return StoredAnalysis(meeting=MeetingRef(platform="teams", native_id=str(meeting_id), meeting_id=meeting_id,
                                             owner_id=owner, title=f"Call {meeting_id}", started_at=when),
                          transcript_source="whisper", analysis=Analysis.model_validate(data), analyzed_at=when)


@pytest.mark.parametrize("hour, words", [(6, "Good morning"), (13, "Good afternoon"), (17, "Good evening"),
                                         (21, "Good evening"), (2, "Hello"), (23, "Hello")])
def test_the_greeting_follows_the_clock(hour, words):
    assert view.greeting(NOW.replace(hour=hour)) == words


@pytest.mark.parametrize("name, first", [("jane.doe", "Jane"), ("Asha Rao", "Asha"), ("", "there")])
def test_first_names(name, first):
    assert view.first_name(name) == first


@pytest.mark.parametrize("offset, label", [(timedelta(hours=8), "GMT+8"), (timedelta(hours=5, minutes=30), "GMT+5:30"),
                                           (timedelta(0), "GMT"), (timedelta(hours=-4), "GMT-4")])
def test_the_time_zone_reads_like_gmt(offset, label):
    assert view.gmt_label(NOW.astimezone(timezone(offset))) == label


def test_attention_ranks_negative_low_and_risky_customer_meetings():
    found = view.attention([report(1, score=90, risks=False), report(2, score=30, sentiment="negative"),
                            report(3, score=85), report(4, kind="internal", score=10),
                            report(5, days_ago=40, score=10)], NOW)
    assert [f.stored.meeting.meeting_id for f in found] == [2, 3]
    assert "negative sentiment" in found[0].reason and "lead score 30" in found[0].reason


def test_the_week_counts_only_the_last_seven_days():
    stats = view.week([report(1, score=80), report(2, score=60, sentiment="neutral"), report(3, days_ago=9)], NOW)
    assert (stats.meetings, stats.average_score, stats.positive_share) == (2, 70, 50)
    assert stats.open_actions == 2 * len(SAMPLE["action_items"])
    assert view.week([], NOW) == view.Week(0, None, None, 0)


def test_today_and_later_split_by_the_local_date():
    local = NOW.astimezone(timezone(timedelta(hours=8)))
    items = [{"at": NOW + timedelta(hours=2)}, {"at": NOW + timedelta(days=1)}, {"at": None}]
    today, later = view.split_today(items, local)
    assert today == [items[0]] and later == [items[1]]


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_signing_in_lands_on_home(world):
    browser = world.client()
    done = browser.post("/login", data={"email": ADMIN, "password": world.PASSWORD, "setup_code": world.code()},
                        headers=ORIGIN, follow_redirects=False)
    assert done.headers["location"] == "/home"


def test_home_greets_offers_ask_and_asks_for_the_calendar(world):
    page = unescape(world.client(ADMIN).get("/home").text)
    assert "your day is ready" in page and "Admin," in page
    assert 'action="/ask"' in page and "Which deals need my attention" not in page      # no canned chips any more
    assert "Connect your calendar" in page and "No meeting reports yet" in page


def test_home_lists_todays_calls_and_recent_reports(world):
    soon = datetime.now(timezone.utc) + timedelta(minutes=30)
    world.operator_engine.rows = [ROW, dict(ROW, id=9, status="scheduled", start_time=None, end_time=None,
                                            data={"scheduled_at": soon.isoformat(), "title": "Acme pricing call",
                                                  "calendar_managed": True})]
    world.operator_engine.calendar_config = {**world.operator_engine.calendar_config, "ics_url_set": True}
    browser = world.client(ADMIN)
    world.service.store.save(report(6, days_ago=0, score=35, sentiment="negative").model_copy(
        update={"meeting": MeetingRef(platform="teams", native_id="2908", meeting_id=6, owner_id=1,
                                      title="Globex renewal", started_at=datetime.now(timezone.utc))}))
    page = unescape(browser.get("/home").text)
    assert "Acme pricing call" in page and "1 call left today" in page
    assert "Globex renewal" in page and "negative sentiment" in page


# ---- the calendar status line ----------------------------------------------------------------------------
def test_the_status_is_green_only_when_a_calendar_is_connected_and_auto_join_is_on():
    watching = view.calendar_status(connected=True, auto_join=True, can_connect=True, bot_name="Dialo")
    assert (watching.tone, watching.text) == ("ok", "Dialo is watching your calendar") and watching.href == ""
    not_connected = view.calendar_status(connected=False, auto_join=True, can_connect=True, bot_name="Dialo")
    assert not_connected.tone == "warn" and "Not watching your calendar" in not_connected.text
    assert (not_connected.href, not_connected.link_text) == ("/calendar", "Connect it")
    manual = view.calendar_status(connected=True, auto_join=False, can_connect=True, bot_name="Dialo")
    assert manual.tone == "warn" and "only the meetings you switch on" in manual.text and manual.href == "/calendar"


def test_someone_without_a_calendar_gets_no_calendar_claim_at_all():
    assert view.calendar_status(connected=False, auto_join=False, can_connect=False, bot_name="Dialo") is None


# ---- due dates said in a call ----------------------------------------------------------------------------
TUESDAY = date(2026, 12, 8)


@pytest.mark.parametrize("said, due", [
    ("Friday", date(2026, 12, 11)), ("by Friday", date(2026, 12, 11)), ("next Friday", date(2026, 12, 18)),
    ("Tuesday", date(2026, 12, 15)), ("tomorrow", date(2026, 12, 9)), ("Today", TUESDAY),
    ("within the hour", TUESDAY), ("ASAP", TUESDAY), ("end of day", TUESDAY),
    ("2026-12-15", date(2026, 12, 15)), ("Dec 15", date(2026, 12, 15)), ("15 December", date(2026, 12, 15)),
    ("December 15th", date(2026, 12, 15)), ("Jan 5", date(2027, 1, 5)), ("Nov 20", date(2026, 11, 20)),
    ("next week", date(2026, 12, 15)), ("end of the week", date(2026, 12, 11)), ("in 3 days", date(2026, 12, 11)),
    ("in 2 weeks", date(2026, 12, 22)), ("not stated", None), ("", None), ("Q2", None),
    ("when budget is approved", None)])
def test_a_spoken_due_date_becomes_a_real_date_or_none(said, due):
    assert view.parse_due(said, TUESDAY) == due


# ---- my open promises ------------------------------------------------------------------------------------
def promises_of(analyses, owner_id=1, name="Asha Rao", limit=5):
    return view.promises(analyses, owner_id, name, NOW.date(), limit)


def test_promises_are_my_own_seller_side_items_overdue_first():
    mine = report(1, days_ago=10, actions=[
        ("Atlas", "Send proposal", "Friday"),                       # said on 28 Nov: Fri 4 Dec, overdue
        ("Asha Rao (Atlas)", "Book the demo", "2026-12-15"),
        ("Sam (Acme Health)", "Share the CAQH export", "Monday"),   # the customer's promise
        ("Ben Kumar (Atlas)", "Update the CRM", "Friday"),          # a colleague's promise
        ("Atlas", "Write the security answers", "")])
    found = promises_of([mine])
    assert [p.item.task for p in found] == ["Send proposal", "Book the demo", "Write the security answers"]
    assert [p.overdue for p in found] == [True, False, False]
    assert found[0].due == date(2026, 12, 4) and found[0].label == "Overdue by 4 days"
    assert found[1].label == "Due Tue 15 Dec" and found[2].label == "No date"
    assert found[0].meeting_id == 1


def test_promises_leave_out_colleagues_meetings_and_old_ones_and_cap_at_five():
    colleagues = report(2, days_ago=3, owner=2, actions=[("Atlas", "Not mine", "tomorrow")])
    old = report(3, days_ago=45, actions=[("Atlas", "Ancient", "Friday")])
    many = report(4, days_ago=2, actions=[("Atlas", f"Task {n}", f"2026-12-{10 + n}") for n in range(8)])
    found = promises_of([colleagues, old, many])
    assert [p.item.task for p in found] == [f"Task {n}" for n in range(5)]


def test_promises_sort_the_most_overdue_first_then_soonest_then_undated():
    r = report(1, days_ago=1, actions=[("Atlas", "undated", ""), ("Atlas", "later", "2026-12-20"),
                                        ("Atlas", "late a bit", "2026-12-07"), ("Atlas", "very late", "2026-12-01"),
                                        ("Atlas", "soon", "2026-12-09")])
    assert [p.item.task for p in promises_of([r])] == ["very late", "late a bit", "soon", "later", "undated"]


def test_a_promise_due_today_or_tomorrow_reads_that_way():
    r = report(1, days_ago=1, actions=[("Atlas", "a", "2026-12-08"), ("Atlas", "b", "2026-12-09")])
    assert [p.label for p in promises_of([r])] == ["Due today", "Due tomorrow"]


# ---- next best actions -----------------------------------------------------------------------------------
def test_an_overdue_promise_is_an_action_that_opens_its_meeting():
    r = report(5, days_ago=10, actions=[("Atlas", "Send proposal", "Friday"), ("Atlas", "Book demo", "Thursday")])
    found = view.overdue_actions(promises_of([r]))
    assert len(found) == 1 and found[0].kind == "overdue" and found[0].href == "/meetings/5"
    assert "Book demo" in found[0].text and "1 more" in found[0].detail    # the most overdue one
    assert view.overdue_actions(promises_of([report(5, actions=[("Atlas", "x", "2026-12-20")])])) == []


def test_recent_customer_calls_with_no_follow_up_sent_offer_the_draft():
    calls = [report(1, days_ago=1), report(2, days_ago=1, kind="internal"), report(3, days_ago=9),
             report(4, days_ago=2), report(8, days_ago=0)]
    found = view.follow_up_actions(calls, sent_ids={4}, now=NOW)
    assert [a.href for a in found] == ["/emails/customer/8", "/emails/customer/1"]       # newest first
    assert all(a.kind == "follow-up" and "Call" in a.text for a in found)


def account(domain="acme.example", name="Acme", days=20, deals=("d1",)):
    return SimpleNamespace(domain=domain, name=name, deal_ids=deals, last_met=NOW - timedelta(days=days))


def test_a_quiet_account_with_a_deal_is_worth_a_nudge():
    found = view.quiet_account_actions([account(), account("b.example", "Bee", days=3),
                                        account("c.example", "Cee", deals=()),
                                        account("d.example", "Dee", days=400)], NOW)
    assert [a.href for a in found] == ["/accounts/acme.example"]
    assert "Acme" in found[0].text and "20 days" in found[0].detail


def test_stuck_meetings_are_analysing_failed_or_never_joined():
    rows = [dict(ROW, id=1), dict(ROW, id=2), dict(ROW, id=3),
            dict(ROW, id=4, status="failed", end_time=(NOW - timedelta(hours=2)).isoformat(), start_time=None),
            dict(ROW, id=5),
            dict(ROW, id=6, status="failed", end_time=(NOW - timedelta(days=9)).isoformat(), start_time=None)]
    stuck = view.stuck_meetings(rows, analysed={5}, busy={1}, failures={2: "boom", 5: "old"}, now=NOW)
    assert [(s.meeting_id, s.state) for s in stuck] == [(1, "analysing"), (2, "failed"), (4, "no-recording")]


def test_stuck_meetings_make_actions():
    stuck = [view.Stuck(1, "Call one", "analysing"), view.Stuck(2, "Call two", "failed"),
             view.Stuck(4, "Call four", "no-recording"), view.Stuck(9, "Call nine", "no-recording")]
    found = view.stuck_actions(stuck)
    assert [(a.kind, a.href) for a in found] == [("failed", "/meetings/2"), ("analysing", "/meetings/1"),
                                                 ("no-recording", "/meetings/4")]
    assert "2 recordings" in found[2].text


def test_next_actions_keep_the_priority_order_and_cap_at_four():
    r = report(5, days_ago=10, actions=[("Atlas", "Send proposal", "Friday")])
    found = view.next_actions(overdue=view.overdue_actions(promises_of([r])),
                              follow_ups=view.follow_up_actions([report(1, days_ago=1), report(2, days_ago=1),
                                                                 report(3, days_ago=1)], set(), NOW),
                              quiet=view.quiet_account_actions([account()], NOW),
                              stuck=view.stuck_actions([view.Stuck(9, "x", "failed")]))
    assert [a.kind for a in found] == ["overdue", "follow-up", "follow-up", "quiet"]
    assert view.next_actions([], [], [], []) == []


# ---- the page --------------------------------------------------------------------------------------------
def home_for(world, calendar=True, rule=None):
    browser = world.client(ADMIN)
    if calendar:
        world.operator_engine.calendar_config = {**world.operator_engine.calendar_config, "ics_url_set": True}
    if rule:
        world.planner.plans.set_rule(world.accounts.users.by_email(ADMIN).id, rule)
    return lambda: unescape(browser.get("/home").text)


def test_home_does_not_claim_to_watch_a_calendar_that_is_not_connected(world):
    page = home_for(world, calendar=False)()
    assert "is watching your calendar" not in page
    assert "Not watching your calendar" in page and 'href="/calendar"' in page
    assert 'class="live-dot warn"' in page


def test_home_says_watching_only_when_connected_with_auto_join_on(world):
    page = home_for(world, calendar=True)()
    assert "is watching your calendar" in page and 'class="live-dot"' in page


def test_home_is_amber_when_the_calendar_is_connected_but_only_manual_meetings_are_recorded(world):
    page = home_for(world, calendar=True, rule="manual")()
    assert "is watching your calendar" not in page and "only the meetings you switch on" in page
    assert 'class="live-dot warn"' in page


def test_home_with_nothing_to_do_is_calm(world):
    world.operator_engine.rows = []
    page = home_for(world)()
    assert "Next best actions" in page and "all caught up" in page
    assert "My open promises" in page and "No open promises" in page


def test_home_lists_next_best_actions_and_my_promises(world):
    now = datetime.now(timezone.utc)
    world.operator_engine.rows = []
    world.service.store.save(report(7, days_ago=1, now=now, actions=[
        ("Atlas", "Send proposal", (now.astimezone(server_zone()) - timedelta(days=3)).date().isoformat()),
        ("Sam (Acme Health)", "Share the CAQH export", "tomorrow")]))
    world.service.store.save(report(8, days_ago=1, now=now, owner=2, actions=[("Atlas", "Colleague task", "")]))
    page = home_for(world)()
    assert 'href="/meetings/7"' in page and 'href="/emails/customer/7"' in page
    assert "Send proposal" in page and "Overdue by 3 days" in page
    assert "Share the CAQH export" not in page and "Colleague task" not in page
    assert 'href="/emails/customer/8"' not in page                 # a colleague's call is theirs to follow up
    assert "all caught up" not in page


def test_home_hides_a_follow_up_the_rep_marked_as_sent(world):
    now = datetime.now(timezone.utc)
    world.operator_engine.rows = []
    world.service.store.save(report(7, days_ago=1, now=now, actions=[]))
    page = home_for(world)
    assert 'href="/emails/customer/7"' in page()
    FollowUpStore(world.settings.data_dir / "dialo.db").mark_follow_up(7, SENT, 1)     # sent from the rep's mail app
    assert 'href="/emails/customer/7"' not in page()


def test_home_flags_a_meeting_whose_analysis_failed(world):
    world.service.last_error[6] = "Claude timed out"
    page = home_for(world)()
    assert 'href="/meetings/6"' in page and "Analysis failed" in page
