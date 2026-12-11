"""Plain-language errors: what a rep reads when the meeting service or Dialo AI fails is a sentence with a next step,
never an HTTP code, an endpoint or a command's error output; the technical detail stays on the error for the log."""
import re
from datetime import datetime, timedelta, timezone
from html import unescape
from urllib.parse import unquote_plus

import httpx
import pytest

from dialo_intel.analysis_attempts import OUTAGE
from dialo_intel.engine_admin import EngineAdmin, EngineAdminError
from dialo_intel.engine_client import EngineClient, EngineError
from tests.fakes import OPERATOR, ORIGIN, ROW, World

ADMIN = "admin@example.test"
TEAMS = "https://teams.microsoft.com/meet/123"
TECHNICAL = re.compile(r"stack|\b[1-5]\d\d\b|/meetings|/bots|ConnectError|JSON|engine", re.I)


def engine_with(handler) -> EngineClient:
    client = httpx.Client(base_url="http://engine.test", transport=httpx.MockTransport(handler))
    return EngineClient("http://engine.test", "key", client=client)


def unreachable(request: httpx.Request):
    raise httpx.ConnectError("connection refused", request=request)


def answering(status: int, body=None):
    return lambda request: httpx.Response(status, json=body if body is not None else {"detail": "x"})


def raised(call) -> EngineError:
    with pytest.raises(EngineError) as caught:
        call()
    return caught.value


def plain(message: str) -> bool:
    return not TECHNICAL.search(message) and message.endswith(".")


# ---- reading from the meeting service ------------------------------------------------------------------------------
@pytest.mark.parametrize("handler, words", [
    (unreachable, "can't reach"),
    (answering(500), "had a problem"),
    (answering(503), "had a problem"),
    (answering(401), "Sign out and in again"),
    (answering(404), "isn't yours"),
    (answering(422), "try again"),
    (lambda request: httpx.Response(200, text="<html>proxy</html>"), "had a problem"),
])
def test_a_failed_read_is_a_plain_sentence_with_a_next_step(handler, words):
    error = raised(lambda: engine_with(handler).meeting(6))
    assert words in str(error) and plain(str(error)), str(error)


def test_the_technical_detail_stays_on_the_error_for_the_log():
    down = raised(lambda: engine_with(unreachable).meetings())
    assert down.status is None and "ConnectError" in down.detail
    failed = raised(lambda: engine_with(answering(502)).meeting(6))
    assert failed.status == 502 and "502" in failed.detail and "/meetings" in failed.detail
    assert failed.refused is False and raised(lambda: engine_with(answering(404)).meeting(6)).refused


# ---- sending and stopping the notetaker ----------------------------------------------------------------------------
@pytest.mark.parametrize("status, words", [
    (403, "notetakers in calls. Stop one or wait for a call to end"),
    (409, "already in that meeting"),
    (422, "couldn't read that meeting link"),
    (400, "couldn't be sent"),
    (500, "couldn't start the notetaker"),
])
def test_a_refused_send_says_why_in_plain_words(status, words):
    error = raised(lambda: engine_with(answering(status)).send_bot("https://teams.microsoft.com/meet/1", "Dialo"))
    message = str(error)
    assert words in message and plain(message) and not re.search(r"\bbot\b", message), message
    assert error.status == status


@pytest.mark.parametrize("status, words", [(404, "already left"), (500, "couldn't be stopped")])
def test_a_refused_stop_says_what_to_do(status, words):
    error = raised(lambda: engine_with(answering(status)).stop_bot("teams", "123"))
    assert words in str(error) and plain(str(error)), str(error)


def test_sending_past_your_limit_counts_your_notetakers(tmp_path):
    world = World(tmp_path)
    admin = world.client(ADMIN)
    engine = world.operator_engine

    def refuse(url, name, language="en", passcode=None):
        raise raised(lambda: engine_with(answering(403)).send_bot(url, name))

    engine.send_bot = refuse
    engine.running_bots = lambda timeout=None: [{"id": 7, "status": "active"}, {"id": 8, "status": "active"}]
    done = admin.post("/join", data={"meeting_url": "https://teams.microsoft.com/meet/123"}, headers=ORIGIN,
                      follow_redirects=False)
    assert "You already have 2 notetakers in calls. Stop one or wait for a call to end." in unquote_plus(
        done.headers["location"])


def test_send_now_at_your_limit_counts_your_notetakers_too(tmp_path):
    world = World(tmp_path)
    admin = world.client(ADMIN)
    engine = world.operator_engine
    soon = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    engine.rows = [ROW, {**ROW, "id": 7, "status": "scheduled", "constructed_meeting_url": TEAMS,
                         "data": {"scheduled_at": soon}}]

    def refuse(url, name, language="en", passcode=None):
        raise raised(lambda: engine_with(answering(403)).send_bot(url, name))

    engine.send_bot = refuse
    engine.running_bots = lambda timeout=None: [{"id": 8, "status": "active"}]
    done = admin.post("/meetings/7/send-now", data={"anyway": "1"}, headers=ORIGIN, follow_redirects=False)
    assert "You already have 1 notetaker in calls. Stop one or wait for a call to end." in unquote_plus(
        done.headers["location"])


# ---- the account service (sign-in and the Users page) ---------------------------------------------------------------
def accounts_with(handler) -> EngineAdmin:
    return EngineAdmin("http://engine.test", "admin-key",
                       client=httpx.Client(base_url="http://engine.test", transport=httpx.MockTransport(handler)))


@pytest.mark.parametrize("handler, words", [
    (unreachable, "can't reach its account service"),
    (answering(500), "couldn't issue a key"),
    (answering(403), "refused the admin key"),
    (lambda request: httpx.Response(200, text="<html>proxy</html>"), "unreadable"),
])
def test_account_service_failures_are_plain_sentences_with_a_next_step(handler, words):
    with pytest.raises(EngineAdminError) as caught:
        accounts_with(handler).issue_key(3)
    message = str(caught.value)
    assert words in message and plain(message) and "admin" in message.lower(), message


def test_signing_in_while_the_account_service_is_down_says_what_to_do(tmp_path):
    world = World(tmp_path)
    world.client(ADMIN)
    world.accounts.users.update(world.accounts.users.by_email(ADMIN).id, engine_key="", engine_key_id=None)
    world.admin.issue_key = lambda *args, **kwargs: accounts_with(unreachable).issue_key(1)
    page = unescape(world.client().post("/login", data={"email": ADMIN, "password": world.PASSWORD},
                                        headers=ORIGIN).text)
    assert "can't reach its account service right now. Try again in a minute" in page
    assert "stack" not in page.lower()


def test_system_health_keeps_the_technical_detail_of_a_meeting_service_failure(tmp_path):
    world = World(tmp_path)
    world.client(ADMIN)

    def broken(meeting_id):
        raise raised(lambda: engine_with(answering(502)).meeting(meeting_id))

    working, world.operator_engine.segments = world.operator_engine.segments, broken
    world.service.analyze_pending([world.operator_engine], now=datetime(2026, 12, 7, 10, 43, tzinfo=timezone.utc))
    attempt = world.service.attempts.get(6)
    assert attempt.kind == OUTAGE and "502" in attempt.error and "/meetings" in attempt.error
    world.operator_engine.segments = working                         # the service answers again
    page = unescape(world.client(ADMIN).get("/meetings/6").text)
    assert "tries again on its own" in page and "502" not in page


# ---- the pages that show them ---------------------------------------------------------------------------------------
@pytest.fixture
def world_without_engine(tmp_path):
    """Every engine call fails as the real client does when the meeting service can't be reached."""
    world = World(tmp_path)
    admin = world.client(ADMIN)
    world.engines[OPERATOR]._check = lambda: engine_with(unreachable).meetings()
    return world, admin


def test_the_meetings_list_and_home_explain_an_outage_plainly(world_without_engine):
    _world, admin = world_without_engine
    for path in ("/", "/home"):
        page = unescape(admin.get(path).text)
        assert "Dialo can't reach its meeting service right now. Try again in a minute" in page, path
        assert "stack" not in page.lower() and "ConnectError" not in page, path


def test_the_error_page_gives_the_outage_its_own_next_step(world_without_engine):
    _world, admin = world_without_engine
    response = admin.get("/meetings/6")
    page = unescape(response.text)
    assert response.status_code == 502 and "can't reach its meeting service" in page
    assert "Check the link" not in page


def test_a_missing_meeting_still_says_check_the_link(tmp_path):
    world = World(tmp_path)
    page = unescape(world.client(ADMIN).get("/meetings/999").text)
    assert "doesn't exist, or it isn't yours" in page and "Check the link" in page


def test_a_failed_analysis_shows_a_next_step_not_the_ai_error(tmp_path):
    world = World(tmp_path)
    admin = world.client(ADMIN)
    world.service.last_error[6] = "Claude CLI failed (exit 1): DIALO_CLAUDE_BIN must point at claude.exe"
    page = unescape(admin.get("/meetings/6").text)
    assert "Dialo AI couldn't write notes for this meeting. Try again" in page and "System health" in page
    assert "Claude CLI" not in page and "DIALO_CLAUDE_BIN" not in page and "exit 1" not in page


def test_an_ai_outage_says_dialo_tries_again_on_its_own(tmp_path):
    world = World(tmp_path)
    admin = world.client(ADMIN)
    world.service.attempts.failed(6, "Claude API overloaded (529)", OUTAGE, datetime.now(timezone.utc))
    page = unescape(admin.get("/meetings/6").text)
    assert "tries again on its own" in page and "529" not in page and "overloaded" not in page
