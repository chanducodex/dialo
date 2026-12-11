"""The prep email gets the call ready: the invite's own agenda, and a reminder to admit the notetaker on Teams calls
another company hosts (Teams holds unregistered notetakers in its lobby under "Suspected threats")."""
from datetime import datetime, timedelta, timezone
from html import unescape

import pytest

from dialo_intel.notify import Brand
from dialo_intel.prep_emails import PrepEmails
from tests.fakes import World

BRAND = Brand("https://dialo.example.test")
ASHA = "asha@example.test"
TENANT = "11111111-2222-3333-4444-555555555555"
TEAMS_LINK = ("https://teams.microsoft.com/l/meetup-join/19%3ameeting_x%40thread.v2/0?context=%7b%22Tid%22%3a%22"
              + TENANT + "%22%7d")


def upcoming(platform="teams", url="https://teams.microsoft.com/l/meetup-join/x", **data):
    at = datetime.now(timezone.utc) + timedelta(hours=20)
    return {"id": 30, "user_id": 1, "platform": platform, "native_meeting_id": "777", "status": "scheduled",
            "start_time": None, "end_time": None, "constructed_meeting_url": url,
            "data": {"scheduled_at": at.isoformat(), "title": "Northwind follow-up", "calendar_managed": True,
                     "attendees": [{"email": "dana@northwind.test"}, {"email": ASHA}], **data}}


@pytest.fixture
def prep(tmp_path):
    world = World(tmp_path, ms_tenant_id=TENANT)
    world.sign_in(ASHA)
    emails = PrepEmails(world.service, world.accounts, world.settings, BRAND)
    return lambda row: unescape(emails.email(world.accounts.users.by_email(ASHA), row, "24h").text)


def test_a_teams_call_another_company_may_host_reminds_the_rep_to_admit_the_notetaker(prep):
    text = prep(upcoming())
    assert "Admit the notetaker" in text and "Suspected threats" in text and "Dialo Notetaker" in text
    assert "15 minutes" in text


def test_no_reminder_when_the_company_hosts_it_or_on_other_platforms(prep):
    assert "Admit the notetaker" not in prep(upcoming(organizer={"email": ASHA}))
    assert "Admit the notetaker" not in prep(upcoming(url=TEAMS_LINK))               # our own tenant's link
    assert "Admit the notetaker" in prep(upcoming(organizer_email="dana@northwind.test"))
    assert "Admit the notetaker" not in prep(upcoming(platform="google_meet", url="https://meet.google.com/abc"))


def test_the_invites_agenda_is_in_the_prep_email(prep):
    text = prep(upcoming(description="Agenda:\n- Pilot results\n- Pricing\n\nJoin: https://teams.microsoft.com/x"))
    assert "Agenda from the invite" in text and "Pilot results" in text and "Pricing" in text
    assert "Suggested agenda" in text                                                  # the brief's own topics stay
    assert "Agenda from the invite" not in prep(upcoming())
