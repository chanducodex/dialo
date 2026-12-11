"""System health lists the meetings that ended in the last 24 h without notes, with the reason, and says how many
analyses are running; a private meeting the admin wasn't part of is counted but not named."""
from datetime import datetime, timedelta, timezone
from html import unescape

from dialo_intel.analysis_attempts import NO_TRANSCRIPT, OUTAGE
from dialo_intel.models import Analysis, MeetingRef, StoredAnalysis
from dialo_intel.private_store import PrivateStore
from tests.fakes import ROW, World
from tests.test_analyze import SAMPLE

ADMIN, SAM = "admin@example.test", "sam@example.test"


def ended(row_id: int, ago: timedelta, owner: int = 1, status: str = "completed", title: str = "") -> dict:
    end = datetime.now(timezone.utc) - ago
    return dict(ROW, id=row_id, user_id=owner, native_meeting_id=str(3000 + row_id), status=status,
                start_time=(end - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%S"),
                end_time=end.strftime("%Y-%m-%dT%H:%M:%S"), data={"title": title} if title else {})


def test_health_lists_meetings_without_notes_and_why(tmp_path):
    world = World(tmp_path)
    admin = world.client(ADMIN)
    world.client(SAM)
    sam = world.accounts.users.by_email(SAM)
    service, now = world.service, datetime.now(timezone.utc)
    rows = [ended(21, timedelta(hours=2), title="Acme renewal"), ended(22, timedelta(hours=1), title="Globex intro"),
            ended(23, timedelta(minutes=30), title="Initech demo"), ended(24, timedelta(days=3), title="Old call"),
            dict(ended(25, timedelta(minutes=5), title="Still going"), status="active", end_time=None),
            ended(26, timedelta(hours=1), owner=sam.engine_user_id, title="Sam's private chat")]
    service.store.remember_meetings(rows)
    service.attempts.failed(21, "Claude took too long to answer.", OUTAGE, now - timedelta(minutes=10))
    service.store.save(StoredAnalysis(meeting=MeetingRef(platform="teams", native_id="3023", meeting_id=23, owner_id=1),
                                      transcript_source="whisper", analysis=Analysis.model_validate(SAMPLE),
                                      analyzed_at=now))
    PrivateStore(world.settings.data_dir / "dialo.db").set_private(26, private=True, owner_engine_id=sam.engine_user_id,
                                                                    by_user_id=sam.id)
    page = admin.get("/admin/health").text.replace("&#39;", "'")
    assert "3 meetings ended in the last 24 h without notes, 1 after a failed analysis" in page
    assert 'href="/meetings/21">Acme renewal' in page and "took too long" in page
    assert "next try" not in page and "open it and press Analyse" in page     # automatic analysis is off here
    assert 'href="/meetings/22">Globex intro' in page and "Automatic analysis is off" in page
    assert "A private meeting" in page and "Sam's private chat" not in page and 'href="/meetings/26"' not in page
    for absent in ("Initech demo", "Old call", "Still going"):
        assert absent not in page
    assert "· 0 running" in page


def test_health_says_so_when_every_meeting_has_notes(tmp_path):
    world = World(tmp_path)
    page = world.client(ADMIN).get("/admin/health").text
    assert "Every meeting that ended in the last 24 h has notes." in page


def test_a_meeting_the_notetaker_never_recorded_says_why_instead_of_failed(tmp_path):
    world = World(tmp_path)
    row = dict(ended(41, timedelta(hours=1)), status="failed",
               data={"title": "Lobby only", "completion_reason": "awaiting_admission_timeout"})
    world.service.store.remember_meetings([row])
    world.service.attempts.failed(41, "No transcript to analyse for this meeting yet.", NO_TRANSCRIPT,
                                  datetime.now(timezone.utc) - timedelta(minutes=20))
    page = unescape(world.client(ADMIN).get("/admin/health").text)
    assert "1 meeting ended in the last 24 h without notes." in page
    assert "Nobody let the notetaker in from the lobby" in page and "No transcript to analyse" not in page


def test_health_counts_only_the_last_days_failed_analyses(tmp_path):
    world = World(tmp_path)
    now = datetime.now(timezone.utc)
    world.service.attempts.failed(31, "Claude took too long to answer.", OUTAGE, now - timedelta(days=3))
    world.service.attempts.failed(32, "Claude took too long to answer.", OUTAGE, now - timedelta(minutes=10))
    page = world.client(ADMIN).get("/admin/health").text
    assert "· 1 recent failure<" in page.replace("\n", "").replace("</td>", "<")


def test_what_happens_next_depends_on_automatic_analysis_and_on_whether_the_admin_can_open_it(tmp_path):
    from dialo_intel.analysis_health import missing_notes
    from dialo_intel.analysis_attempts import REJECTED
    from dialo_intel.web_meetings import MeetingAccess

    world = World(tmp_path)
    world.client(ADMIN)
    world.client(SAM)
    admin, sam = world.accounts.users.by_email(ADMIN), world.accounts.users.by_email(SAM)
    now = datetime.now(timezone.utc)
    world.service.store.remember_meetings([ended(51, timedelta(hours=1), title="Umbrella sync"),
                                           ended(52, timedelta(hours=2), title="Hooli call"),
                                           ended(53, timedelta(hours=3), owner=sam.engine_user_id, title="Sam 1:1")])
    world.service.attempts.failed(51, "Claude took too long to answer.", OUTAGE, now - timedelta(minutes=5))
    for _ in range(3):                                         # declined three times: no more automatic tries
        world.service.attempts.failed(53, "Claude declined this request.", REJECTED, now - timedelta(minutes=30))
    PrivateStore(world.settings.data_dir / "dialo.db").set_private(53, private=True, owner_engine_id=sam.engine_user_id,
                                                                    by_user_id=sam.id)
    privacy = MeetingAccess(world.service, world.accounts).privacy

    def listed(auto_on: bool) -> dict:
        return {m.meeting_id: m for m in missing_notes(world.service, world.accounts, privacy, admin, auto_on, now)}

    on, off = listed(True), listed(False)
    assert on[51].retry_at == now - timedelta(minutes=4) and on[51].then == ""
    assert on[52].reason == "Waiting for the next automatic pass." and not on[52].failed
    assert on[53].retry_at is None and on[53].then == "no more automatic tries" and not on[53].link
    assert off[51].retry_at is None and off[51].then == "open it and press Analyse"
    assert off[52].reason == "Automatic analysis is off: open it and press Analyse."
    assert off[53].then == "" and "press Analyse" not in off[53].reason


def test_a_hidden_private_meetings_failure_is_described_without_its_error_text(tmp_path):
    from dialo_intel.analysis_attempts import REJECTED

    world = World(tmp_path)
    admin = world.client(ADMIN)
    world.client(SAM)
    sam = world.accounts.users.by_email(SAM)
    world.service.store.remember_meetings([ended(61, timedelta(hours=1), owner=sam.engine_user_id, title="Board prep")])
    world.service.attempts.failed(61, "1 validation error for Analysis: input_value='Acme will cut 40 jobs'", REJECTED,
                                  datetime.now(timezone.utc) - timedelta(minutes=5))
    PrivateStore(world.settings.data_dir / "dialo.db").set_private(61, private=True, owner_engine_id=sam.engine_user_id,
                                                                    by_user_id=sam.id)
    page = unescape(admin.get("/admin/health").text)
    assert "A private meeting" in page and "The analysis failed." in page
    assert "Acme will cut 40 jobs" not in page and "Board prep" not in page
