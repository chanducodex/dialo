"""Sending to HubSpot again after a send that partly failed: the meeting and tasks are never made twice, even when
the notes were edited in between and the plan changed. Fictional people and companies only."""
from urllib.parse import unquote_plus

import pytest

from dialo_intel import service as service_module
from dialo_intel.hubspot import meeting_logged
from tests.fakes import ORIGIN, World

ADMIN = "admin@example.test"


class FakeHubSpot:
    """send_plan stand-in: answers each live send with the results it is given, by step kind."""

    def __init__(self, *refusals):
        self.refusals, self.skips, self.kinds = list(refusals), [], []

    def __call__(self, plan, token, skip=0):
        refused = self.refusals.pop(0) if self.refusals else set()
        self.skips.append(skip)
        self.kinds.append([s.kind for s in plan.steps[skip:]])
        results = []
        for index, step in enumerate(plan.steps):
            if index < skip:
                continue
            results.append({"index": index, "kind": step.kind, "ok": step.kind not in refused})
            if step.kind in refused:
                break
        return results


@pytest.fixture
def world(tmp_path):
    made = World(tmp_path, hubspot_token="tok")
    made.browser = made.client(ADMIN)
    made.service.analyze(made.operator_engine, 6)
    return made


def send(world):
    return world.browser.post("/meetings/6/hubspot", data={"deal_id": "123", "action": "send"}, headers=ORIGIN,
                              follow_redirects=False)


def edit_summary(world, text="Acme Health wants a January pilot."):
    world.browser.post("/meetings/6/notes/summary", data={"summary": text, "action": "save"}, headers=ORIGIN)


def test_a_note_edit_after_a_partly_failed_send_does_not_make_the_meeting_and_tasks_again(world, monkeypatch):
    hubspot = FakeHubSpot({"update-deal"})            # the meeting and tasks go in, then the deal update is refused
    monkeypatch.setattr(service_module, "send_plan", hubspot)
    send(world)
    edit_summary(world)
    refused = send(world)
    assert hubspot.skips == [0]                       # nothing was sent the second time
    assert "Already partly sent to HubSpot" in unquote_plus(refused.headers["location"])


def test_a_note_edit_after_a_resumed_send_is_refused_too(world, monkeypatch):
    hubspot = FakeHubSpot({"create-task"}, {"update-deal"})   # the meeting; the tasks on retry; then the deal fails
    monkeypatch.setattr(service_module, "send_plan", hubspot)
    send(world)
    send(world)
    assert hubspot.skips == [0, 1] and "create-meeting" not in hubspot.kinds[1]
    edit_summary(world)
    with pytest.raises(RuntimeError, match="Already partly sent"):
        world.service.hubspot(6, "123", live=True)
    assert hubspot.skips == [0, 1]


def test_a_retry_after_a_resumed_send_that_failed_at_once_still_skips_the_meeting(world, monkeypatch):
    hubspot = FakeHubSpot({"create-task"}, {"create-task"})   # the meeting goes in; the first task fails twice
    monkeypatch.setattr(service_module, "send_plan", hubspot)
    send(world)
    send(world)
    send(world)
    assert hubspot.skips == [0, 1, 1]


def test_a_changed_plan_is_sent_in_full_when_the_last_send_made_nothing(world, monkeypatch):
    hubspot = FakeHubSpot({"create-meeting"})         # HubSpot refused the very first step
    monkeypatch.setattr(service_module, "send_plan", hubspot)
    send(world)
    edit_summary(world)
    send(world)
    assert hubspot.skips == [0, 0] and hubspot.kinds[1][0] == "create-meeting"


@pytest.mark.parametrize("results, logged", [
    ([], False),
    ([{"index": 0, "kind": "create-meeting", "ok": False}], False),
    ([{"index": 0, "kind": "create-meeting", "ok": True}, {"index": 1, "kind": "create-task", "ok": False}], True),
    ([{"index": 2, "kind": "update-deal", "ok": False}], True),          # a retry that started after the meeting
])
def test_meeting_logged_reads_whether_the_meeting_is_in_hubspot(results, logged):
    assert meeting_logged(results) is logged
