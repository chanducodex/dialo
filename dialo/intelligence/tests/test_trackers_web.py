"""Trackers in the app: the admin page, hits on the meeting page, the Dashboard tile and the calls behind it, alerts
through the bell and email, and the scan over past transcripts."""
import re
import subprocess
import threading
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from html import unescape
from urllib.parse import unquote_plus

import pytest

from dialo_intel.analytics_view import competitors, matches_label
from dialo_intel.models import Competitor, Line
from dialo_intel.notifications_store import NotificationStore
from dialo_intel.private_store import PrivateStore
from dialo_intel.tracker_alerts import TrackerAlerts
from dialo_intel.tracker_defs import clean_tracker
from dialo_intel.tracker_scan import TrackerScanner, backfill, phrase_hits
from dialo_intel.trackers_store import TrackerStore
from dialo_intel.web_common import Pages, make_templates
from dialo_intel.web_trackers import trackers_router
from tests.collab_world import ANA, BEN, MANAGER, MEETING, make_private, make_world, user
from tests.fakes import ORIGIN, ROW, FakeEngine, World
from tests.test_analytics_web import report

ADMIN, ASHA, BEN_K = "admin@atlas.test", "asha.rao@atlas.test", "ben.k@atlas.test"
HERE = "/settings/trackers"
RIVAL = {"name": "Rival Co", "category": "competitor", "phrases": "Rival Co\nRivalCo", "enabled": "on"}


def store_of(world) -> TrackerStore:
    return TrackerStore(world.settings.data_dir / "dialo.db")


def add(world, **form):
    return store_of(world).save(clean_tracker({**RIVAL, **form}), "admin@atlas.test")


def said(*texts, start_ms=0):
    return [Line(speaker="Sam", text=t, start_ms=start_ms + i * 10_000) for i, t in enumerate(texts)]


# ---- the admin page ------------------------------------------------------------------------------------------------
@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.client(ADMIN)                                                    # the first sign-in is the admin
    return w


def test_only_admins_open_or_change_trackers(world):
    sam = world.client("sam@atlas.test")
    assert sam.get(HERE, follow_redirects=False).status_code == 403
    assert sam.post(HERE, data=RIVAL, headers=ORIGIN, follow_redirects=False).status_code == 403
    assert store_of(world).all() == []
    page = unescape(world.client(ADMIN).get(HERE).text)
    assert "Trackers" in page and "Competitors" in page and "Security review" in page       # starters on offer


def test_an_admin_creates_a_tracker_with_a_cue_card_and_it_is_audited(world):
    admin = world.client(ADMIN)
    done = admin.post(HERE, data={**RIVAL, "points": "We integrate natively", "links": "Battlecard | /workspace"},
                      headers=ORIGIN, follow_redirects=False)
    assert done.status_code == 303 and "Saved" in unquote_plus(done.headers["location"])
    [made] = store_of(world).all()
    assert made.phrases == ("Rival Co", "RivalCo") and made.card.points == ("We integrate natively",)
    page = unescape(admin.get(HERE).text)
    assert "Rival Co" in page and "We integrate natively" in page
    assert any(r["action"] == "saved a tracker" for r in world.accounts.users.audit(limit=20))


def test_a_bad_form_says_why_and_saves_nothing(world):
    done = world.client(ADMIN).post(HERE, data={**RIVAL, "links": "Out | https://evil.example.test/"},
                                    headers=ORIGIN, follow_redirects=False)
    assert "Dialo page" in unquote_plus(done.headers["location"]) and store_of(world).all() == []


def test_starters_can_be_added_switched_off_edited_and_deleted(world):
    admin = world.client(ADMIN)
    admin.post(f"{HERE}/starters/pricing", headers=ORIGIN)
    [pricing] = store_of(world).all()
    assert pricing.name == "Pricing" and pricing.enabled
    admin.post(f"{HERE}/{pricing.id}/enabled", data={"enabled": ""}, headers=ORIGIN)
    assert not store_of(world).get(pricing.id).enabled
    admin.post(f"{HERE}/{pricing.id}", data={"name": "Price talk", "category": "pricing", "phrases": "price"},
               headers=ORIGIN)
    assert store_of(world).get(pricing.id).name == "Price talk"
    admin.post(f"{HERE}/{pricing.id}/delete", headers=ORIGIN)
    assert store_of(world).all() == []


def test_members_cannot_change_switch_delete_or_add_starters(world):
    rival = add(world)
    sam = world.client("sam@atlas.test")
    for path, data in ((f"{HERE}/{rival.id}", {**RIVAL, "name": "Taken over"}), (f"{HERE}/{rival.id}/enabled", {}),
                       (f"{HERE}/{rival.id}/delete", {}), (f"{HERE}/starters/pricing", {})):
        assert sam.post(path, data=data, headers=ORIGIN, follow_redirects=False).status_code == 403
    assert [(t.name, t.enabled) for t in store_of(world).all()] == [("Rival Co", True)]


def test_scanning_past_calls_needs_a_tracker_switched_on(world):
    world.service.store.save(report(6, 1, title="Acme discovery"))
    done = world.client(ADMIN).post(f"{HERE}/backfill", headers=ORIGIN, follow_redirects=False)
    assert done.status_code == 303 and "Switch on a tracker" in unquote_plus(done.headers["location"])


def test_alert_recipients_are_people_in_dialo(world):
    world.sign_in("ana@atlas.test")
    ana = world.accounts.users.by_email("ana@atlas.test")
    world.client(ADMIN).post(HERE, data={**RIVAL, "alert_to": [str(ana.id), "99999", "x"]}, headers=ORIGIN)
    assert store_of(world).all()[0].alert_to == (ana.id,)


# ---- after each analysis: hits on the meeting page ------------------------------------------------------------------
def test_an_analysis_finds_tracker_hits_shown_on_the_meeting_page_with_click_to_seek(world):
    add(world, name="Backlog", phrases="CAQH backlog")          # FakeEngine's one line: "Our CAQH backlog is hurting us"
    world.service.analyze(world.operator_engine, 6)
    [hit] = store_of(world).hits_for(6)
    assert hit.phrase == "CAQH backlog" and hit.seconds == 1.0
    page = unescape(world.client(ADMIN).get("/meetings/6").text)
    section = page.split('id="trackers"', 1)[1]
    assert "Backlog" in section and 'data-seek="1.0"' in section and "Our CAQH backlog is hurting us" in section


def test_tracker_names_are_escaped_on_the_meeting_page(world):
    add(world, name="<b>Backlog</b>", phrases="CAQH backlog")
    world.service.analyze(world.operator_engine, 6)
    page = world.client(ADMIN).get("/meetings/6").text
    assert "<b>Backlog</b>" not in page and "&lt;b&gt;Backlog&lt;/b&gt;" in page


def test_viewing_a_meeting_again_does_not_rescan_until_the_trackers_change(world):
    add(world, name="Backlog", phrases="CAQH backlog")
    store = store_of(world)
    world.service.analyze(world.operator_engine, 6)
    key = store.scan_key(6)
    world.client(ADMIN).get("/meetings/6")
    assert store.scan_key(6) == key
    add(world, name="Hurting", phrases="hurting")
    world.client(ADMIN).get("/meetings/6")
    assert store.scan_key(6) != key and len(store.hits_for(6)) == 2


# ---- the Dashboard: the Trackers tile, its trend and the calls behind it ---------------------------------------------
@pytest.fixture
def team(tmp_path):
    w = World(tmp_path)
    for email in (ADMIN, ASHA, BEN_K):
        w.sign_in(email)
    asha, ben = w.accounts.users.by_email(ASHA), w.accounts.users.by_email(BEN_K)
    for stored in (report(101, asha.engine_user_id, title="Northwind pricing", competition="Availity", risks=1),
                   report(102, asha.engine_user_id, title="Globex board matter"),
                   report(103, ben.engine_user_id, title="Initech intro"),
                   report(104, ben.engine_user_id, title="Umbrella check-in")):
        w.service.store.save(stored)
    rival = add(w)
    store = store_of(w)
    for meeting in (101, 102, 103):
        store.save_scan(meeting, phrase_hits(said("Hello", "We also use Rival Co"), [rival], "whisper"), "k")
    PrivateStore(w.settings.data_dir / "dialo.db").set_private(102, private=True, owner_engine_id=asha.engine_user_id,
                                                               by_user_id=asha.id)
    w.rival = rival
    return w


def tile(html: str) -> str:
    return unescape(html).split('id="trackers"', 1)[1].split("</table>", 1)[0]


def test_the_dashboard_counts_tracked_calls_without_private_meetings(team):
    section = tile(team.client(ADMIN).get("/analytics").text)
    assert "Rival Co" in section and "2 calls" in section and "3 calls" not in section
    assert f"/analytics/trackers/{team.rival.id}?days=30" in section
    assert section.count("<rect") == 8                                  # eight weeks of trend


def test_the_tracker_pill_opens_the_matching_calls(team):
    admin = unescape(team.client(ADMIN).get(f"/analytics/trackers/{team.rival.id}?days=30").text)
    assert "Northwind pricing" in admin and "Initech intro" in admin
    assert "Globex board matter" not in admin and "Umbrella check-in" not in admin
    assert "We also use Rival Co" in admin and "/meetings/101?t=10" in admin
    asha = unescape(team.client(ASHA).get(f"/analytics/trackers/{team.rival.id}?days=30").text)
    assert "Globex board matter" in asha and "Northwind pricing" in asha and "Initech intro" not in asha
    assert team.client(ADMIN).get("/analytics/trackers/9999").status_code == 404


def test_risk_and_competitor_pills_open_only_the_calls_that_name_them(team):
    page = unescape(team.client(ADMIN).get("/analytics").text)
    assert "/analytics/meetings?days=30&risk=budget+not+confirmed" in page
    assert "/analytics/meetings?days=30&competitor=Availity" in page
    admin = team.client(ADMIN)
    risky = unescape(admin.get("/analytics/meetings?days=30&risk=budget+not+confirmed").text)
    assert "Northwind pricing" in risky and "Initech intro" not in risky and "budget not confirmed" in risky
    rival = unescape(admin.get("/analytics/meetings?days=30&competitor=availity").text)
    assert "Northwind pricing" in rival and "Initech intro" not in rival


def test_a_competitor_pill_opens_as_many_calls_as_it_counts():
    named = report(201, 1, competition="Availity")
    listed = report(202, 1)
    listed = listed.model_copy(update={"analysis": listed.analysis.model_copy(
        update={"competitors": [Competitor(name="Availity", context="they use it for claims")]})})
    assert competitors([named, listed]) == [("Availity", 1)]
    assert [s.meeting.meeting_id for s in (named, listed) if matches_label(s, competitor="availity")] == [201]


# ---- scanning past transcripts -------------------------------------------------------------------------------------
def test_backfill_scans_every_analysed_meeting_it_can_read_and_counts(world):
    add(world, name="Backlog", phrases="CAQH backlog")
    world.service.store.save(report(6, 1, title="Acme discovery"))
    world.service.store.save(report(7, 1, title="Acme follow-up"))       # meeting 7 is gone from the engine
    world.service.store.save(report(8, 424242, title="Nobody's call"))  # no Dialo person owns that engine account
    counts = backfill(world.service, world.accounts, store_of(world))
    assert (counts.scanned, counts.with_hits, counts.hits, counts.skipped) == (1, 1, 1, 2)
    assert len(store_of(world).hits_for(6)) == 1


def test_one_unreadable_call_does_not_stop_the_backfill(tmp_path, monkeypatch):
    w = World(tmp_path, rows=[ROW, dict(ROW, id=9, native_meeting_id="2909")])
    w.client(ADMIN)
    add(w, name="Backlog", phrases="CAQH backlog")
    for meeting in (6, 9):
        w.service.store.save(report(meeting, 1, title=f"Acme call {meeting}"))
    read, tries = w.service.transcript, []

    def captions_stuck_once(engine, meeting_id, settled=False):
        tries.append(meeting_id)
        if len(tries) == 1:
            raise subprocess.TimeoutExpired("captions", 30)
        return read(engine, meeting_id, settled=settled)
    monkeypatch.setattr(w.service, "transcript", captions_stuck_once)
    counts = backfill(w.service, w.accounts, store_of(w))
    assert (counts.scanned, counts.skipped, counts.hits) == (1, 1, 1)


def test_a_backfill_never_freezes_the_transcript_of_a_call_still_settling(tmp_path, monkeypatch):
    just_ended = (datetime.now(timezone.utc) - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%S")
    w = World(tmp_path, rows=[dict(ROW, end_time=just_ended)])
    w.client(ADMIN)
    add(w, name="Backlog", phrases="CAQH backlog")
    w.service.store.save(report(6, 1, title="Acme discovery"))
    assert backfill(w.service, w.accounts, store_of(w)).scanned == 1
    later = [{"speaker": "Sam", "text": "The last words of the call", "start": 9, "completed": True}]
    monkeypatch.setattr(FakeEngine, "segments", lambda self, meeting_id: later)     # the last lines land
    _source, lines = w.service.transcript(w.operator_engine, 6, settled=True)
    assert [line.text for line in lines] == ["The last words of the call"]


def test_the_backfill_command_prints_its_counts(world, monkeypatch, capsys):
    from dialo_intel import cli
    data = ["--data-dir", str(world.settings.data_dir), "trackers-backfill"]
    assert cli.main(data) == 0 and "No trackers are switched on" in capsys.readouterr().out
    add(world, name="Backlog", phrases="CAQH backlog")
    world.service.store.save(report(6, 1, title="Acme discovery"))
    monkeypatch.setattr(cli, "build_service", lambda settings: world.service)
    monkeypatch.setattr(cli, "build_accounts", lambda settings: world.accounts)
    assert cli.main(data) == 0
    assert "1 meeting(s) scanned, 1 with a tracker, 1 hit(s); 0 skipped" in capsys.readouterr().out


def test_an_admin_can_scan_past_calls_from_the_page(world):
    templates = make_templates()
    world.use_router(trackers_router(world.service, world.accounts, world.settings, Pages(templates),
                                     world_access(world), run_later=lambda job: job()))
    add(world, name="Backlog", phrases="CAQH backlog")
    world.service.store.save(report(6, 1, title="Acme discovery"))
    assert world.client("sam@atlas.test").post(f"{HERE}/backfill", headers=ORIGIN,
                                               follow_redirects=False).status_code == 403
    done = world.client(ADMIN).post(f"{HERE}/backfill", headers=ORIGIN, follow_redirects=False)
    assert done.status_code == 303 and len(store_of(world).hits_for(6)) == 1
    assert "1 call scanned" in unescape(world.client(ADMIN).get(HERE).text)


def world_access(world):
    from dialo_intel.web_meetings import MeetingAccess
    return MeetingAccess(world.service, world.accounts)


# ---- alerts: the bell and email, only for people who may open the meeting ---------------------------------------------
class FakeMail:
    def __init__(self):
        self.sent = []

    def send_later(self, user, title, meeting_id, found):
        self.sent.append((user.email, meeting_id, tuple(t.name for t, _hit in found)))


@pytest.fixture
def collab(tmp_path, monkeypatch):
    return make_world(tmp_path, monkeypatch)


def scanner_for(world, mail, **extra):
    notes = NotificationStore(world.settings.data_dir / "dialo.db")
    alerts = TrackerAlerts(world.service, world.accounts, world.access, notes, mail)
    return TrackerScanner(store_of(world), world.service, alerts=alerts, run_later=lambda job: job(), **extra), notes


def test_alert_recipients_hear_once_through_the_bell_and_email(collab):
    mail = FakeMail()
    add(collab, alert_to=[str(user(collab, ANA).id), str(user(collab, MANAGER).id)])
    scanner, notes = scanner_for(collab, mail)
    scanner.after_analysis(MEETING, "whisper", said("Hi", "Rival Co quoted less"))
    [note] = notes.recent(user(collab, ANA).id)
    assert note.kind == "tracker" and "Rival Co" in note.text and note.link == f"/meetings/{MEETING}?t=10"
    assert [n.kind for n in notes.recent(user(collab, MANAGER).id)] == ["tracker"]
    assert sorted(m[0] for m in mail.sent) == [ANA, MANAGER]
    add(collab, name="Hurting", phrases="hurting")                       # a rescan: the same hit is not news again
    scanner.after_analysis(MEETING, "whisper", said("Hi", "Rival Co quoted less"))
    assert len(notes.recent(user(collab, ANA).id)) == 1 and len(mail.sent) == 2


def test_the_alert_email_names_the_tracker_and_opens_the_moment(world):
    from dialo_intel.tracker_alerts import TrackerMailer
    rival = add(world)
    [hit] = phrase_hits(said("Hi", "Rival Co <b>quoted</b> less"), [rival], "whisper")
    admin = world.accounts.users.by_email(ADMIN)
    email = TrackerMailer(world.service, world.accounts, world.settings).email(admin, "Acme pricing", 6, [(rival, hit)])
    assert email.subject == "Rival Co came up in Acme pricing" and email.to == (ADMIN,)
    assert "/meetings/6?t=10" in email.html and "/meetings/6?t=10" in email.text
    assert "<b>quoted</b>" not in email.html and "&lt;b&gt;quoted" in email.html     # what was said is escaped
    assert email.key == f"tracker:6:{admin.id}:{rival.id}"


def test_nobody_hears_about_a_meeting_they_cannot_open(collab):
    mail = FakeMail()
    make_private(collab)
    add(collab, alert_to=[str(user(collab, u).id) for u in (ANA, BEN, MANAGER)])
    scanner, notes = scanner_for(collab, mail)
    scanner.after_analysis(MEETING, "whisper", said("Rival Co quoted less"))
    assert notes.recent(user(collab, BEN).id) == [] and notes.recent(user(collab, MANAGER).id) == []
    assert [m[0] for m in mail.sent] == [ANA]                            # on the invite: part of the private meeting


def test_an_old_analysis_found_by_a_rescan_does_not_alert(collab):
    mail = FakeMail()
    stored = collab.service.store.get(MEETING)
    collab.service.store.save(stored.model_copy(update={"analyzed_at": datetime.now(timezone.utc) - timedelta(days=3)}))
    add(collab, alert_to=[str(user(collab, ANA).id)])
    scanner, notes = scanner_for(collab, mail)
    scanner.after_analysis(MEETING, "whisper", said("Rival Co quoted less"))
    assert store_of(collab).hits_for(MEETING) and notes.recent(user(collab, ANA).id) == [] and mail.sent == []


def test_a_concept_tracker_is_checked_once_per_analysis(collab):
    class Llm:
        calls = 0

        def complete_json(self, **kwargs):
            Llm.calls += 1
            return {"matches": [{"topic": 1, "quote": "the price is way above what we pay"}]}
    collab.service.llm = Llm()
    pushback = add(collab, name="Pricing pushback", category="objection", phrases="", concept="Price objections",
                   alert_to=[str(user(collab, ANA).id)])
    scanner, notes = scanner_for(collab, FakeMail())
    lines = said("Hello", "Honestly the price is way above what we pay")
    scanner.after_analysis(MEETING, "whisper", lines)
    scanner.after_analysis(MEETING, "whisper", lines)
    assert Llm.calls == 1
    [hit] = store_of(collab).hits_for(MEETING)
    assert hit.kind == "concept" and hit.tracker_id == pushback.id and hit.seconds == 10.0
    assert [n.kind for n in notes.recent(user(collab, ANA).id)] == ["tracker"]
    assert re.search(r"Pricing pushback", notes.recent(user(collab, ANA).id)[0].text)


def test_a_failed_concept_check_is_tried_again_later_not_lost(collab):
    class Flaky:
        calls = 0

        def complete_json(self, **kwargs):
            Flaky.calls += 1
            if Flaky.calls == 1:
                raise RuntimeError("model busy")
            return {"matches": [{"topic": 1, "quote": "the price is way above what we pay"}]}
    collab.service.llm = Flaky()
    add(collab, name="Pricing pushback", category="objection", phrases="", concept="Price objections")
    clock = [datetime.now(timezone.utc)]
    scanner, _notes = scanner_for(collab, FakeMail(), clock=lambda: clock[0])
    lines = said("Hello", "Honestly the price is way above what we pay")
    scanner.after_analysis(MEETING, "whisper", lines)
    scanner.after_analysis(MEETING, "whisper", lines)                    # straight after: the model is left alone
    assert Flaky.calls == 1 and store_of(collab).hits_for(MEETING) == []
    clock[0] += timedelta(minutes=20)
    scanner.after_analysis(MEETING, "whisper", lines)
    assert Flaky.calls == 2 and [h.kind for h in store_of(collab).hits_for(MEETING)] == ["concept"]


def test_concept_hits_that_could_not_be_saved_wait_before_the_ai_is_asked_again(collab, monkeypatch):
    class Llm:
        calls = 0

        def complete_json(self, **kwargs):
            Llm.calls += 1
            return {"matches": [{"topic": 1, "quote": "the price is way above what we pay"}]}
    collab.service.llm = Llm()
    add(collab, name="Pricing pushback", category="objection", phrases="", concept="Price objections")
    clock = [datetime.now(timezone.utc)]
    scanner, _notes = scanner_for(collab, FakeMail(), clock=lambda: clock[0])
    saves = [0]
    keep = scanner.store.save_concepts

    def save_once_broken(*args):
        saves[0] += 1
        if saves[0] == 1:
            raise RuntimeError("database is locked")
        return keep(*args)
    monkeypatch.setattr(scanner.store, "save_concepts", save_once_broken)
    lines = said("Hello", "Honestly the price is way above what we pay")
    scanner.after_analysis(MEETING, "whisper", lines)
    scanner.after_analysis(MEETING, "whisper", lines)                    # straight after: the model is left alone
    assert Llm.calls == 1 and store_of(collab).hits_for(MEETING) == []
    clock[0] += timedelta(minutes=20)
    scanner.after_analysis(MEETING, "whisper", lines)
    assert Llm.calls == 2 and [h.kind for h in store_of(collab).hits_for(MEETING)] == ["concept"]


def test_concept_checks_wait_in_the_analysis_line(collab):
    from dialo_intel.analysis_queue import AnalysisQueue
    from tests.test_analysis_reliability import wait_until

    class Llm:
        calls = 0

        def complete_json(self, **kwargs):
            Llm.calls += 1
            return {"matches": [{"topic": 1, "quote": "the price is way above what we pay"}]}
    collab.service.llm = Llm()
    collab.service.queue = AnalysisQueue(workers=1)
    add(collab, name="Pricing pushback", category="objection", phrases="", concept="Price objections")
    notes = NotificationStore(collab.settings.data_dir / "dialo.db")
    alerts = TrackerAlerts(collab.service, collab.accounts, collab.access, notes, FakeMail())
    scanner = TrackerScanner(store_of(collab), collab.service, alerts=alerts)      # no run_later: the real line
    analysing = threading.Event()
    collab.service.queue.submit(MEETING, lambda: analysing.wait(5))       # an analysis holds the one worker
    assert wait_until(lambda: collab.service.queue.running == 1)
    scanner.after_analysis(MEETING, "whisper", said("Hello", "Honestly the price is way above what we pay"))
    assert collab.service.queue.waiting == 1 and Llm.calls == 0         # waiting its turn, not on a thread of its own
    analysing.set()
    assert wait_until(lambda: [h.kind for h in store_of(collab).hits_for(MEETING)] == ["concept"])
    assert Llm.calls == 1 and wait_until(lambda: collab.service.queue.running == collab.service.queue.waiting == 0)


def test_a_new_concept_check_is_not_lost_while_the_last_one_is_still_sending_alerts(collab):
    from dialo_intel.analysis_queue import AnalysisQueue
    from dialo_intel.tracker_scan import concept_signature
    from tests.test_analysis_reliability import wait_until

    class Llm:
        calls = 0

        def complete_json(self, **kwargs):
            Llm.calls += 1
            return {"matches": [{"topic": 1, "quote": "the price is way above what we pay"}]}

    class SlowAlerts:
        def __init__(self):
            self.sending, self.release, self.sent = threading.Event(), threading.Event(), 0

        def send(self, meeting_id, trackers, hits):
            self.sent += 1
            self.sending.set()
            self.release.wait(5)
    collab.service.llm, collab.service.queue = Llm(), AnalysisQueue(workers=2)
    pushback = add(collab, name="Pricing pushback", category="objection", phrases="", concept="Price objections")
    alerts = SlowAlerts()
    scanner = TrackerScanner(store_of(collab), collab.service, alerts=alerts)      # no run_later: the real line
    lines = said("Hello", "Honestly the price is way above what we pay")
    scanner.after_analysis(MEETING, "whisper", lines)
    assert wait_until(alerts.sending.is_set)                              # the first check is sending its alerts
    edited = store_of(collab).save(replace(pushback, concept="Pushback on the price"), ADMIN)
    scanner.after_analysis(MEETING, "whisper", lines)                    # the description changed: check again
    alerts.release.set()
    assert wait_until(lambda: Llm.calls == 2)
    assert wait_until(lambda: (store_of(collab).concept_key(MEETING) or "").endswith(concept_signature([edited])))


def test_ai_matches_go_once_the_tracker_has_no_description(collab):
    class Llm:
        def complete_json(self, **kwargs):
            return {"matches": [{"topic": 1, "quote": "the price is way above what we pay"}]}
    collab.service.llm = Llm()
    pushback = add(collab, name="Pricing pushback", category="objection", phrases="steep", concept="Price objections")
    scanner, _notes = scanner_for(collab, FakeMail())
    lines = said("That is steep", "Honestly the price is way above what we pay")
    scanner.after_analysis(MEETING, "whisper", lines)
    assert sorted(h.kind for h in store_of(collab).hits_for(MEETING)) == ["concept", "phrase"]
    store_of(collab).save(replace(pushback, concept=""), ADMIN)
    scanner.after_analysis(MEETING, "whisper", lines)
    assert [h.kind for h in store_of(collab).hits_for(MEETING)] == ["phrase"]


def test_deleting_a_meeting_takes_its_title_out_of_the_tracker_email_log(world):
    from dialo_intel.email_log import EmailLog
    from dialo_intel.meeting_purge import DELETED_SUBJECT, MeetingTraces
    sent = EmailLog(world.settings.data_dir / "dialo.db")
    sent.record("tracker", "tracker:6:1:3", [ADMIN], "Rival Co came up in Acme pricing", "Dialo trackers", ok=True)
    sent.record("tracker", "tracker:61:1:3", [ADMIN], "Rival Co came up in Globex renewal", "Dialo trackers", ok=True)
    MeetingTraces.at(world.settings.data_dir).forget(6)
    assert sorted(e["subject"] for e in sent.entries()) == [DELETED_SUBJECT, "Rival Co came up in Globex renewal"]


def test_deleting_a_meeting_forgets_its_hits(collab):
    add(collab)
    scanner, _notes = scanner_for(collab, FakeMail())
    scanner.after_analysis(MEETING, "whisper", said("Rival Co"))
    for forget in getattr(collab.service, "forget_listeners", ()):
        forget(MEETING)
    assert store_of(collab).hits_for(MEETING) == []
