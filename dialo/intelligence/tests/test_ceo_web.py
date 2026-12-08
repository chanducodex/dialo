"""The CEO section of /analytics: calls, hours, follow-ups and prospect sentiment, per rep, with privacy."""
from datetime import datetime, timedelta, timezone
from html import unescape

import pytest

from dialo_intel.models import Analysis, MeetingRef, StoredAnalysis
from dialo_intel.private_store import PrivateStore
from tests.fakes import World
from tests.test_analytics_view import SAMPLE

ADMIN, ASHA, BEN = "admin@atlas.test", "asha.rao@atlas.test", "ben.kumar@atlas.test"


def add(world, mid, email, *, days_ago, guest, minutes=30, moods=(("Sam Lee", "positive"),), title=None):
    owner = world.accounts.users.by_email(email)
    start = datetime.now(timezone.utc) - timedelta(days=days_ago)
    data = {**SAMPLE, "sentiment": {"overall": "positive", "score": 60,
                                    "per_speaker": [{"speaker": s, "label": l} for s, l in moods]}}
    world.service.store.save(StoredAnalysis(
        meeting=MeetingRef(platform="teams", native_id=str(mid), meeting_id=mid, owner_id=owner.engine_user_id,
                           title=title or f"Call {mid}", started_at=start, ended_at=start + timedelta(minutes=minutes)),
        transcript_source="whisper", analysis=Analysis.model_validate(data), analyzed_at=start))
    world.service.store.remember_meetings([{
        "id": mid, "user_id": owner.engine_user_id, "platform": "teams", "native_meeting_id": str(mid),
        "status": "completed", "data": {"attendees": [{"email": email}, {"email": guest}]}}])


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    for email in (ADMIN, ASHA, BEN):
        w.sign_in(email)
    add(w, 301, ASHA, days_ago=25, guest="sam@northwind.test", minutes=60, title="Northwind discovery")
    add(w, 302, ASHA, days_ago=20, guest="sam@northwind.test", moods=(("Sam Lee", "frustrated"),),
        title="Northwind pricing")
    add(w, 303, BEN, days_ago=12, guest="kim@globex.test", minutes=45, title="Globex intro")
    add(w, 304, BEN, days_ago=3, guest="li@initech.test", moods=(("Li", "keen"), ("asha.rao", "positive")),
        title="Initech demo")
    return w


def page(world, email, url="/analytics"):
    return unescape(world.client(email).get(url).text)


def test_leaders_see_the_ceo_strip_and_the_three_tables(world):
    html = page(world, ADMIN)
    for words in ("Calls", "Customer hours", "Follow-up rate", "Prospect sentiment", "Deals at risk",
                  "Calls and hours by rep", "Follow-ups by rep", "How prospects responded", "Call quality"):
        assert words in html, words
    calls = html.split("Calls and hours by rep", 1)[1].split("Follow-ups by rep", 1)[0]
    assert "asha.rao" in calls and "ben.kumar" in calls and "1.5 h" in calls      # Asha: 60 + 30 minutes


def test_waiting_accounts_and_cooling_prospects_are_listed(world):
    html = page(world, ADMIN)
    waiting = html.split("Accounts with no follow-up", 1)[1].split("Prospects cooling", 1)[0]
    assert "Globex" in waiting and "12 days ago" in waiting and "Northwind" not in waiting
    cooling = html.split("Prospects cooling", 1)[1].split("</table>", 1)[0]
    assert "Northwind" in cooling and "positive 100 → " in cooling and "negative 0" in cooling


def test_numbers_click_through_to_their_meetings(world):
    browser = world.client(ADMIN)
    asha = world.accounts.users.by_email(ASHA).id
    customer = unescape(browser.get(f"/analytics/meetings?rep={asha}&metric=customer").text)
    assert "Customer calls" in customer and "Northwind discovery" in customer and "Northwind pricing" in customer
    follow = unescape(browser.get(f"/analytics/meetings?rep={asha}&metric=follow_up").text)
    assert "Follow-up calls" in follow and "Northwind pricing" in follow and "Northwind discovery" not in follow


def test_the_calls_table_sorts_and_ignores_unknown_sorts(world):
    browser = world.client(ADMIN)
    table = lambda url: unescape(browser.get(url).text).split("Calls and hours by rep", 1)[1].split("</table>", 1)[0]
    longest = table("/analytics?csort=length")                     # Asha averages 45 min, Ben 38
    assert longest.index("asha.rao") < longest.index("ben.kumar") and "ceo-on" in longest
    assert browser.get("/analytics?csort=everything").status_code == 200


def test_reps_see_only_their_own_numbers(world):
    html = page(world, BEN, f"/analytics/rep/{world.accounts.users.by_email(BEN).id}")
    assert "Prospect sentiment" in html and "Globex" in html and "Northwind" not in html
    assert world.client(BEN).get(f"/analytics/rep/{world.accounts.users.by_email(ASHA).id}").status_code == 403


def test_other_peoples_private_meetings_stay_out_of_the_team_numbers(world, tmp_path):
    ben = world.accounts.users.by_email(BEN)
    PrivateStore(tmp_path / "dialo.db").set_private(303, private=True, owner_engine_id=ben.engine_user_id,
                                                    by_user_id=ben.id)
    html = page(world, ADMIN)
    assert "Globex" not in html                       # neither in the waiting list nor anywhere else
    assert "Globex" in page(world, BEN, f"/analytics/rep/{ben.id}")      # the owner still counts it
