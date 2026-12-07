import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from dialo_intel.config import Settings
from dialo_intel.models import Analysis, Line, MeetingRef, StoredAnalysis
from dialo_intel.service import DialoService, is_settled
from dialo_intel.store import Store
from dialo_intel.engine_client import meeting_ref
from dialo_intel.web import clean_meeting_url, create_app
from tests.test_analyze import SAMPLE, FakeLlm

ROW = {"id": 6, "platform": "teams", "native_meeting_id": "2908", "status": "completed",
       "start_time": "2026-12-07T10:25:50", "end_time": "2026-12-07T10:38:10", "data": {}}
SAME_ORIGIN = {"origin": "http://127.0.0.1:3220"}


class FakeEngine:
    def __init__(self, rows=None):
        self.sent, self.rows = [], rows or [ROW]

    def meetings(self, limit=50):
        return self.rows

    def meeting(self, meeting_id):
        return next(r for r in self.rows if r["id"] == meeting_id)

    def segments(self, meeting_id):
        return [{"speaker": "Sam", "text": "Our CAQH backlog is hurting us", "start": 1, "completed": True}]

    def send_bot(self, url, name):
        self.sent.append((url, name))
        return {"status": "requested"}

    def stop_bot(self, platform, native_id):
        self.stopped = (platform, native_id)

    def recording_for(self, meeting_id):
        return {"id": 11, "media_id": 22, "format": "webm"} if meeting_id == 6 else None

    def media(self, recording_id, media_id, byte_range=None):
        return 200, {"content-type": "audio/webm", "content-length": "4"}, iter([b"OGG!"])


class FakeCaptions:
    def __init__(self):
        self.calls = 0

    def lines(self, meeting_id):
        self.calls += 1
        return [Line(speaker="Sam", text="hi", start_ms=0)]


def make(tmp_path, rows=None, token=""):
    engine, captions = FakeEngine(rows), FakeCaptions()
    service = DialoService(engine, captions, FakeLlm(SAMPLE), Store(tmp_path / "d.db"), "fake", hubspot_token=token)
    settings = Settings(data_dir=tmp_path, auto_analyze=False, port=3220, hubspot_token=token)
    client = TestClient(create_app(service, settings), base_url="http://127.0.0.1:3220")
    return service, engine, captions, client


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
    store._db.execute("INSERT INTO analyses VALUES ('8', '2026-12-08', '{\"broken\": true}')")
    assert [s.meeting.meeting_id for s in store.all()] == [7]       # old/bad rows don't break pages


def test_engine_times_are_utc():
    assert meeting_ref(ROW).started_at == datetime(2026, 12, 7, 10, 25, 50, tzinfo=timezone.utc)


def test_service_picks_the_richer_transcript_and_caches_only_settled_meetings(setup):
    service, _, captions, _ = setup
    assert service.analyze(6).transcript_source == "whisper"
    service.transcript(6, settled=True)
    service.transcript(6, settled=True)
    assert captions.calls == 1              # the analysis filled the cache; page loads reuse it
    assert service.analyze_pending() == []  # already analysed


def test_auto_analysis_waits_for_the_meeting_to_settle_and_skips_old_meetings(tmp_path):
    ended = datetime(2026, 12, 7, 10, 38, 10, tzinfo=timezone.utc)
    service, *_ = make(tmp_path)
    assert not is_settled(ROW, now=ended + timedelta(minutes=1))
    assert service.analyze_pending(now=ended + timedelta(minutes=1)) == []
    assert service.analyze_pending(now=ended + timedelta(days=3)) == []       # outside the lookback
    assert service.analyze_pending(now=ended + timedelta(minutes=5)) == [6]


def test_hubspot_preview_requires_an_analysis_and_never_sends(setup):
    service, *_ = setup
    with pytest.raises(RuntimeError):
        service.hubspot(6, None, live=False)
    service.analyze(6)
    outcome = service.hubspot(6, "123", live=False)
    assert outcome["results"] is None and outcome["plan"]["steps"][0]["kind"] == "create-meeting"


def test_live_send_resumes_after_a_failure_and_refuses_to_send_twice(tmp_path, monkeypatch):
    from dialo_intel import service as service_module

    service, *_ = make(tmp_path, token="tok")
    service.analyze(6)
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
    service, _, _, client = setup
    home = client.get("/")
    assert "Send the notetaker" in home.text and home.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in home.headers["content-security-policy"]
    service.analyze(6)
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
    service, _, _, client = setup
    service.analyze(6)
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


def test_a_live_meeting_page_refreshes_and_offers_stop(tmp_path):
    live = dict(ROW, status="active", end_time=None)
    *_, client = make(tmp_path, rows=[live])
    page = client.get("/meetings/6").text
    assert 'http-equiv="refresh"' in page and "/meetings/6/stop" in page


def test_no_page_shows_the_engine_name(setup):
    service, _, _, client = setup
    service.analyze(6)
    pages = [client.get(path).text.lower() for path in ("/", "/meetings/6", "/digest")]
    pages.append(client.post("/join", data={"meeting_url": "x"}, headers=SAME_ORIGIN).text.lower())
    assert all("engine" not in page.replace("/brand/", "") for page in pages)
