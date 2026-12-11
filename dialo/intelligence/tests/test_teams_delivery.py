"""Recaps and deal warnings delivered to Teams channels (a local fake webhook) and by email: claimed before sending
so nothing goes twice, retried after the email backoff on a 5xx, never retried when the outcome is unknown, and
never for a private meeting."""
import json
from dataclasses import replace
from datetime import timedelta

import httpx
import pytest

from dialo_intel.deal_alert_store import AlertSettings
from dialo_intel.email_log import EmailLog
from dialo_intel.email_worker import EmailWorker
from dialo_intel.notify import Brand
from dialo_intel.teams_post import TEAM, personal
from tests.alerts_world import (ADMIN, ANA, BOSS, FLOW, NOW, SAM, TEAM_FLOW, acme_meeting, hub, make_private,
                                make_world, person)

MINUTE = timedelta(minutes=1)
SAVED = NOW - timedelta(days=1)                   # channels saved before anything in these tests happened


@pytest.fixture
def world(tmp_path):
    return make_world(tmp_path)


def webhook(*answers):
    """A local fake Teams workflow: each request gets the next answer (a status code or an exception), then 202."""
    seen, queue = [], list(answers)

    def handler(request: httpx.Request):
        seen.append(request)
        answer = queue.pop(0) if queue else 202
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer)
    return seen, httpx.MockTransport(handler)


def card_text(request: httpx.Request) -> str:
    return json.dumps(json.loads(request.content)["attachments"][0]["content"])


def save_channel(alerts_hub, world, email=SAM, url=FLOW, at=SAVED):
    user = person(world, email)
    alerts_hub.channels.save(personal(user.id), url, user.id, now=at)


def state(world, key):
    return EmailLog(world.settings.data_dir / "dialo.db").send_state(key)


# ---- recaps ------------------------------------------------------------------------------------------------------
def test_nothing_posts_until_someone_saves_a_link(world):
    seen, transport = webhook()
    acme_meeting(world, 6, days_ago=0.1)
    assert hub(world, transport=transport).delivery.run_once(NOW) == 0 and seen == []


def test_one_recap_post_per_analysed_meeting_to_its_owners_channel(world):
    seen, transport = webhook()
    alerts_hub = hub(world, transport=transport)
    save_channel(alerts_hub, world)
    acme_meeting(world, 6, days_ago=0.1, title="Acme pricing call")
    acme_meeting(world, 9, days_ago=0.1, owner=ANA)                     # Ana has no channel
    assert alerts_hub.delivery.run_once(NOW) == 1
    assert alerts_hub.delivery.run_once(NOW + MINUTE) == 0 and alerts_hub.delivery.run_once(NOW + timedelta(hours=3)) == 0
    [post] = seen
    assert "sig=SamsSecretSig" in str(post.url)
    body = card_text(post)
    assert "Acme pricing call" in body and "Book the demo" in body and "/meetings/6" in body
    assert "Lead score" not in body and "what does it cost" not in body
    assert state(world, f"teams:recap:6:{personal(person(world, SAM).id)}")["status"] == "sent"


def test_the_team_channel_gets_every_recap_and_the_admin_decides_on_quotes_and_scores(world):
    seen, transport = webhook()
    alerts_hub = hub(world, transport=transport)
    alerts_hub.channels.save(TEAM, TEAM_FLOW, person(world, BOSS).id)
    alerts_hub.save_settings(replace(AlertSettings(), teams_quotes=True, teams_scores=True))
    acme_meeting(world, 6, days_ago=0.1)
    acme_meeting(world, 9, days_ago=0.2, owner=ANA)
    assert alerts_hub.delivery.run_once(NOW) == 2
    assert all("Lead score" in card_text(r) and "what does it cost?" in card_text(r) for r in seen)
    assert {str(r.url).split("sig=")[1] for r in seen} == {"TeamSecretSig"}


def test_a_server_error_is_retried_after_the_backoff_and_posted_once(world):
    seen, transport = webhook(500)
    alerts_hub = hub(world, transport=transport)
    save_channel(alerts_hub, world)
    acme_meeting(world, 6, days_ago=0.1)
    assert alerts_hub.delivery.run_once(NOW) == 0
    key = f"teams:recap:6:{personal(person(world, SAM).id)}"
    assert state(world, key)["status"] == "failed" and len(seen) == 1
    assert alerts_hub.delivery.run_once(NOW + MINUTE) == 0 and len(seen) == 1          # waits for the backoff
    assert alerts_hub.delivery.run_once(NOW + 6 * MINUTE) == 1 and len(seen) == 2
    assert alerts_hub.delivery.run_once(NOW + timedelta(hours=3)) == 0 and len(seen) == 2
    assert state(world, key)["status"] == "sent"


def test_a_post_whose_answer_was_lost_is_never_sent_again_by_itself(world):
    seen, transport = webhook(httpx.ReadTimeout("no answer"))
    alerts_hub = hub(world, transport=transport)
    save_channel(alerts_hub, world)
    acme_meeting(world, 6, days_ago=0.1)
    for minutes in (0, 10, 60, 300):
        assert alerts_hub.delivery.run_once(NOW + minutes * MINUTE) == 0
    assert len(seen) == 1 and state(world, f"teams:recap:6:{personal(person(world, SAM).id)}")["status"] == "sending"


def test_an_admin_can_post_an_unknown_one_again_and_a_private_one_never(world):
    seen, transport = webhook(httpx.ReadTimeout("no answer"))
    alerts_hub = hub(world, transport=transport)
    save_channel(alerts_hub, world)
    acme_meeting(world, 6, days_ago=0.1)
    alerts_hub.delivery.run_once(NOW)
    key = f"teams:recap:6:{personal(person(world, SAM).id)}"
    again = alerts_hub.delivery.post_for_key(key)
    assert again is not None and again.key == key
    assert alerts_hub.delivery.post(again, NOW + MINUTE, manual=True)[0] and len(seen) == 2
    assert state(world, key)["status"] == "sent"
    make_private(world, 6)
    assert alerts_hub.delivery.post_for_key(key) is None
    for broken in ("teams:recap:x:team", "weekly:rep:1", "teams:recap:6", "teams:warning:99:team"):
        assert alerts_hub.delivery.post_for_key(broken) is None


def test_a_private_meeting_is_never_posted(world):
    seen, transport = webhook()
    alerts_hub = hub(world, transport=transport)
    save_channel(alerts_hub, world)
    alerts_hub.channels.save(TEAM, TEAM_FLOW, person(world, BOSS).id)
    acme_meeting(world, 6, days_ago=0.1)
    make_private(world, 6)
    assert alerts_hub.delivery.run_once(NOW) == 0 and seen == []


def test_meetings_still_running_or_long_finished_are_not_posted(world):
    seen, transport = webhook()
    alerts_hub = hub(world, transport=transport)
    save_channel(alerts_hub, world)
    acme_meeting(world, 6, days_ago=0.01, ended=False)
    acme_meeting(world, 7, days_ago=3)
    assert alerts_hub.delivery.run_once(NOW) == 0 and seen == []


def test_recaps_stop_when_the_admin_turns_them_off(world):
    seen, transport = webhook()
    alerts_hub = hub(world, transport=transport)
    save_channel(alerts_hub, world)
    alerts_hub.save_settings(replace(AlertSettings(), teams_recaps=False))
    acme_meeting(world, 6, days_ago=0.1)
    assert alerts_hub.delivery.run_once(NOW) == 0 and seen == []


# ---- deal warnings -----------------------------------------------------------------------------------------------
def test_a_new_warning_is_posted_once_to_the_owners_channel_and_the_team_channel(world):
    seen, transport = webhook()
    alerts_hub = hub(world, transport=transport)
    save_channel(alerts_hub, world)
    alerts_hub.channels.save(TEAM, TEAM_FLOW, person(world, BOSS).id, now=SAVED)
    acme_meeting(world, 6, days_ago=10)
    acme_meeting(world, 7, days_ago=3, next_steps=())
    alerts_hub.alerts.evaluate(NOW)
    assert alerts_hub.delivery.run_once(NOW) == 2
    assert alerts_hub.delivery.run_once(NOW + MINUTE) == 0 and len(seen) == 2
    assert all("No next step agreed" in card_text(r) and "/meetings/7" in card_text(r) for r in seen)


def test_a_warning_resolved_before_it_was_posted_is_not_posted(world):
    seen, transport = webhook()
    alerts_hub = hub(world, transport=transport)
    save_channel(alerts_hub, world)
    acme_meeting(world, 6, days_ago=10)
    acme_meeting(world, 7, days_ago=3, next_steps=())
    alerts_hub.alerts.evaluate(NOW)
    acme_meeting(world, 7, days_ago=3, next_steps=("Send the proposal",))
    alerts_hub.alerts.evaluate(NOW)
    assert alerts_hub.delivery.run_once(NOW) == 0 and seen == []


class FakeMailer:
    class config:
        configured = True

    def __init__(self):
        self.sent = []

    def send(self, email, to):
        self.sent.append((email.key, tuple(to), email.subject, email.text))


def mail_worker(world):
    mailer = FakeMailer()
    worker = EmailWorker(world.service, world.accounts, world.settings, EmailLog(world.settings.data_dir / "dialo.db"),
                         mailer, Brand("https://dialo.example.test"))
    return mailer, worker


def test_warnings_are_emailed_once_when_the_admin_turns_it_on(world):
    mailer, worker = mail_worker(world)
    alerts_hub = hub(world, mail_worker=worker)
    acme_meeting(world, 6, days_ago=10, sentiment=80)
    acme_meeting(world, 7, days_ago=3, sentiment=40)
    alerts_hub.alerts.evaluate(NOW)
    assert alerts_hub.delivery.run_once(NOW) == 0 and mailer.sent == []          # off until an admin turns it on
    alerts_hub.save_settings(replace(AlertSettings(), email=True))
    assert alerts_hub.delivery.run_once(NOW) == 2
    assert alerts_hub.delivery.run_once(NOW + MINUTE) == 0
    assert sorted(to for _key, (to,), _subject, _text in mailer.sent) == [BOSS, SAM]
    _key, _to, subject, text = mailer.sent[0]
    assert "Sentiment dropping" in subject and "Acme" in subject and "/meetings/7" in text


def test_a_person_can_turn_warning_emails_off(world):
    mailer, worker = mail_worker(world)
    alerts_hub = hub(world, mail_worker=worker)
    alerts_hub.save_settings(replace(AlertSettings(), email=True))
    alerts_hub.store.set_emails_wanted(person(world, SAM).id, False)
    acme_meeting(world, 6, days_ago=10)
    acme_meeting(world, 7, days_ago=3, next_steps=())
    alerts_hub.alerts.evaluate(NOW)
    assert alerts_hub.delivery.run_once(NOW) == 0 and mailer.sent == []


def test_a_warning_email_dialo_already_tried_can_be_rebuilt_for_an_admin(world):
    mailer, worker = mail_worker(world)
    alerts_hub = hub(world, mail_worker=worker)
    alerts_hub.save_settings(replace(AlertSettings(), email=True))
    acme_meeting(world, 6, days_ago=10)
    acme_meeting(world, 7, days_ago=3, next_steps=())
    [warning] = alerts_hub.alerts.evaluate(NOW)
    key = f"deal_risk:{warning.id}:{person(world, SAM).id}"
    assert alerts_hub.delivery.email_for_key(key) is None                 # never tried yet
    alerts_hub.delivery.run_once(NOW)
    again = alerts_hub.delivery.email_for_key(key)
    assert again is not None and again.key == key and again.to == (SAM,)
    assert worker.send(again, list(again.to), ADMIN, key=key, manual=True) == (False, "That email was already sent.")
    assert len(mailer.sent) == 1
    for broken in ("deal_risk:x:1", f"deal_risk:{warning.id}", f"deal_risk:999:{person(world, SAM).id}", "recap:7"):
        assert alerts_hub.delivery.email_for_key(broken) is None
    make_private(world, 7)
    assert alerts_hub.delivery.email_for_key(key) is None


def test_a_warning_email_points_to_the_profile_choice_that_turns_it_off(world):
    mailer, worker = mail_worker(world)
    alerts_hub = hub(world, mail_worker=worker)
    alerts_hub.save_settings(replace(AlertSettings(), email=True))
    acme_meeting(world, 6, days_ago=10)
    acme_meeting(world, 7, days_ago=3, next_steps=())
    alerts_hub.alerts.evaluate(NOW)
    alerts_hub.delivery.run_once(NOW)
    [(_key, _to, _subject, text)] = mailer.sent
    assert "/profile#teams" in text and "/emails#preferences" not in text


# ---- a newly saved channel, edited notes, retries and stopping ---------------------------------------------------
def test_a_newly_saved_channel_gets_new_warnings_not_the_open_backlog(world):
    seen, transport = webhook()
    alerts_hub = hub(world, transport=transport)
    alerts_hub.save_settings(replace(AlertSettings(), teams_recaps=False))
    acme_meeting(world, 6, days_ago=10)
    acme_meeting(world, 7, days_ago=3, next_steps=())
    alerts_hub.alerts.evaluate(NOW)                                       # open before the channel existed
    save_channel(alerts_hub, world, at=NOW + MINUTE)
    assert alerts_hub.delivery.run_once(NOW + 2 * MINUTE) == 0 and seen == []
    acme_meeting(world, 8, days_ago=0.1, next_steps=())                  # a new warning, after the channel
    alerts_hub.alerts.evaluate(NOW + 3 * MINUTE)
    assert alerts_hub.delivery.run_once(NOW + 4 * MINUTE) == 1
    [post] = seen
    assert "No next step agreed" in card_text(post) and "/meetings/8" in card_text(post)


def test_a_recap_carries_the_notes_as_people_edited_them(world):
    from dialo_intel.notes_overlay_store import Editor, NotesOverlayStore

    seen, transport = webhook()
    alerts_hub = hub(world, transport=transport)
    save_channel(alerts_hub, world)
    acme_meeting(world, 6, days_ago=0.1)
    sam = person(world, SAM)
    NotesOverlayStore(world.settings.data_dir / "dialo.db").save_summary(
        6, "Acme agreed to a two-site pilot.", Editor(sam.id, "Sam Ortega"))
    assert alerts_hub.delivery.run_once(NOW) == 1
    body = card_text(seen[0])
    assert "two-site pilot" in body and "Edited by Sam Ortega" in body


def test_only_a_post_dialo_already_tried_can_be_posted_again(world):
    seen, transport = webhook()
    alerts_hub = hub(world, transport=transport)
    save_channel(alerts_hub, world)
    alerts_hub.channels.save(TEAM, TEAM_FLOW, person(world, BOSS).id, now=SAVED)
    acme_meeting(world, 6, days_ago=0.1)
    never_tried = f"teams:recap:6:{personal(person(world, ANA).id)}"
    alerts_hub.channels.save(personal(person(world, ANA).id), FLOW, person(world, ANA).id, now=SAVED)
    assert alerts_hub.delivery.post_for_key(never_tried) is None          # Ana's channel never had this meeting
    alerts_hub.delivery.run_once(NOW)
    key = f"teams:recap:6:{personal(person(world, SAM).id)}"
    again = alerts_hub.delivery.post_for_key(key)
    assert again is not None
    assert alerts_hub.delivery.post(again, NOW + MINUTE) == (False, "That post is already in the channel.")


def test_without_a_saved_channel_a_pass_never_reads_the_meetings(world, monkeypatch):
    acme_meeting(world, 6, days_ago=0.1)
    alerts_hub = hub(world, transport=webhook()[1])

    def no_reading():
        raise AssertionError("the meetings were read")
    monkeypatch.setattr(world.service.store, "all", no_reading)
    assert alerts_hub.delivery.run_once(NOW) == 0


def test_a_pass_stops_posting_when_dialo_stops(world):
    import threading

    seen, transport = webhook()
    alerts_hub = hub(world, transport=transport)
    save_channel(alerts_hub, world)
    acme_meeting(world, 6, days_ago=0.1)
    stopping = threading.Event()
    stopping.set()
    assert alerts_hub.run_once(NOW, stop=stopping) == 0 and seen == []
    assert alerts_hub.delivery.run_once(NOW) == 1                       # the next pass posts it


def test_deleting_a_meeting_scrubs_its_title_from_the_teams_post_log(world):
    from dialo_intel.meeting_purge import DELETED_SUBJECT, MeetingTraces

    seen, transport = webhook()
    alerts_hub = hub(world, transport=transport)
    save_channel(alerts_hub, world)
    acme_meeting(world, 6, days_ago=0.1, title="Initech renewal call")
    alerts_hub.delivery.run_once(NOW)
    key = f"teams:recap:6:{personal(person(world, SAM).id)}"
    assert "Initech renewal call" in state(world, key)["subject"]
    MeetingTraces.at(world.settings.data_dir).forget(6)
    assert state(world, key)["subject"] == DELETED_SUBJECT and state(world, key)["status"] == "sent"
    log = EmailLog(world.settings.data_dir / "dialo.db").entries(None, limit=50)
    assert all("Initech" not in entry["subject"] for entry in log)
