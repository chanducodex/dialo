"""The company recording policy: the admin page, the planner obeying it, the calendar's rule ceiling, and manual
sends that need an admin's audited override for an excluded meeting."""
import re
from datetime import datetime, timedelta, timezone
from html import unescape

import pytest

from dialo_intel.policy_store import PolicyStore
from dialo_intel.recording_plan import POLICY_PREFIX, Policy
from tests.fakes import ORIGIN, ROW, World

ADMIN, SAM = "admin@example.test", "sam@example.test"
LINK = "https://teams.microsoft.com/l/meetup-join/abc"


def soon(hours=2):
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).replace(microsecond=0)


def planned(row_id, account, title="HR 1:1", at=None, guests=("ben@example.test",), **row):
    return {"id": row_id, "user_id": account, "platform": "teams", "native_meeting_id": str(row_id),
            "status": "scheduled", "start_time": None, "end_time": None, "constructed_meeting_url": LINK,
            "data": {"scheduled_at": (at or soon()).isoformat(), "title": title, "calendar_managed": True,
                     "attendees": [{"email": g} for g in guests]}, **row}


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, rows=[ROW])
    w.client(ADMIN)
    return w


def store(world) -> PolicyStore:
    return PolicyStore(world.settings.data_dir / "dialo.db")


def audit(world, action):
    return world.accounts.users.search_audit(action=action)


# ---- the admin page ------------------------------------------------------------------------------------------------
def test_only_admins_open_or_change_the_policy(world):
    sam = world.client(SAM)
    assert sam.get("/settings/recording-policy", follow_redirects=False).status_code == 403
    refused = sam.post("/settings/recording-policy", data={"default_rule": "manual"}, headers=ORIGIN,
                       follow_redirects=False)
    assert refused.status_code == 403 and store(world).load() == Policy()


def test_an_admin_saves_the_policy_and_it_is_on_record(world):
    admin = world.client(ADMIN)
    page = unescape(admin.get("/settings/recording-policy").text)
    assert "Recording policy" in page and "recommended" in page.lower()
    saved = admin.post("/settings/recording-policy", headers=ORIGIN, data={
        "default_rule": "external", "allow_wider": "", "skip_private": "on",
        "domains": "LawFirm.test\n@hr-partner.test, not a domain", "emails": "Kim@Example.test\nnobody",
        "keywords": "HR\nlegal, interview\n1:1"})
    assert "saved" in unescape(saved.text).lower()
    policy = store(world).load()
    assert policy.default_rule == "external" and policy.allow_wider is False and policy.skip_private is True
    assert policy.domains == frozenset({"lawfirm.test", "hr-partner.test"})
    assert policy.emails == frozenset({"kim@example.test"}) and policy.keywords == ("HR", "legal", "interview", "1:1")
    assert [r["action"] for r in audit(world, "changed the recording policy")] == ["changed the recording policy"]
    again = unescape(admin.get("/settings/recording-policy").text)
    assert "lawfirm.test" in again and "interview" in again


def test_an_admin_can_move_everyone_who_records_more_down_to_the_default(world):
    plans, admin = world.planner.plans, world.client(ADMIN)
    for user_id, rule in ((11, "all"), (12, "external"), (13, "manual")):
        plans.set_rule(user_id, rule)
    admin.post("/settings/recording-policy", data={"default_rule": "external", "allow_wider": "on"}, headers=ORIGIN)
    assert plans.rule(11) == "all"                                  # saving the default alone changes nobody's rule
    page = admin.get("/settings/recording-policy").text
    assert 'name="apply_now"' in page and "checked" not in page.split('name="apply_now"')[1].split(">")[0]
    done = unescape(admin.post("/settings/recording-policy", headers=ORIGIN, data={
        "default_rule": "external", "allow_wider": "on", "apply_now": "on"}).text)
    assert {u: plans.rule(u) for u in (11, 12, 13)} == {11: "external", 12: "external", 13: "manual"}
    assert "1 person" in done
    details = [r["detail"] for r in audit(world, "changed the recording policy")]
    assert any("1 moved to it" in d for d in details)


def test_an_unknown_rule_is_refused(world):
    bad = world.client(ADMIN).post("/settings/recording-policy", data={"default_rule": "everything"}, headers=ORIGIN)
    assert "Pick" in unescape(bad.text) and store(world).load() == Policy()


# ---- the planner -----------------------------------------------------------------------------------------------
def test_an_excluded_meeting_is_disarmed_and_coming_up_says_why(world):
    engine = world.operator_engine
    engine.rows = [ROW, planned(30, engine.account, title="HR 1:1", auto_join=True),
                   planned(31, engine.account, title="Renewal", guests=("dana@northwind.test",))]
    store(world).save(Policy(keywords=("HR",)))
    world.planner.run_once()
    armed = {r["id"]: r["data"].get("auto_join") for r in engine.rows if r.get("status") == "scheduled"}
    assert armed == {30: False, 31: True}
    home = unescape(world.client(ADMIN).get("/").text)
    assert f'{POLICY_PREFIX}: the title mentions "HR"' in home
    switches = {row: form for row, form in re.findall(r'action="/calendar/meetings/(\d+)/record"(.*?)</form>', home, re.S)}
    assert 'value="on"' not in switches["30"]                         # switching it on would change nothing


def test_a_person_without_a_rule_gets_the_company_default(world):
    store(world).save(Policy(default_rule="external"))
    engine = world.operator_engine
    engine.calendar_config = {**engine.calendar_config, "ics_url_set": True}
    engine.rows = [ROW, planned(30, engine.account, title="Team sync", guests=("ben@example.test",))]
    admin = world.accounts.users.by_email(ADMIN)
    world.planner.run_once()
    assert world.planner.plans.rule(admin.id) == "external"
    assert engine.rows[1]["data"].get("auto_join") is False          # an internal meeting, under "external"


# ---- the calendar page -------------------------------------------------------------------------------------------
def test_the_calendar_offers_only_the_rules_the_policy_allows(world):
    store(world).save(Policy(default_rule="external", allow_wider=False))
    engine = world.operator_engine
    engine.calendar_config = {**engine.calendar_config, "ics_url_set": True}
    admin = world.client(ADMIN)
    page = unescape(admin.get("/calendar").text)
    assert 'value="external"' in page and 'value="all"' not in page
    assert "company" in page.lower()
    refused = unescape(admin.post("/calendar/rule", data={"rule": "all"}, headers=ORIGIN).text)
    assert "company" in refused.lower()
    me = world.accounts.users.by_email(ADMIN)
    assert world.planner.plans.rule(me.id) != "all"
    assert "Saved" in admin.post("/calendar/rule", data={"rule": "manual"}, headers=ORIGIN).text


# ---- manual sends ---------------------------------------------------------------------------------------------------
def test_a_member_cant_send_a_notetaker_to_an_excluded_meeting(world):
    store(world).save(Policy(keywords=("HR",)))
    sam = world.client(SAM)
    engine = world.engine_of(SAM)
    engine.rows = [planned(40, engine.account)]
    refused = unescape(sam.post("/meetings/40/send-now", data={"anyway": "1", "override": "1"}, headers=ORIGIN).text)
    assert POLICY_PREFIX in refused and engine.sent == []
    assert audit(world, "overrode the recording policy") == []


def test_an_admin_confirms_and_the_override_is_on_record(world):
    store(world).save(Policy(keywords=("HR",)))
    engine = world.operator_engine
    engine.rows = [ROW, planned(40, engine.account)]
    admin = world.client(ADMIN)
    asked = unescape(admin.post("/meetings/40/send-now", headers=ORIGIN).text)
    assert POLICY_PREFIX in asked and "Send anyway" in asked and engine.sent == []
    admin.post("/meetings/40/send-now", data={"override": "1", "anyway": "1"}, headers=ORIGIN)
    assert engine.sent == [(LINK, "Dialo Notetaker")]
    found = audit(world, "overrode the recording policy")
    assert len(found) == 1 and found[0]["meeting_id"] == 40 and "HR" not in found[0]["detail"]


def test_a_link_pasted_by_hand_is_checked_against_the_calendar(world):
    store(world).save(Policy(keywords=("HR",)))
    sam = world.client(SAM)
    engine = world.engine_of(SAM)
    engine.rows = [planned(40, engine.account, native_meeting_id="abc")]
    refused = unescape(sam.post("/join", data={"meeting_url": LINK, "language": "en", "override": "1"},
                                headers=ORIGIN).text)
    assert POLICY_PREFIX in refused and engine.sent == []
    engine.rows = [planned(40, engine.account, title="Renewal", native_meeting_id="abc")]
    sam.post("/join", data={"meeting_url": LINK, "language": "en", "anyway": "1"}, headers=ORIGIN)
    assert engine.sent == [(LINK, "Dialo Notetaker")]
