"""Post-call notes: outages are retried until the notes land, only a missing transcript (or a request Claude refuses)
hits the cap, failures are kept across restarts and shown, a partial analysis from during the call is redone after
it ends, the Analyse button waits for the call to end, and every analysis goes through one small queue."""
import threading
import time
from datetime import datetime, timedelta, timezone

from dialo_intel import analysis_attempts as attempts_module
from dialo_intel.analysis_attempts import MAX_COUNTED, NO_TRANSCRIPT, OUTAGE, REJECTED, failure_kind
from dialo_intel.analysis_queue import AnalysisQueue
from dialo_intel.engine_client import EngineError
from dialo_intel.llm import LlmError
from dialo_intel.models import Analysis, MeetingRef, StoredAnalysis
from dialo_intel.service import DialoService
from dialo_intel.store import Store
from tests.fakes import ORIGIN, ROW, World
from tests.test_analyze import SAMPLE

ADMIN = "admin@example.test"
ENDED = datetime(2026, 12, 7, 10, 38, 10, tzinfo=timezone.utc)          # ROW's end time


class FlakyLlm:
    """Fails `failures` times as an outage would, then answers."""

    def __init__(self, failures: int, error=None):
        self.failures, self.calls = failures, 0
        self.error = error or (lambda: LlmError("Claude took too long to answer."))

    def complete_json(self, **kwargs):
        self.calls += 1
        if self.calls <= self.failures:
            raise self.error()
        return SAMPLE


def world_with(tmp_path, llm, rows=None):
    world = World(tmp_path, rows=rows)
    world.service.llm = llm
    return world


# ---- automatic analysis ------------------------------------------------------------------------------
def test_an_outage_is_retried_until_the_notes_land_with_no_cap(tmp_path):
    llm = FlakyLlm(failures=5)
    world = world_with(tmp_path, llm)
    service, engine = world.service, world.operator_engine
    now = ENDED + timedelta(minutes=5)
    for _ in range(5):
        assert service.analyze_pending([engine], now=now) == []
        attempt = service.attempts.get(6)
        assert attempt.kind == OUTAGE and attempt.retry_at is not None        # never given up on
        assert service.analyze_pending([engine], now=now + timedelta(seconds=30)) == []   # waits for its turn
        now = attempt.retry_at
    assert service.analyze_pending([engine], now=now) == [6]
    assert llm.calls == 6 and service.store.get(6) is not None
    assert service.attempts.get(6) is None and 6 not in service.last_error       # the failure is cleared


def test_the_gaps_between_outage_retries_grow_but_stay_short():
    gaps = [attempts_module.next_try(OUTAGE, tries, 0, ENDED) - ENDED for tries in range(1, 12)]
    assert gaps[:4] == [timedelta(minutes=m) for m in (1, 2, 4, 8)]
    assert max(gaps) == timedelta(minutes=30) and gaps == sorted(gaps)


def test_no_transcript_counts_toward_a_cap_of_three(tmp_path):
    world = world_with(tmp_path, FlakyLlm(failures=0))
    world.captions.lines = lambda meeting_id: []
    world.operator_engine.segments = lambda meeting_id: []
    service, engine = world.service, world.operator_engine
    now = ENDED + timedelta(minutes=5)
    for expected in range(1, MAX_COUNTED + 1):
        assert service.analyze_pending([engine], now=now) == []
        attempt = service.attempts.get(6)
        assert (attempt.kind, attempt.tries) == (NO_TRANSCRIPT, expected)
        now += timedelta(hours=1)
    assert attempt.retry_at is None
    assert service.analyze_pending([engine], now=now) == [] and service.attempts.get(6).tries == MAX_COUNTED


def test_failures_are_told_apart():
    assert failure_kind(ValueError("No transcript to analyse for this meeting yet.")) == NO_TRANSCRIPT
    assert failure_kind(LlmError("Claude took too long to answer.")) == OUTAGE
    assert failure_kind(LlmError("The Anthropic API failed (529). Try again later.")) == OUTAGE
    assert failure_kind(EngineError("Cannot reach the Dialo meeting engine. Is the stack up?")) == OUTAGE
    assert failure_kind(EngineError("The Dialo meeting engine answered 502.", 502)) == OUTAGE
    assert failure_kind(EngineError("The Dialo meeting engine answered 404 for /meetings.", 404)) == REJECTED
    assert failure_kind(LlmError("Claude declined this request.")) == REJECTED
    try:
        try:
            raise TimeoutError("read timed out")
        except TimeoutError as cause:
            raise LlmError("Claude CLI stopped") from cause
    except LlmError as wrapped:
        assert failure_kind(wrapped) == OUTAGE


def test_an_automatic_failure_is_kept_across_a_restart_and_shown(tmp_path):
    world = world_with(tmp_path, FlakyLlm(failures=99))
    world.service.analyze_pending([world.operator_engine], now=ENDED + timedelta(minutes=5))
    assert "took too long" in world.service.last_error[6]
    restarted = DialoService(world.captions, FlakyLlm(failures=0), Store(tmp_path / "d.db"), "fake")
    assert "took too long" in restarted.last_error.get(6, "") and len(restarted.last_error) == 1
    page = world.client(ADMIN).get("/meetings/6").text
    assert "The last analysis failed" in page and "answer in time" in page and "tries again on its own" in page


def test_a_partial_analysis_from_during_the_call_is_redone_after_it_ends(tmp_path):
    world = world_with(tmp_path, FlakyLlm(failures=0))
    service, engine = world.service, world.operator_engine
    during = StoredAnalysis(meeting=MeetingRef(platform="teams", native_id="2908", meeting_id=6, owner_id=1),
                            transcript_source="whisper", analysis=Analysis.model_validate(SAMPLE),
                            analyzed_at=ENDED - timedelta(minutes=8))
    service.store.save(during)
    assert service.analyze_pending([engine], now=ENDED + timedelta(minutes=5)) == [6]
    assert service.store.get(6).analyzed_at > ENDED
    assert service.analyze_pending([engine], now=ENDED + timedelta(minutes=6)) == []     # done once


# ---- asking for an analysis ----------------------------------------------------------------------------
def test_the_analyse_route_refuses_a_live_call_and_the_page_says_when_notes_come(tmp_path):
    world = World(tmp_path, rows=[dict(ROW, status="active", end_time=None)])
    client = world.client(ADMIN)
    reply = client.post("/meetings/6/analyze", headers=ORIGIN, follow_redirects=False)
    assert reply.status_code == 303 and "error=" in reply.headers["location"]
    assert not world.service.is_busy(6) and world.service.store.get(6) is None
    page = client.get("/meetings/6").text
    assert "Analyse with Dialo AI" not in page and "Re-analyse" not in page
    assert "Notes are written when the call ends" in page


def test_a_finished_call_still_offers_analyse(tmp_path):
    world = World(tmp_path)
    page = world.client(ADMIN).get("/meetings/6").text
    assert "Analyse with Dialo AI" in page and "Notes are written when the call ends" not in page


class GatedLlm:
    """Holds every call until released, counting how many run at once."""

    def __init__(self):
        self.release, self.lock = threading.Event(), threading.Lock()
        self.now = self.most = 0

    def complete_json(self, **kwargs):
        with self.lock:
            self.now += 1
            self.most = max(self.most, self.now)
        self.release.wait(10)
        with self.lock:
            self.now -= 1
        return SAMPLE


def wait_until(check, seconds=5.0):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if check():
            return True
        time.sleep(0.02)
    return False


def test_asked_for_analyses_share_one_small_queue(tmp_path):
    rows = [dict(ROW, id=i, native_meeting_id=str(2900 + i)) for i in range(6, 12)]
    llm = GatedLlm()
    world = world_with(tmp_path, llm, rows=rows)
    service, engine = world.service, world.operator_engine
    for row in rows:
        service.analyze_in_background(engine, row["id"])
    service.analyze_in_background(engine, 6)                                      # asked twice: queued once
    assert wait_until(lambda: service.busy_count == 2 and llm.now == 2)          # two calls at Claude at once
    assert all(service.is_busy(r["id"]) for r in rows)                            # waiting ones show as analysing
    llm.release.set()
    assert wait_until(lambda: all(service.store.get(r["id"]) for r in rows))
    assert llm.most == 2 and wait_until(lambda: service.busy_count == 0)


def test_the_queue_runs_what_someone_asked_for_first_then_by_end_time():
    queue, order, gate = AnalysisQueue(workers=1), [], threading.Event()
    queue.submit(1, lambda: gate.wait(5))                                         # keeps the one worker busy
    assert wait_until(lambda: queue.running == 1)
    base = datetime(2026, 12, 7, 9, tzinfo=timezone.utc)
    futures = [queue.submit(mid, (lambda m=mid: order.append(m)), ended_at=base + timedelta(minutes=minutes),
                            asked=asked)
               for mid, minutes, asked in ((2, 30, False), (3, 10, False), (4, 50, True), (5, 20, False))]
    gate.set()
    for future in futures:
        future.result(timeout=5)
    assert order == [4, 3, 5, 2]


def test_the_analysis_back_end_retries_an_api_call_only_once(tmp_path):
    from dialo_intel.llm_api import build_backends
    from dialo_intel.settings_store import SettingsStore
    from tests.test_llm_api import FakeClient, KEY

    analysis, ask, _label = build_backends(SettingsStore(tmp_path / "s.db"), cli_model="sonnet", analysis_timeout_s=600,
                                           ask_timeout_s=120, env={"ANTHROPIC_API_KEY": KEY}, client_factory=FakeClient)
    assert analysis.max_retries == 1          # the queue retries an outage itself, with growing gaps
    assert ask.max_retries == 3


# ---- a stopped API key, and tries that waited their turn ---------------------------------------------
def api_failure(error_class, code: int, message: str = "nope") -> LlmError:
    """The error the API back end raises when the Anthropic API answers `code`."""
    from dialo_intel.llm_api import ClaudeApiBackend
    from tests.test_llm_api import KEY, FakeClient, status_error

    api = ClaudeApiBackend(KEY, client_factory=FakeClient)
    FakeClient.made[-1].answer = status_error(error_class, code, message)
    try:
        api.complete_json(system="S", prompt="P", stdin_text="T", schema={})
    except LlmError as error:
        return error
    raise AssertionError("the API call did not fail")


def test_a_refused_key_or_unavailable_model_is_retried_like_an_outage():
    import anthropic

    assert failure_kind(api_failure(anthropic.AuthenticationError, 401)) == OUTAGE      # key stopped or wrong
    assert failure_kind(api_failure(anthropic.PermissionDeniedError, 403)) == OUTAGE
    assert failure_kind(api_failure(anthropic.NotFoundError, 404)) == OUTAGE            # model not on this key
    assert failure_kind(api_failure(anthropic.BadRequestError, 400,
                                    "Your credit balance is too low to access the Anthropic API.")) == OUTAGE
    assert failure_kind(LlmError("No Anthropic API key configured.")) == OUTAGE
    assert failure_kind(api_failure(anthropic.BadRequestError, 400, "schema too deep")) == REJECTED


class StoppedKeyLlm:
    """The Anthropic API with its key stopped while `stopped` is set: every call is refused (and costs nothing)."""

    def __init__(self):
        self.stopped, self.calls = True, 0

    def complete_json(self, **kwargs):
        import anthropic

        self.calls += 1
        if self.stopped:
            raise api_failure(anthropic.AuthenticationError, 401)
        return SAMPLE


def test_notes_land_after_the_api_key_was_stopped_for_40_minutes(tmp_path):
    llm = StoppedKeyLlm()
    world = world_with(tmp_path, llm)
    service, engine, start, landed = world.service, world.operator_engine, ENDED + timedelta(minutes=5), None
    for minute in range(90):                                   # the automatic pass runs every minute
        llm.stopped = minute < 40
        if service.analyze_pending([engine], now=start + timedelta(minutes=minute)) == [6]:
            landed = minute
            break
    assert landed is not None and landed <= 40 + 30            # within one longest gap of the key coming back
    assert llm.calls <= 8 and service.store.get(6) is not None  # backed off, not a call every minute


def test_a_try_that_waited_in_the_queue_is_stamped_when_it_ran(tmp_path, monkeypatch):
    from dialo_intel import service as service_module

    world = world_with(tmp_path, FlakyLlm(failures=1))
    ticks = iter([0.0])                                        # the pass starts at 0 s; its try runs 10 minutes later
    monkeypatch.setattr(service_module, "monotonic", lambda: next(ticks, 600.0))
    now = ENDED + timedelta(minutes=5)
    world.service.analyze_pending([world.operator_engine], now=now)
    attempt = world.service.attempts.get(6)
    assert attempt.failed_at == now + timedelta(minutes=10)
    assert attempt.retry_at == now + timedelta(minutes=11)     # the gap counts from the try, not the pass


def test_a_listener_that_fails_after_the_notes_are_saved_does_not_mark_them_failed(tmp_path):
    world = world_with(tmp_path, FlakyLlm(failures=0))
    heard, down = [], [True]

    def broken(*_args):
        if down.pop() if down else False:                      # fails once, while the notes are being written
            raise RuntimeError("the mail server is down")

    world.service.analysis_listeners = (broken, lambda meeting_id, *_rest: heard.append(meeting_id))
    assert world.service.analyze_pending([world.operator_engine], now=ENDED + timedelta(minutes=5)) == [6]
    assert world.service.store.get(6) is not None and 6 not in world.service.last_error
    assert heard == [6]                                        # the other listeners still hear about it
    assert "The last analysis failed" not in world.client(ADMIN).get("/meetings/6").text


def silent(world):
    world.captions.lines = lambda meeting_id: []
    world.operator_engine.segments = lambda meeting_id: []
    return world


def test_a_meeting_the_notetaker_never_got_into_is_not_tried(tmp_path):
    row = dict(ROW, status="failed", data={"completion_reason": "awaiting_admission_timeout"})
    world = silent(world_with(tmp_path, FlakyLlm(failures=0), rows=[row]))
    assert world.service.analyze_pending([world.operator_engine], now=ENDED + timedelta(minutes=5)) == []
    assert world.service.attempts.get(6) is None and 6 not in world.service.last_error


def test_a_missing_transcript_is_kept_for_health_but_not_shown_as_a_failed_analysis(tmp_path):
    world = silent(world_with(tmp_path, FlakyLlm(failures=0), rows=[dict(ROW, status="failed")]))   # heard nothing
    world.service.analyze_pending([world.operator_engine], now=ENDED + timedelta(minutes=5))
    assert world.service.attempts.get(6).kind == NO_TRANSCRIPT and 6 not in world.service.last_error
    assert len(world.service.last_error) == 0 and list(world.service.last_error) == []
    assert "The last analysis failed" not in world.client(ADMIN).get("/meetings/6").text
