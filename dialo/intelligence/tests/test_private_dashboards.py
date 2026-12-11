"""Private meetings stay out of leaders' dashboards (Analytics and Accounts), but stay in the rep's own views."""
from datetime import datetime, timedelta, timezone
from html import unescape

import pytest

from dialo_intel.private_store import PrivateStore
from dialo_intel.stats_store import week_of
from tests.fakes import World
from tests.test_accounts_web import analysed, engine_row

ADMIN, REP = "admin@atlas.test", "rita@atlas.test"


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, rows=[])
    w.client(ADMIN)                                            # the first sign-in is the admin
    admin = w.accounts.users.by_email(ADMIN)
    rep = w.accounts.invite(admin, REP, "member")
    rows = [engine_row(30, "ceo@globex.test", REP, owner=rep.engine_user_id, days_ago=1),
            engine_row(31, "buyer@initech.test", REP, owner=rep.engine_user_id, days_ago=2)]
    w.service.store.remember_meetings(rows)
    w.service.store.save(analysed(30, days_ago=1, title="Globex board matter", owner=rep.engine_user_id))
    w.service.store.save(analysed(31, days_ago=2, title="Initech pricing", owner=rep.engine_user_id))
    PrivateStore(w.settings.data_dir / "dialo.db").set_private(30, private=True, owner_engine_id=rep.engine_user_id,
                                                               by_user_id=rep.id)
    return w


def test_a_private_meeting_is_left_out_of_the_leaders_numbers(world):
    admin = world.client(ADMIN)
    behind = unescape(admin.get("/analytics/meetings?days=30").text)
    assert "Initech pricing" in behind and "Globex board matter" not in behind
    accounts = unescape(admin.get("/accounts").text)
    assert "Initech" in accounts and "Globex" not in accounts
    assert admin.get("/accounts/globex.test").status_code == 404


def test_the_rep_still_sees_their_own_private_meeting(world):
    rep = world.client(REP)
    behind = unescape(rep.get("/analytics/meetings?days=30").text)
    assert "Globex board matter" in behind and "Initech pricing" in behind
    assert "Globex" in unescape(rep.get("/accounts").text)


def test_a_private_meeting_stays_out_of_a_leaders_prep_email(world):
    # The admin has a meeting coming up with Globex: the prep brief must not draw on the rep's private Globex meeting,
    # neither in the email Dialo sends nor in the preview.
    from dialo_intel.notify import Brand
    from dialo_intel.prep_emails import PrepEmails
    admin = world.accounts.users.by_email(ADMIN)
    upcoming = engine_row(40, "ceo@globex.test", ADMIN, status="scheduled", days_ago=-1, owner=admin.engine_user_id)
    prep = PrepEmails(world.service, world.accounts, world.settings, Brand("https://dialo.example.test"))
    email = prep.email(admin, upcoming, "24h")
    text = unescape(email.html if email else "")
    assert "Globex board matter" not in text and "Globex board matter" not in str(prep.brief(admin, upcoming))


def test_the_rep_still_gets_their_private_meeting_in_their_own_prep(world):
    from dialo_intel.notify import Brand
    from dialo_intel.prep_emails import PrepEmails
    rep = world.accounts.users.by_email(REP)
    upcoming = engine_row(41, "ceo@globex.test", REP, status="scheduled", days_ago=-1, owner=rep.engine_user_id)
    prep = PrepEmails(world.service, world.accounts, world.settings, Brand("https://dialo.example.test"))
    assert "Globex board matter" in str(prep.brief(rep, upcoming))


def test_the_shared_weekly_history_never_holds_a_private_meeting(world):
    # A leader who was part of a private meeting sees it, but the weekly history every leader shares must not count it
    from dialo_intel.share_store import ShareStore
    from dialo_intel.stats_store import StatsStore
    admin = world.accounts.users.by_email(ADMIN)
    rep = world.accounts.users.by_email(REP)
    ShareStore(world.settings.data_dir / "dialo.db").grant(30, user_id=admin.id, owner_id=rep.engine_user_id,
                                                           granted_by=rep.id, now=datetime.now(timezone.utc))
    world.service.store.save(analysed(32, days_ago=0, title="This week", owner=rep.engine_user_id))
    world.service.store.save(analysed(30, days_ago=0, title="Globex board matter", owner=rep.engine_user_id))
    assert world.client(ADMIN).get("/analytics").status_code == 200
    (_, week), = StatsStore(world.settings.data_dir / "dialo.db").snapshots("team", limit=1)
    # meeting 32, plus the fixture's meeting 31 (two days ago) when that day falls in this week; never private 30
    today = datetime.now(timezone.utc).date()
    earlier_this_week = week_of(today - timedelta(days=2)) == week_of(today)
    assert week["meetings"] == 1 + int(earlier_this_week)
