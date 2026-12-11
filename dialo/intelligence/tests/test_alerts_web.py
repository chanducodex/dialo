"""The pages: a person's Teams channel on Profile, the admin's Deal warnings and Teams page, and warnings on Accounts,
an account and the Dashboard, each built only from meetings the reader may see."""
from datetime import timedelta
from html import unescape
from urllib.parse import unquote_plus

import pytest

from dialo_intel import teams_post
from dialo_intel.deal_alert_store import DealAlertStore, load_settings
from dialo_intel.notifications_store import NotificationStore
from dialo_intel.settings_store import SettingsStore
from dialo_intel.teams_post import TEAM, PostResult, TeamsChannels, personal
from tests.alerts_world import (ADMIN, ANA, BOSS, FLOW, NOW, SAM, TEAM_FLOW, acme_meeting, make_private, make_world,
                                person)
from tests.fakes import ORIGIN


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = make_world(tmp_path)
    w.posted = []

    def fake_post(url, card, **_options):
        w.posted.append((url, card))
        return PostResult(True, 202, "Posted: Teams answered 202.")
    monkeypatch.setattr(teams_post, "post_card", fake_post)
    return w


def channels(world):
    return TeamsChannels(world.settings.data_dir / "dialo.db")


def banner(response) -> str:
    return unquote_plus(response.headers.get("location", ""))


# ---- Profile: a person's own channel ---------------------------------------------------------------------------
def test_a_person_saves_their_teams_channel_and_sees_only_its_label_afterwards(world):
    sam = world.client(SAM)
    saved = sam.post("/profile/teams", data={"url": FLOW}, headers=ORIGIN, follow_redirects=False)
    assert "Teams channel saved" in banner(saved)
    assert channels(world).url(personal(person(world, SAM).id)) == FLOW
    page = unescape(sam.get("/profile").text)
    assert "prod-27.westeurope.logic.azure.com" in page and "SamsSecretSig" not in page and "/workflows/" not in page
    audit = [row for row in world.accounts.users.audit(50) if row["action"] == "saved a Teams channel"]
    assert audit and all("SamsSecretSig" not in str(row) for row in audit)


@pytest.mark.parametrize("url", ["https://evil.example/hook", "http://prod-27.westeurope.logic.azure.com/x", ""])
def test_only_a_teams_workflow_link_is_accepted(world, url):
    refused = world.client(SAM).post("/profile/teams", data={"url": url}, headers=ORIGIN, follow_redirects=False)
    assert "Teams workflow link" in banner(refused) and channels(world).owners() == []


def test_a_person_can_send_a_test_and_remove_their_channel(world):
    sam = world.client(SAM)
    sam.post("/profile/teams", data={"url": FLOW}, headers=ORIGIN)
    tested = sam.post("/profile/teams/test", headers=ORIGIN, follow_redirects=False)
    assert "Test posted" in banner(tested) and [url for url, _card in world.posted] == [FLOW]
    sam.post("/profile/teams/remove", headers=ORIGIN)
    assert channels(world).owners() == []
    nothing = sam.post("/profile/teams/test", headers=ORIGIN, follow_redirects=False)
    assert "Save a Teams workflow link first" in banner(nothing) and len(world.posted) == 1


def test_a_person_chooses_whether_deal_warnings_are_emailed(world):
    sam = world.client(SAM)
    sam.post("/profile/deal-warnings", data={}, headers=ORIGIN)
    assert DealAlertStore(world.settings.data_dir / "dialo.db").emails_wanted(person(world, SAM).id) is False
    sam.post("/profile/deal-warnings", data={"emails": "on"}, headers=ORIGIN)
    assert DealAlertStore(world.settings.data_dir / "dialo.db").emails_wanted(person(world, SAM).id) is True


# ---- the admin's page --------------------------------------------------------------------------------------------
def test_the_admin_page_is_for_admins_only(world):
    assert world.client(SAM).get("/settings/alerts").status_code == 403
    assert world.client(SAM).post("/settings/alerts", data={"quiet_days": "7"}, headers=ORIGIN,
                                  follow_redirects=False).status_code == 403
    page = world.client(ADMIN).get("/settings/alerts")
    assert page.status_code == 200 and "Deal warnings" in page.text and "Team channel" in page.text
    assert "/settings/alerts" in world.client(ADMIN).get("/settings").text


def test_an_admin_chooses_the_warnings_and_what_teams_posts_may_include(world):
    admin = world.client(ADMIN)
    saved = admin.post("/settings/alerts", data={"warnings": "on", "quiet_days": "21", "teams_recaps": "on",
                                                 "teams_scores": "on"}, headers=ORIGIN, follow_redirects=False)
    assert "saved" in banner(saved)
    chosen = load_settings(SettingsStore(world.settings.data_dir / "dialo.db"))
    assert (chosen.warnings, chosen.quiet_days, chosen.email, chosen.teams_recaps, chosen.teams_warnings,
            chosen.teams_quotes, chosen.teams_scores) == (True, 21, False, True, False, False, True)
    wrong = admin.post("/settings/alerts", data={"quiet_days": "999"}, headers=ORIGIN, follow_redirects=False)
    assert "between 3 and 60" in banner(wrong)
    assert load_settings(SettingsStore(world.settings.data_dir / "dialo.db")).quiet_days == 21


def test_an_admin_saves_tests_and_removes_the_team_channel(world):
    admin = world.client(ADMIN)
    admin.post("/settings/alerts/teams", data={"url": TEAM_FLOW}, headers=ORIGIN)
    assert channels(world).url(TEAM) == TEAM_FLOW
    page = unescape(admin.get("/settings/alerts").text)
    assert "prod-11.northeurope.logic.azure.com" in page and "TeamSecretSig" not in page
    admin.post("/settings/alerts/teams/test", headers=ORIGIN)
    assert [url for url, _card in world.posted] == [TEAM_FLOW]
    assert world.client(SAM).post("/settings/alerts/teams", data={"url": FLOW}, headers=ORIGIN,
                                  follow_redirects=False).status_code == 403
    admin.post("/settings/alerts/teams/remove", headers=ORIGIN)
    assert channels(world).owners() == []


# ---- warnings on Accounts and the Dashboard ---------------------------------------------------------------------
def risky_acme(world):
    acme_meeting(world, 6, days_ago=10)
    acme_meeting(world, 7, days_ago=3, next_steps=(), title="Acme pricing call")


def test_the_accounts_list_and_the_account_show_its_warnings(world):
    risky_acme(world)
    sam = world.client(SAM)
    listing = unescape(sam.get("/accounts").text)
    assert "1 warning" in listing and "/accounts/acme.test#warnings" in listing
    account = unescape(sam.get("/accounts/acme.test").text)
    assert "No next step agreed" in account and "What is the next step" in account
    assert 'href="/meetings/7"' in account and "Acme pricing call" in account


def test_someone_who_cant_see_the_meetings_sees_no_account_and_no_warnings(world):
    risky_acme(world)
    ana = world.client(ANA)
    assert "No next step agreed" not in ana.get("/accounts").text
    assert ana.get("/accounts/acme.test").status_code == 404


def test_the_dashboard_lists_accounts_with_warnings(world):
    risky_acme(world)
    page = unescape(world.client(BOSS).get("/analytics").text)
    assert "Deal warnings" in page and "Acme" in page and "No next step agreed" in page


def test_a_private_meeting_never_shows_in_a_leaders_warnings(world):
    risky_acme(world)
    make_private(world, 7)
    page = unescape(world.client(BOSS).get("/analytics").text)
    assert "No next step agreed" not in page and "Acme pricing call" not in page


def test_analysing_a_meeting_in_the_app_rings_the_bell_for_a_new_warning(world):
    acme_meeting(world, 6, days_ago=9, sentiment=80)
    world.client(SAM)                                                  # signed in once: Sam has an engine key
    engine, start = world.engine_of(SAM), NOW - timedelta(days=1)
    row = {"id": 7, "user_id": person(world, SAM).engine_user_id, "platform": "teams", "native_meeting_id": "7",
           "status": "completed", "start_time": start.isoformat(), "end_time": (start + timedelta(minutes=30)).isoformat(),
           "data": {"title": "Acme follow-up", "attendees": [{"email": "dana@acme.test", "name": "Dana Reyes"}]}}
    engine.rows = [row]
    world.service.store.remember_meetings([row])
    world.service.analyze(engine, 7)                                   # the sample analysis: sentiment 0 now
    notes = [n for n in NotificationStore(world.settings.data_dir / "dialo.db").recent(person(world, SAM).id)
             if n.kind == "deal_risk"]
    assert any("Sentiment dropping" in n.text and n.link == "/meetings/7" for n in notes)


def test_switching_warnings_off_hides_them(world):
    risky_acme(world)
    world.client(ADMIN).post("/settings/alerts", data={"quiet_days": "14"}, headers=ORIGIN)
    assert "No next step agreed" not in unescape(world.client(SAM).get("/accounts/acme.test").text)
    assert 'id="deal-warnings"' not in world.client(BOSS).get("/analytics").text     # no empty card either


# ---- Post again ---------------------------------------------------------------------------------------------------
def test_an_admin_posts_again_a_post_whose_outcome_was_lost(world, monkeypatch):
    from dialo_intel import alert_delivery
    from tests.alerts_world import hub

    answers = [PostResult(False, None, "Teams didn't answer.", uncertain=True)]
    monkeypatch.setattr(alert_delivery, "post_card", lambda url, card, **_options: answers.pop(0) if answers
                        else PostResult(True, 202, "Posted: Teams answered 202."))
    world.client(SAM).post("/profile/teams", data={"url": FLOW}, headers=ORIGIN)
    acme_meeting(world, 6, days_ago=0.1)
    hub(world).delivery.run_once(NOW - timedelta(minutes=10))             # the answer is lost
    key = f"teams:recap:6:{personal(person(world, SAM).id)}"
    admin = world.client(ADMIN)
    page = unescape(admin.get("/settings/alerts").text)
    assert "Unknown: check the channel" in page and key in page and "SamsSecretSig" not in page
    refused = world.client(SAM).post("/settings/alerts/retry", data={"key": key}, headers=ORIGIN,
                                     follow_redirects=False)
    assert refused.status_code == 403
    again = admin.post("/settings/alerts/retry", data={"key": key}, headers=ORIGIN, follow_redirects=False)
    assert "Posted again" in banner(again)
    twice = admin.post("/settings/alerts/retry", data={"key": key}, headers=ORIGIN, follow_redirects=False)
    assert "already in the channel" in banner(twice)
    unknown = admin.post("/settings/alerts/retry", data={"key": "teams:recap:6:team"}, headers=ORIGIN,
                         follow_redirects=False)
    assert "can't be rebuilt" in banner(unknown)


def test_a_warning_email_is_sent_again_here_only_when_email_is_set_up(world):
    answer = world.client(ADMIN).post("/settings/alerts/retry", data={"key": "deal_risk:1:3"}, headers=ORIGIN,
                                      follow_redirects=False)
    assert "Email isn't set up yet" in banner(answer)


@pytest.mark.parametrize("key", ["teams:recap:6:team", "deal_risk:1:3"])
def test_the_emails_page_sends_teams_posts_and_warning_emails_to_this_page_to_retry(world, key):
    moved = world.client(ADMIN).post("/emails/retry", data={"key": key}, headers=ORIGIN, follow_redirects=False)
    assert banner(moved).startswith("/settings/alerts") and "can't be rebuilt" not in banner(moved)
