"""Retention and legal hold: limits that are off until an admin sets them, a daily run with a frozen clock and a fake
engine for each kind of data, holds that override deletion, the dry run, and the admin page."""
from datetime import datetime, timedelta, timezone
from html import unescape

import pytest

from dialo_intel import audit_log
from dialo_intel.cli_retention import preview_lines
from dialo_intel.engine_client import EngineError
from dialo_intel.models import Analysis, MeetingRef, StoredAnalysis
from dialo_intel.retention import Limits, RetentionStore, due, next_deletions
from dialo_intel.retention_job import RetentionJob, build_job
from tests.fakes import ORIGIN, ROW, World
from tests.test_analyze import SAMPLE

ADMIN, SAM = "admin@example.test", "sam@example.test"
NOW = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
LIMITS = Limits(recordings=90, transcripts=365, notes=730)


def finished(meeting_id, days_ago, guests=("dana@northwind.test",), status="completed", owner=1):
    ended = NOW - timedelta(days=days_ago)
    return {**ROW, "id": meeting_id, "user_id": owner, "status": status, "native_meeting_id": str(meeting_id),
            "start_time": (ended - timedelta(minutes=30)).isoformat(), "end_time": ended.isoformat(),
            "data": {"title": f"Meeting {meeting_id}", "attendees": [{"email": g} for g in guests]}}


def kinds(found):
    return {(c.meeting_id, c.kind) for c in found}


# ---- what is due (pure) ------------------------------------------------------------------------------------------
def test_nothing_is_due_until_an_admin_sets_a_limit():
    assert due([finished(1, 5000)], {1: NOW - timedelta(days=5000)}, Limits(), frozenset(), frozenset(), NOW) == []


def test_each_kind_is_due_after_its_own_limit():
    rows = [finished(1, 100), finished(2, 400), finished(3, 30), finished(4, 800)]
    analysed = {1: NOW - timedelta(days=100), 3: NOW - timedelta(days=30)}
    assert kinds(due(rows, analysed, LIMITS, frozenset(), frozenset(), NOW)) == {(1, "recordings"), (2, "transcripts"),
                                                                                 (4, "transcripts")}
    shorter_notes = Limits(recordings=90, notes=60)
    assert kinds(due(rows, analysed, shorter_notes, frozenset(), frozenset(), NOW)) == {
        (1, "recordings"), (1, "notes"), (2, "recordings"), (4, "recordings")}


def test_a_hold_keeps_a_meeting_whole():
    rows = [finished(1, 400), finished(2, 400, guests=("kim@lawfirm.test",)), finished(3, 400, guests=("x@acme.test",))]
    limits = Limits(transcripts=365, hold_domains=frozenset({"lawfirm.test"}), hold_emails=frozenset({"x@acme.test"}))
    assert kinds(due(rows, {}, limits, frozenset({1}), frozenset(), NOW)) == set()


def test_live_and_planned_meetings_are_never_due_and_done_work_isnt_repeated():
    rows = [finished(1, 400, status="active"), finished(2, 400, status="scheduled"), finished(3, 100)]
    assert kinds(due(rows, {}, LIMITS, frozenset(), frozenset({(3, "recordings")}), NOW)) == set()


def test_notes_whose_meeting_is_gone_from_the_engine_still_expire():
    assert kinds(due([], {9: NOW - timedelta(days=800)}, LIMITS, frozenset(), frozenset(), NOW)) == {(9, "notes")}


def test_the_meeting_page_dates_come_soonest_first_and_never_after_the_meeting_goes():
    ended = NOW - timedelta(days=10)
    dates = next_deletions(ended, Limits(recordings=90, transcripts=365, notes=730), frozenset(), 1)
    assert [label for label, _ in dates] == ["Recording", "Meeting and transcript", "AI notes"]
    assert dates[0][1] == ended + timedelta(days=90) and dates[2][1] == ended + timedelta(days=365)


# ---- the run, with a fake engine ---------------------------------------------------------------------------------
def save_notes(world, meeting_id, ended):
    world.service.store.save(StoredAnalysis(
        meeting=MeetingRef(platform="teams", native_id=str(meeting_id), title=f"Meeting {meeting_id}",
                           meeting_id=meeting_id, owner_id=1, started_at=ended - timedelta(minutes=30), ended_at=ended),
        transcript_source="whisper", analysis=Analysis.model_validate(SAMPLE), analyzed_at=ended))


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path, rows=[finished(1, 100), finished(2, 400), finished(3, 800), finished(4, 10)])
    w.client(ADMIN)
    engine = w.operator_engine
    engine.recordings = {1: [11, 12], 2: [21], 3: [31], 4: [41]}
    engine.recording_ids = lambda mid: list(engine.recordings.get(mid, []))
    engine.removed, engine.recording_fails = [], set()

    def delete_recording(rid):
        if rid in engine.recording_fails:
            raise EngineError("The Dialo meeting engine refused that (409).", 409)
        engine.removed.append(rid)
        engine.recordings = {m: [r for r in ids if r != rid] for m, ids in engine.recordings.items()}
        return {}
    engine.delete_recording = delete_recording
    for mid, days in ((1, 100), (2, 400), (4, 10)):
        save_notes(w, mid, NOW - timedelta(days=days))
    return w


def job_for(world):
    return build_job(world.service, world.accounts, world.settings, clock=lambda: NOW)


def store(world):
    return RetentionStore.at(world.settings.data_dir)


def test_with_no_limits_the_run_deletes_nothing(world):
    assert job_for(world).run_if_due() is None
    assert world.operator_engine.removed == [] and world.operator_engine.deleted == []


def test_a_run_deletes_each_kind_past_its_limit_and_is_on_record(world):
    store(world).save_limits(LIMITS)
    result = job_for(world).run_if_due()
    engine = world.operator_engine
    assert sorted(engine.removed) == [11, 12] and sorted(engine.deleted) == [2, 3]
    assert world.service.store.get(2) is None and world.service.store.get(1) is not None
    assert result.deleted == {"recordings": 1, "transcripts": 2, "notes": 0} and result.failed == 0
    runs = world.accounts.users.search_audit(action=audit_log.RETENTION_RUN)
    assert len(runs) == 1 and runs[0]["actor"] == "Dialo" and "recordings 1" in runs[0]["detail"]
    each = world.accounts.users.search_audit(action="deleted by retention")
    assert sorted(r["meeting_id"] for r in each) == [1, 2, 3] and all("Meeting" not in r["detail"] for r in each)
    assert job_for(world).run_if_due() is None                         # once a day
    assert sorted(engine.removed) == [11, 12]


def test_notes_expire_while_the_transcript_stays(world):
    store(world).save_limits(Limits(notes=60))
    job_for(world).run_if_due()
    assert world.service.store.get(1) is None and world.service.store.get(2) is None
    assert world.service.store.get(4) is not None and world.operator_engine.deleted == []
    assert world.service.store.meeting_rows([1])                       # colleagues can still reach the meeting


def test_expired_notes_take_peoples_edits_to_them_along(world):
    from dialo_intel.notes_overlay_store import Editor, NotesOverlayStore
    edits = NotesOverlayStore(world.settings.data_dir / "dialo.db")
    edits.save_summary(1, "Dana agreed to the pilot.", Editor(1, "Admin"))
    store(world).save_limits(Limits(notes=60))
    job_for(world).run_if_due()
    assert edits.get(1).edits == ()


def test_expired_notes_take_what_was_made_from_them_along(world):
    from dialo_intel.accounts_view import MeetingFact, action_key
    from dialo_intel.deal_alert_store import DealAlertStore
    from dialo_intel.deal_alerts import DealWarning
    from dialo_intel.followup_store import FollowUpStore
    from dialo_intel.week_story import Story
    from dialo_intel.week_story_store import WeekStoryStore
    data = world.settings.data_dir / "dialo.db"
    warnings, stories, ticks = DealAlertStore(data), WeekStoryStore(data), FollowUpStore(data)

    def warning(mid):
        return DealWarning("competitor", "Competitor appeared", "medium", "high", f"Globex came up in Meeting {mid}.",
                           "How does Globex compare?", "northwind.test", "Northwind", mid, f"Meeting {mid}", 1)

    def ticked(mid):
        stored = world.service.store.get(mid)
        key = action_key(MeetingFact(stored=stored, row=None), stored.analysis.action_items[0])
        ticks.set_done(key, 1, True)
        return key
    for mid in (1, 4):
        warnings.record(warning(mid), NOW)
    keys = {mid: ticked(mid) for mid in (1, 4)}
    stories.put(1, "mine", "2026-W41", "fp", Story(("Northwind went quiet.",), "ai"), NOW - timedelta(days=50))
    stories.put(1, "mine", "2025-W29", "fp", Story(("An older week.",), "ai"), NOW - timedelta(days=500))
    store(world).save_limits(Limits(notes=60))
    job_for(world).run_if_due()
    assert world.service.store.get(1) is None and world.service.store.get(4) is not None
    assert warnings.by_key(warning(1).key) is None and warnings.by_key(warning(4).key) is not None
    assert ticks.done_keys(keys.values()) == {keys[4]}
    assert stories.get(1, "mine", "2026-W41") is None                  # written since the deleted notes
    assert stories.get(1, "mine", "2025-W29") is not None              # written before any of them


def test_expired_recordings_take_clip_links_cuts_of_them_along(world):
    from dialo_intel.retention_job import RECORDING_DELETED
    from dialo_intel.share_store import LinkOptions, ShareStore
    shares = ShareStore(world.settings.data_dir / "dialo.db")
    clip = LinkOptions(days=90, password="", show_recording=True, allow_download=False, restrict_to=(),
                       clip_start=1, clip_end=9)
    ready = {}
    for mid in (1, 4):
        ready[mid] = shares.create_link(mid, owner_id=1, created_by=1, options=clip, now=NOW)[1].id
        shares.set_clip(ready[mid], "ready", kind="audio", now=NOW)
        shares.clips_dir.mkdir(parents=True, exist_ok=True)
        shares.clip_path(ready[mid]).write_bytes(b"CLIP")
    cutting = shares.create_link(1, owner_id=1, created_by=1, options=clip, now=NOW)[1].id
    store(world).save_limits(Limits(recordings=90))
    job_for(world).run_if_due()
    assert sorted(world.operator_engine.removed) == [11, 12, 21, 31]
    ended = shares.link_by_id(ready[1])
    assert (ended.clip_state, ended.clip_error) == ("failed", RECORDING_DELETED) and not ended.clip_ready
    assert not shares.clip_path(ready[1]).exists() and ended.revoked_at is None     # the transcript part still works
    assert shares.link_by_id(cutting).clip_state == "failed"
    kept = shares.link_by_id(ready[4])                                  # its meeting's recording isn't due yet
    assert kept.clip_ready and shares.clip_path(ready[4]).read_bytes() == b"CLIP"


def test_notes_saved_without_a_time_zone_are_read_as_utc(world):
    save_notes(world, 5, (NOW - timedelta(days=800)).replace(tzinfo=None))     # notes kept by an older Dialo
    store(world).save_limits(LIMITS)
    result = job_for(world).run_if_due()
    assert result.failed == 0 and world.service.store.get(5) is None


def test_run_now_waits_while_another_run_is_going(world):
    store(world).save_limits(LIMITS)
    assert store(world).lease("another-process", timedelta(hours=2), datetime.now(timezone.utc))
    admin, engine = world.client(ADMIN), world.operator_engine
    busy = unescape(admin.post("/settings/retention/run", headers=ORIGIN).text)
    assert "already running" in busy and engine.removed == [] and engine.deleted == []
    store(world).release_lease("another-process")
    done = unescape(admin.post("/settings/retention/run", headers=ORIGIN).text)
    assert sorted(engine.deleted) == [2, 3] and "AI notes: 0" in done and "ai notes" not in done


def test_one_job_never_deletes_twice_at_once(world):
    """The server's daily run and an admin's Run now share one job (and so one lease holder)."""
    import threading
    store(world).save_limits(Limits(recordings=90))
    job, engine = job_for(world), world.operator_engine
    entered, release, delete = threading.Event(), threading.Event(), engine.delete_recording

    def slow_delete(recording_id):
        entered.set()
        release.wait(5)
        return delete(recording_id)
    engine.delete_recording = slow_delete
    first = threading.Thread(target=job.run)
    first.start()
    assert entered.wait(5)
    second = job.run()
    release.set()
    first.join(5)
    assert second.busy and sorted(engine.removed) == [11, 12, 21, 31]          # each recording once


def test_a_hold_overrides_deletion_and_blocks_the_delete_button(world):
    store(world).save_limits(LIMITS)
    admin = world.client(ADMIN)
    admin.post("/meetings/2/hold", data={"hold": "on"}, headers=ORIGIN)
    assert world.accounts.users.search_audit(action="placed a legal hold")
    job_for(world).run_if_due()
    assert 2 not in world.operator_engine.deleted and world.service.store.get(2) is not None
    refused = unescape(admin.post("/meetings/2/delete", data={"confirm": "delete"}, headers=ORIGIN).text)
    assert "legal hold" in refused and 2 not in world.operator_engine.deleted
    admin.post("/meetings/2/hold", data={"hold": "off"}, headers=ORIGIN)
    assert 2 not in store(world).holds()


def test_a_failed_delete_is_tried_again_next_run(world):
    store(world).save_limits(Limits(recordings=90))
    world.operator_engine.recording_fails = {12}
    first = job_for(world).run(actor="Dialo")
    assert first.failed == 1 and (1, "recordings") not in store(world).done()
    world.operator_engine.recording_fails = set()
    job_for(world).run(actor="Dialo")
    assert (1, "recordings") in store(world).done() and 12 in world.operator_engine.removed


def test_the_dry_run_lists_what_would_go_and_deletes_nothing(world):
    store(world).save_limits(LIMITS)
    preview = job_for(world).preview()
    assert kinds(preview.candidates) == {(1, "recordings"), (2, "transcripts"), (3, "transcripts")}
    lines = preview_lines(preview)
    assert any("Meeting 2" in line and "transcript" in line.lower() for line in lines)
    assert world.operator_engine.removed == [] and world.operator_engine.deleted == []


# ---- the pages ---------------------------------------------------------------------------------------------------
def test_only_admins_open_the_page_or_hold_a_meeting(world):
    sam = world.client(SAM)
    assert sam.get("/settings/retention", follow_redirects=False).status_code == 403
    assert sam.post("/meetings/2/hold", data={"hold": "on"}, headers=ORIGIN, follow_redirects=False).status_code == 403
    assert store(world).holds() == frozenset()


def test_an_admin_sets_limits_and_sees_the_preview(world):
    admin = world.client(ADMIN)
    bad = unescape(admin.post("/settings/retention", data={"recordings": "2"}, headers=ORIGIN).text)
    assert "7 to 3650" in bad and store(world).limits() == Limits()
    admin.post("/settings/retention", headers=ORIGIN, data={"recordings": "90", "transcripts": "365", "notes": "",
                                                            "hold_domains": "lawfirm.test", "hold_emails": ""})
    assert store(world).limits() == Limits(recordings=90, transcripts=365, hold_domains=frozenset({"lawfirm.test"}))
    assert world.accounts.users.search_audit(action="changed data retention")
    page = unescape(admin.get("/settings/retention?preview=1").text)
    assert "Meeting 2" in page and "Data retention" in page


def test_the_meeting_page_shows_when_its_parts_will_be_deleted(world):
    world.operator_engine.rows = [{**ROW, "end_time": "2026-12-07T10:38:10"}]
    admin = world.client(ADMIN)
    assert "Deleted after" not in admin.get("/meetings/6").text
    store(world).save_limits(Limits(recordings=90))
    page = unescape(admin.get("/meetings/6").text)
    assert "Recording" in page and "07 Mar 2027" in page and "Legal hold" in page


# ---- the engine calls and the command ---------------------------------------------------------------------------
def test_the_engine_client_lists_and_deletes_one_meetings_recordings():
    import httpx

    from dialo_intel.engine_client import EngineClient
    seen = []

    def handler(request: httpx.Request):
        seen.append((request.method, request.url.path, request.url.query.decode()))
        if request.method == "GET":
            return httpx.Response(200, json={"recordings": [{"id": 5, "meeting_id": 7}, {"id": 6, "meeting_id": 8}]})
        return httpx.Response(409 if request.url.path.endswith("/6") else 200, json={})

    engine = EngineClient("http://engine", "key", client=httpx.Client(base_url="http://engine",
                                                                      transport=httpx.MockTransport(handler)))
    assert engine.recording_ids(7) == [5]
    engine.delete_recording(5)
    with pytest.raises(EngineError) as refused:
        engine.delete_recording(6)
    assert refused.value.status == 409
    assert seen[1:] == [("DELETE", "/recordings/5", ""), ("DELETE", "/recordings/6", "")]


def test_dialo_retention_dry_run_prints_what_would_go(world, monkeypatch, capsys):
    from dialo_intel import cli
    store(world).save_limits(LIMITS)
    monkeypatch.setattr(cli, "_settings", lambda args: world.settings)
    monkeypatch.setattr(cli, "build_service", lambda settings: world.service)
    monkeypatch.setattr(cli, "build_accounts", lambda settings: world.accounts)
    assert cli.main(["retention", "--dry-run"]) == 0
    printed = capsys.readouterr().out
    assert "Meeting 2" in printed and "3 to delete" in printed
    assert world.operator_engine.removed == [] and world.operator_engine.deleted == []
