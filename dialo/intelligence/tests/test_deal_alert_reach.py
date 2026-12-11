"""How far deal warnings reach, and what they cost: a warning is evaluated when a meeting has new notes (not on every
view of a finished meeting), each person hears it only as it shows from the meetings they may read, a delivery pass
reads only the reports that may still be due, and the pages read the warning settings and the reports once."""
from dataclasses import replace
from datetime import timedelta
from html import unescape

import pytest

from dialo_intel import alerts_hub as alerts_hub_module
from dialo_intel import web_alerts, web_trackers
from dialo_intel.deal_alert_runner import DealAlerts
from dialo_intel.deal_alert_store import AlertSettings
from dialo_intel.teams_post import TEAM, personal
from tests.alerts_world import (ANA, BOSS, GUESTS, NOW, SAM, TEAM_FLOW, acme_meeting, bell, hub, make_world,
                                person)
from tests.test_analyze import SAMPLE
from tests.test_teams_delivery import SAVED, card_text, mail_worker, save_channel, webhook

NO_PRICE = {"action_items": [], "risk_flags": [], "buying_signals": [],
            "bant": {**SAMPLE["bant"], "budget": "not stated"}}


@pytest.fixture
def world(tmp_path):
    return make_world(tmp_path)


def team_reads(world, monkeypatch) -> list:
    """Every read of the whole team's reports from now on (one per evaluation)."""
    reads, real = [], world.service.store.all

    def counted(owner_id=None):
        if owner_id is None:
            reads.append(1)
        return real(owner_id=owner_id)
    monkeypatch.setattr(world.service.store, "all", counted)
    return reads


# ---- evaluated for new notes, not for every view -----------------------------------------------------------------
def test_only_notes_no_evaluation_has_read_start_one(world, monkeypatch):
    acme_meeting(world, 6, days_ago=10)
    acme_meeting(world, 7, days_ago=3, next_steps=())
    alerts = hub(world).alerts
    reads = team_reads(world, monkeypatch)
    alerts.after_analysis(7, "whisper", [])                              # the analysis
    assert len(reads) == 1 and [n.link for n in bell(world, SAM)] == ["/meetings/7"]
    for _view in range(3):                                               # views of finished meetings
        alerts.after_analysis(7, "whisper", [])
        alerts.after_analysis(6, "whisper", [])
        alerts.after_analysis(99, "whisper", [])                         # no notes at all
    assert len(reads) == 1
    acme_meeting(world, 7, days_ago=2.9, next_steps=())                  # analysed again
    alerts.after_analysis(7, "whisper", [])
    assert len(reads) == 2 and len(bell(world, SAM)) == 1


def test_after_a_restart_one_view_evaluates_and_the_others_do_not(world, monkeypatch):
    acme_meeting(world, 6, days_ago=10)
    acme_meeting(world, 7, days_ago=3, next_steps=())
    alerts = hub(world).alerts
    reads = team_reads(world, monkeypatch)
    alerts.after_analysis(6, "whisper", [])
    alerts.after_analysis(7, "whisper", [])
    alerts.after_analysis(6, "whisper", [])
    assert len(reads) == 1


def test_the_daily_run_still_evaluates(world, monkeypatch):
    acme_meeting(world, 6, days_ago=40)
    acme_meeting(world, 7, days_ago=20)
    alerts = hub(world).alerts
    alerts.after_analysis(7, "whisper", [])
    reads = team_reads(world, monkeypatch)
    assert alerts.daily(NOW + timedelta(days=1)) is True and len(reads) == 1


def test_viewing_a_finished_meeting_again_and_again_evaluates_once(world, monkeypatch):
    acme_meeting(world, 6, days_ago=10)
    stored = acme_meeting(world, 7, days_ago=3, next_steps=())
    sam = world.client(SAM)
    world.engine_of(SAM).rows = [{
        "id": 7, "user_id": person(world, SAM).engine_user_id, "platform": "teams", "native_meeting_id": "7",
        "status": "completed", "start_time": stored.meeting.started_at.isoformat(),
        "end_time": stored.meeting.ended_at.isoformat(),
        "data": {"title": "Acme call 7", "attendees": [*GUESTS, {"email": SAM, "name": "sam"}]}}]
    runs, real = [], DealAlerts.evaluate

    def counted(self, now=None):
        runs.append(now)
        return real(self, now)
    monkeypatch.setattr(DealAlerts, "evaluate", counted)
    for _view in range(3):
        assert sam.get("/meetings/7").status_code == 200
    assert len(runs) == 1                                                # notes no evaluation had read yet


# ---- each person hears a warning only as the meetings they may read show it -----------------------------------
def test_a_member_is_not_told_a_warning_that_only_a_colleagues_meeting_shows(world):
    acme_meeting(world, 6, days_ago=10, sentiment=80, owner=ANA)         # Sam wasn't in it
    acme_meeting(world, 7, days_ago=3, sentiment=40)
    [new] = hub(world).alerts.evaluate(NOW)
    assert (new.code, new.severity) == ("sentiment_drop", "high")
    assert bell(world, SAM) == []
    [note] = bell(world, BOSS)                                           # a manager reads the team's meetings
    assert "Sentiment dropping" in note.text


def test_a_member_invited_to_a_colleagues_meeting_is_told_what_it_shows(world):
    acme_meeting(world, 6, days_ago=10, sentiment=80, owner=ANA, guests=(*GUESTS, {"email": SAM, "name": "Sam"}))
    acme_meeting(world, 7, days_ago=3, sentiment=40)
    hub(world).alerts.evaluate(NOW)
    [note] = bell(world, SAM)
    assert "Sentiment dropping" in note.text and note.link == "/meetings/7"


def test_what_a_member_is_told_is_worked_out_again_at_the_next_evaluation(world):
    acme_meeting(world, 6, days_ago=10, sentiment=80, owner=ANA)
    acme_meeting(world, 7, days_ago=3, sentiment=40)
    alerts, sam = hub(world).alerts, person(world, SAM)
    [warning] = alerts.evaluate(NOW)
    assert alerts.told(sam, warning, NOW) is None
    acme_meeting(world, 6, days_ago=10, sentiment=80, owner=ANA, guests=(*GUESTS, {"email": SAM, "name": "Sam"}))
    assert alerts.told(sam, warning, NOW) is None                        # kept until the next evaluation
    assert alerts.evaluate(NOW) == []
    told = alerts.told(sam, warning, NOW)
    assert told is not None and told.code == "sentiment_drop"


def test_a_member_is_told_a_warning_in_the_words_of_the_meetings_they_may_read(world):
    acme_meeting(world, 5, days_ago=12, owner=ANA, **NO_PRICE)
    acme_meeting(world, 6, days_ago=10, **NO_PRICE)
    acme_meeting(world, 7, days_ago=3, **NO_PRICE)
    [new] = hub(world).alerts.evaluate(NOW)
    assert new.code == "no_pricing" and "3 conversations" in new.detail
    [note] = bell(world, SAM)
    assert "2 conversations" in note.text and "3 conversations" not in note.text


def test_warning_emails_and_own_channels_carry_only_what_the_person_may_read(world):
    seen, transport = webhook()
    mailer, worker = mail_worker(world)
    alerts_hub = hub(world, transport=transport, mail_worker=worker)
    alerts_hub.save_settings(replace(AlertSettings(), email=True, teams_recaps=False))
    save_channel(alerts_hub, world)                                      # Sam's own channel
    alerts_hub.channels.save(TEAM, TEAM_FLOW, person(world, BOSS).id, now=SAVED)
    acme_meeting(world, 5, days_ago=12, owner=ANA, **NO_PRICE)
    acme_meeting(world, 6, days_ago=10, **NO_PRICE)
    acme_meeting(world, 7, days_ago=3, **NO_PRICE)
    alerts_hub.alerts.evaluate(NOW)
    assert alerts_hub.delivery.run_once(NOW) == 3                        # Sam's channel, the team's, Sam's email
    [(_key, to, _subject, text)] = mailer.sent
    assert to == (SAM,) and "2 conversations" in text and "3 conversations" not in text
    by_channel = {str(r.url).split("sig=")[1]: card_text(r) for r in seen}
    assert "2 conversations" in by_channel["SamsSecretSig"] and "3 conversations" not in by_channel["SamsSecretSig"]
    assert "3 conversations" in by_channel["TeamSecretSig"]


def test_a_warning_a_member_is_not_told_never_reaches_their_email_or_channel(world):
    seen, transport = webhook()
    mailer, worker = mail_worker(world)
    alerts_hub = hub(world, transport=transport, mail_worker=worker)
    alerts_hub.save_settings(replace(AlertSettings(), email=True, teams_recaps=False))
    save_channel(alerts_hub, world)
    acme_meeting(world, 6, days_ago=10, sentiment=80, owner=ANA)
    acme_meeting(world, 7, days_ago=3, sentiment=40)
    [warning] = alerts_hub.alerts.evaluate(NOW)
    assert alerts_hub.delivery.run_once(NOW) == 1 and seen == []
    assert [to for _key, (to,), _subject, _text in mailer.sent] == [BOSS]
    sam_post = f"teams:warning:{warning.id}:{personal(person(world, SAM).id)}"
    alerts_hub.delivery.email_log.reserve(sam_post, "teams_warning", ["Sam's channel"], "x", "automatic", NOW, False)
    assert alerts_hub.delivery.post_for_key(sam_post) is None             # an admin's retry can't send it either


# ---- a delivery pass reads only what may be due ------------------------------------------------------------------
def test_a_delivery_pass_reads_only_the_reports_analysed_in_the_last_day(world, monkeypatch):
    seen, transport = webhook()
    alerts_hub = hub(world, transport=transport)
    save_channel(alerts_hub, world)
    acme_meeting(world, 6, days_ago=0.1)
    acme_meeting(world, 7, days_ago=3)
    store, asked = world.service.store, []
    real_many = store.get_many

    def every_report(*_args, **_kwargs):
        raise AssertionError("every report was read")

    def some(keys):
        wanted = list(keys)
        asked.extend(wanted)
        return real_many(wanted)
    monkeypatch.setattr(store, "all", every_report)
    monkeypatch.setattr(store, "get_many", some)
    assert alerts_hub.delivery.run_once(NOW) == 1 and len(seen) == 1
    assert asked == ["6"]


# ---- the pages read the settings and the reports once ------------------------------------------------------------
def settings_loads(monkeypatch) -> list:
    loads, real = [], alerts_hub_module.load_settings

    def counted(config):
        loads.append(1)
        return real(config)
    monkeypatch.setattr(alerts_hub_module, "load_settings", counted)
    return loads


def test_the_accounts_list_reads_the_warning_settings_once(world, monkeypatch):
    acme_meeting(world, 6, days_ago=10)
    acme_meeting(world, 7, days_ago=3, next_steps=())
    acme_meeting(world, 8, days_ago=4, guests=({"email": "lee@globex.test", "name": "Lee Park"},))
    acme_meeting(world, 9, days_ago=5, guests=({"email": "kim@initech.test", "name": "Kim Ode"},))
    sam = world.client(SAM)
    loads = settings_loads(monkeypatch)
    listing = unescape(sam.get("/accounts").text)
    assert "1 warning" in listing and listing.count('data-href="/accounts/') == 3
    assert len(loads) == 1


def test_the_dashboard_builds_its_cards_from_the_reports_the_page_read(world, monkeypatch):
    acme_meeting(world, 6, days_ago=10)
    acme_meeting(world, 7, days_ago=3, next_steps=())
    boss = world.client(BOSS)
    again = []

    def counted(real):
        def call(*args, **kwargs):
            again.append(real.__name__)
            return real(*args, **kwargs)
        return call
    monkeypatch.setattr(web_alerts, "visible_analyses", counted(web_alerts.visible_analyses))
    monkeypatch.setattr(web_trackers, "readable", counted(web_trackers.readable))
    loads = settings_loads(monkeypatch)
    page = unescape(boss.get("/analytics").text)
    assert 'id="deal-warnings"' in page and "No next step agreed" in page
    assert again == [] and len(loads) == 1
