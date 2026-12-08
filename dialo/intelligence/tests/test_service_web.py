import time
from datetime import datetime, timedelta, timezone

import pytest

from dialo_intel.engine_client import meeting_ref
from dialo_intel.models import Analysis, MeetingRef, StoredAnalysis
from dialo_intel.service import is_settled
from dialo_intel.store import Store
from dialo_intel.web import clean_meeting_url
from tests.fakes import ORIGIN as SAME_ORIGIN
from tests.fakes import ROW, World
from tests.test_analyze import SAMPLE

ADMIN = "admin@example.test"


def make(tmp_path, rows=None, token=""):
    world = World(tmp_path, rows=rows, hubspot_token=token)
    client = world.client(ADMIN)                     # the first sign-in: admin, operator account
    return world.service, world.operator_engine, world.captions, client


@pytest.fixture
def setup(tmp_path):
    return make(tmp_path)


def test_store_round_trip_sync_log_and_unloadable_rows(tmp_path):
    store = Store(tmp_path / "s.db")
    stored = StoredAnalysis(meeting=MeetingRef(platform="teams", native_id="1", meeting_id=7),
                            transcript_source="whisper", analysis=Analysis.model_validate(SAMPLE),
                            analyzed_at=datetime(2026, 12, 7, tzinfo=timezone.utc))
    store.save(stored)
    assert store.get(7).analysis.summary == stored.analysis.summary
    assert store.keys() == {"7"}
    store.log_sync(7, "preview", None, {"steps": []}, None)
    assert store.last_sync(7)["mode"] == "preview" and store.last_live_sync(7) is None
    store._db.execute("INSERT INTO analyses (meeting_key, analyzed_at, payload, owner_id) VALUES ('8', '2026-12-08', '{\"broken\": true}', NULL)")
    assert [s.meeting.meeting_id for s in store.all()] == [7]       # old/bad rows don't break pages
    assert store.all(owner_id=1) == [] and store.adopt_unowned(1) == 2
    assert [s.meeting.meeting_id for s in store.all(owner_id=1)] == [7] and store.owner_of(7) == 1


def test_store_reads_every_meeting_asked_for_however_many(tmp_path):
    import sqlite3
    store = Store(tmp_path / "s.db")
    store._db.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)  # all SQLite before 3.32 allows in one statement
    ids = list(range(1, 1203))                                   # well past one IN (...) batch
    store.remember_meetings([{"id": i, "user_id": 1, "platform": "teams", "native_meeting_id": str(i)} for i in ids])
    with store._db:                                              # thousands of rows: one transaction, not one each
        store._db.executemany("INSERT INTO analyses (meeting_key, analyzed_at, payload, owner_id) VALUES (?, ?, ?, 1)", [
            (str(i), "2026-12-07", StoredAnalysis(meeting=MeetingRef(platform="teams", native_id=str(i), meeting_id=i),
                                                  transcript_source="whisper", analysis=Analysis.model_validate(SAMPLE),
                                                  analyzed_at=datetime(2026, 12, 7, tzinfo=timezone.utc)).model_dump_json())
            for i in ids])
        store._db.executemany("INSERT INTO hubspot_syncs (meeting_key, mode, deal_id, plan, created_at) "
                              "VALUES (?, 'live', ?, '{}', '2026-12-07')", [(str(i), f"d{i}") for i in ids])
        store._db.execute("INSERT INTO hubspot_syncs (meeting_key, mode, deal_id, plan, created_at) "
                          "VALUES ('3', 'live', 'moved', '{}', '2026-12-08')")
    asked = ids + ids[:10]                                       # repeats are read once
    rows = store.meeting_rows(asked)
    assert len(rows) == len(ids) and rows[1]["id"] == 1 and rows[1202]["native_meeting_id"] == "1202"
    reports = store.get_many(asked)
    assert len(reports) == len(ids) and reports["1202"].meeting.meeting_id == 1202
    deals = store.deal_ids(asked)
    assert len(deals) == len(ids) and deals["1"] == "d1" and deals["1202"] == "d1202"
    assert deals["3"] == "moved"                                 # the deal it was last sent to


def test_store_upgrades_a_database_from_before_sign_in(tmp_path):
    import sqlite3

    old = sqlite3.connect(tmp_path / "old.db")
    old.execute("CREATE TABLE analyses (meeting_key TEXT PRIMARY KEY, analyzed_at TEXT NOT NULL, payload TEXT NOT NULL)")
    old.commit()
    old.close()
    store = Store(tmp_path / "old.db")
    assert store.owner_of(1) is None and store.all() == []


def test_engine_times_are_utc():
    assert meeting_ref(ROW).started_at == datetime(2026, 12, 7, 10, 25, 50, tzinfo=timezone.utc)


def test_service_picks_the_richer_transcript_and_caches_only_settled_meetings(setup):
    service, engine, captions, _ = setup
    assert service.analyze(engine, 6).transcript_source == "whisper"
    service.transcript(engine, 6, settled=True)
    service.transcript(engine, 6, settled=True)
    assert captions.calls == 1              # the analysis filled the cache; page loads reuse it
    assert service.analyze_pending([engine]) == []  # already analysed


def test_auto_analysis_waits_for_the_meeting_to_settle_and_skips_old_meetings(tmp_path):
    ended = datetime(2026, 12, 7, 10, 38, 10, tzinfo=timezone.utc)
    service, engine, *_ = make(tmp_path)
    assert not is_settled(ROW, now=ended + timedelta(minutes=1))
    assert service.analyze_pending([engine], now=ended + timedelta(minutes=1)) == []
    assert service.analyze_pending([engine], now=ended + timedelta(days=3)) == []       # outside the lookback
    assert service.analyze_pending([engine], now=ended + timedelta(minutes=5)) == [6]
    assert service.store.owner_of(6) == 1                                              # kept per account


def test_hubspot_preview_requires_an_analysis_and_never_sends(setup):
    service, engine, *_ = setup
    with pytest.raises(RuntimeError):
        service.hubspot(6, None, live=False)
    service.analyze(engine, 6)
    outcome = service.hubspot(6, "123", live=False)
    assert outcome["results"] is None and outcome["plan"]["steps"][0]["kind"] == "create-meeting"


def test_live_send_resumes_after_a_failure_and_refuses_to_send_twice(tmp_path, monkeypatch):
    from dialo_intel import service as service_module

    service, engine, *_ = make(tmp_path, token="tok")
    service.analyze(engine, 6)
    calls = []

    def fake_send(plan, token, skip=0):
        calls.append(skip)
        if len(calls) == 1:     # first attempt: meeting created, then the task fails
            return [{"index": 0, "kind": "create-meeting", "ok": True}, {"index": 1, "kind": "create-task", "ok": False}]
        return [{"index": i, "kind": s.kind, "ok": True} for i, s in enumerate(plan.steps) if i >= skip]

    monkeypatch.setattr(service_module, "send_plan", fake_send)
    service.hubspot(6, "123", live=True)
    service.hubspot(6, "123", live=True)
    assert calls == [0, 1]                  # the retry skipped the meeting that already exists
    with pytest.raises(RuntimeError, match="Already sent"):
        service.hubspot(6, "123", live=True)


def test_pages_render_and_carry_security_headers(setup):
    service, engine, _, client = setup
    home = client.get("/")
    assert "Send Dialo Notetaker" in home.text and home.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in home.headers["content-security-policy"]
    assert home.headers["cache-control"] == "no-store"
    service.analyze(engine, 6)
    page = client.get("/meetings/6").text
    assert "Acme Health wants faster provider credentialing." in page and "BANT" in page
    assert "Weekly digest" in client.get("/digest").text


def test_dns_rebinding_hosts_are_refused(setup):
    *_, client = setup
    assert client.get("/", headers={"host": "attacker.example"}).status_code == 400


def test_cross_site_posts_are_refused(setup):
    _, engine, _, client = setup
    response = client.post("/join", data={"meeting_url": "https://teams.microsoft.com/meet/1"},
                           headers={"origin": "https://evil.example"})
    assert response.status_code == 403 and engine.sent == []


@pytest.mark.parametrize("url", [
    "https://evil.com\\.teams.microsoft.com/x", "https://user@teams.microsoft.com/x",
    "https://teams.microsoft.com:8443/x", "http://teams.microsoft.com/x", "https://teams.microsoft.com.evil.io/x",
    "https://evil.example/teams.microsoft.com",
])
def test_meeting_link_check_rejects_tricks(url):
    assert clean_meeting_url(url) is None


def test_meeting_link_check_keeps_real_links():
    assert clean_meeting_url(" https://Teams.Microsoft.com/meet/123?p=abc ") == "https://teams.microsoft.com/meet/123?p=abc"


def test_join_validates_the_link_and_sends_the_bot(setup):
    _, engine, _, client = setup
    bad = client.post("/join", data={"meeting_url": "https://evil.example/x"}, headers=SAME_ORIGIN,
                      follow_redirects=False)
    assert bad.status_code == 303 and "error=" in bad.headers["location"] and engine.sent == []
    ok = client.post("/join", data={"meeting_url": "https://teams.microsoft.com/meet/123?p=x"}, headers=SAME_ORIGIN,
                     follow_redirects=False)
    assert ok.status_code == 303 and engine.sent[0][0] == "https://teams.microsoft.com/meet/123?p=x"


def test_analyse_button_runs_in_the_background(setup):
    service, _, _, client = setup
    response = client.post("/meetings/6/analyze", headers=SAME_ORIGIN, follow_redirects=False)
    assert response.status_code == 303
    for _ in range(50):
        if service.store.get(6):
            break
        time.sleep(0.05)
    assert service.store.get(6) is not None


def test_live_send_is_blocked_without_a_token_and_deal_id_must_be_numeric(setup):
    service, engine, _, client = setup
    service.analyze(engine, 6)
    live = client.post("/meetings/6/hubspot", data={"deal_id": "1", "action": "send"}, headers=SAME_ORIGIN,
                       follow_redirects=False)
    assert "HUBSPOT_TOKEN" in live.headers["location"].replace("+", " ")
    bad = client.post("/meetings/6/hubspot", data={"deal_id": "12; drop", "action": "preview"}, headers=SAME_ORIGIN,
                      follow_redirects=False)
    assert "error=" in bad.headers["location"]
    good = client.post("/meetings/6/hubspot", data={"deal_id": "42", "action": "preview"}, headers=SAME_ORIGIN,
                       follow_redirects=False)
    assert "message=" in good.headers["location"] and service.store.last_sync(6)["deal_id"] == "42"


def test_stop_button_stops_the_bot(setup):
    _, engine, _, client = setup
    response = client.post("/meetings/6/stop", headers=SAME_ORIGIN, follow_redirects=False)
    assert response.status_code == 303 and engine.stopped == ("teams", "2908")


def test_recording_plays_through_dialo(setup):
    *_, client = setup
    response = client.get("/meetings/6/recording")
    assert response.status_code == 200 and response.content == b"OGG!"
    assert response.headers["content-type"] == "audio/webm"
    assert client.get("/meetings/6").text.count('src="/meetings/6/recording"') == 1


def test_a_live_meeting_page_updates_itself_and_offers_stop(tmp_path):
    live = dict(ROW, status="active", end_time=None)
    *_, client = make(tmp_path, rows=[live])
    page = client.get("/meetings/6").text
    assert 'data-live-poll="10"' in page and 'http-equiv="refresh"' not in page and "/meetings/6/stop" in page


def test_no_page_shows_the_upstream_name(setup):
    service, engine, _, client = setup
    service.analyze(engine, 6)
    pages = [client.get(path).text.lower()
             for path in ("/", "/meetings/6", "/digest", "/calendar", "/admin/users", "/digest?scope=team")]
    pages.append(client.post("/join", data={"meeting_url": "x"}, headers=SAME_ORIGIN).text.lower())
    pages.append(client.post("/logout", headers=SAME_ORIGIN).text.lower())        # lands on sign-in
    assert len(pages) == 8 and all("vexa" not in page for page in pages)


def test_the_engine_agent_is_the_dialo_agent_in_git_history():
    """The engine's agent commits as "vexa-agent" (or "vexa agent"); the workspace shows it as the Dialo agent."""
    from dialo_intel.workspace_client import shown_author
    for engine_name in ("vexa-agent", "vexa agent", "Vexa Agent", "vexa_agent", "vexa", " vexa-agent "):
        assert shown_author(engine_name) == "Dialo agent", engine_name
    assert shown_author("Priya Nair") == "Priya Nair" and shown_author("you") == "you" and shown_author(None) == ""
    assert shown_author("vexa-agent-fork") == "Dialo"                    # only the agent's own name is the agent
