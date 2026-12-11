"""Deal warnings are pushed: once per new warning, to the account's owner through the bell (and the manager for a
high one), linked to the meeting that shows it. A resolved warning never fires again; private meetings never warn."""
from dataclasses import replace
from datetime import timedelta

import pytest

from dialo_intel.deal_alert_store import AlertSettings
from tests.alerts_world import ADMIN, ANA, BOSS, NOW, SAM, acme_meeting, bell, hub, make_private, make_world, person


@pytest.fixture
def world(tmp_path):
    return make_world(tmp_path)


def test_a_new_warning_reaches_the_owner_through_the_bell_linked_to_the_evidence_meeting(world):
    acme_meeting(world, 6, days_ago=10)
    acme_meeting(world, 7, days_ago=3, next_steps=())
    [new] = hub(world).alerts.evaluate(NOW)
    assert (new.code, new.meeting_id, new.domain) == ("no_next_step", 7, "acme.test")
    [note] = bell(world, SAM)
    assert "Acme" in note.text and "No next step agreed" in note.text and note.link == "/meetings/7"
    assert bell(world, BOSS) == [] and bell(world, ANA) == []            # medium: the owner only


def test_a_high_warning_also_reaches_the_manager(world):
    acme_meeting(world, 6, days_ago=10, sentiment=80)
    acme_meeting(world, 7, days_ago=3, sentiment=40)
    [new] = hub(world).alerts.evaluate(NOW)
    assert (new.code, new.severity) == ("sentiment_drop", "high")
    assert len(bell(world, SAM)) == 1 and len(bell(world, BOSS)) == 1
    assert bell(world, ADMIN) == []                                        # there is a manager: admins aren't paged


def test_each_warning_is_notified_once_however_often_it_is_evaluated(world):
    acme_meeting(world, 6, days_ago=10)
    acme_meeting(world, 7, days_ago=3, next_steps=())
    alerts = hub(world).alerts
    assert len(alerts.evaluate(NOW)) == 1
    assert alerts.evaluate(NOW) == [] and alerts.evaluate(NOW + timedelta(hours=5)) == []
    assert len(bell(world, SAM)) == 1 and [w.code for w in alerts.active()] == ["no_next_step"]


def test_a_resolved_warning_does_not_fire_again(world):
    acme_meeting(world, 6, days_ago=10)
    acme_meeting(world, 7, days_ago=3, next_steps=())
    alerts = hub(world).alerts
    alerts.evaluate(NOW)
    acme_meeting(world, 7, days_ago=3, next_steps=("Send the proposal",))         # re-analysed: a next step now
    assert alerts.evaluate(NOW) == [] and alerts.active() == []
    acme_meeting(world, 7, days_ago=3, next_steps=())                             # and back again
    assert alerts.evaluate(NOW) == [] and alerts.active() == []
    assert len(bell(world, SAM)) == 1


def test_going_quiet_warns_once_and_a_new_meeting_resolves_it(world):
    acme_meeting(world, 6, days_ago=40)
    acme_meeting(world, 7, days_ago=20)
    alerts = hub(world).alerts
    assert [w.code for w in alerts.evaluate(NOW)] == ["quiet"]
    assert alerts.evaluate(NOW + timedelta(days=1)) == []
    acme_meeting(world, 8, days_ago=0)
    assert alerts.evaluate(NOW + timedelta(days=1)) == [] and alerts.active() == []
    assert len(bell(world, SAM)) == 1 and len(bell(world, BOSS)) == 1      # quiet is high


def test_a_private_meeting_never_raises_a_warning(world):
    acme_meeting(world, 6, days_ago=10, sentiment=80)
    acme_meeting(world, 7, days_ago=3, sentiment=40, next_steps=())
    make_private(world, 7)
    assert hub(world).alerts.evaluate(NOW) == []
    assert bell(world, SAM) == [] and bell(world, BOSS) == []


def test_each_analysis_is_followed_by_an_evaluation(world):
    acme_meeting(world, 6, days_ago=10)
    acme_meeting(world, 7, days_ago=3, next_steps=())
    alerts = hub(world).alerts
    alerts.after_analysis(7, "whisper", [])
    assert [n.link for n in bell(world, SAM)] == ["/meetings/7"]


def test_the_daily_pass_runs_once_a_day(world):
    alerts, morning = hub(world).alerts, NOW.replace(hour=8)
    assert alerts.daily(morning) is True and alerts.daily(morning + timedelta(hours=9)) is False
    assert alerts.daily(morning + timedelta(days=1)) is True


def test_an_admin_can_switch_warnings_off(world):
    acme_meeting(world, 6, days_ago=10)
    acme_meeting(world, 7, days_ago=3, next_steps=())
    alerts_hub = hub(world)
    alerts_hub.save_settings(replace(AlertSettings(), warnings=False))
    assert alerts_hub.alerts.evaluate(NOW) == [] and bell(world, SAM) == []


def test_warnings_read_the_notes_as_people_edited_them(world):
    from dialo_intel.notes_overlay_store import Editor, NotesOverlayStore
    from tests.test_analyze import SAMPLE

    no_price = {"action_items": [], "risk_flags": [], "buying_signals": [],
                "bant": {**SAMPLE["bant"], "budget": "not stated"}}
    acme_meeting(world, 6, days_ago=10, **no_price)
    acme_meeting(world, 7, days_ago=3, **no_price)
    alerts = hub(world).alerts
    assert [w.code for w in alerts.evaluate(NOW)] == ["no_pricing"]
    sam = person(world, SAM)
    NotesOverlayStore(world.settings.data_dir / "dialo.db").save_summary(
        7, "We walked Dana through pricing for 400 seats.", Editor(sam.id, "Sam Ortega"))
    assert alerts.evaluate(NOW) == [] and alerts.active() == []         # as the Accounts page shows it


def test_a_deleted_meeting_takes_its_warnings_with_it(world):
    acme_meeting(world, 6, days_ago=10)
    acme_meeting(world, 7, days_ago=3, next_steps=())
    alerts_hub = hub(world)
    alerts_hub.alerts.evaluate(NOW)
    alerts_hub.store.forget_meeting(7)
    assert alerts_hub.alerts.active() == []
