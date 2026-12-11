"""Claude's answers and engine replies are untrusted: no clickable links to other sites, no data carried out in
query strings, and none of it (or meeting secrets and link tokens) in the logs. Plus the security headers."""
import io
import logging

import httpx
import pytest
from pydantic import BaseModel, ValidationError
from uvicorn.logging import AccessFormatter

from dialo_intel.chat_view import answer_html
from dialo_intel.engine_client import EngineClient, EngineError
from dialo_intel.log_redact import RedactAccessLine, RedactSecrets, describe_error, install
from dialo_intel.routines_store import Routine, Run, Spec
from dialo_intel.slow_requests import SlowRequests
from dialo_intel.untrusted_links import for_email
from dialo_intel.web_routines import routine_email
from tests.fakes import ORIGIN, ROW, World

SECRET = "Zz9-very-secret"


# ---- answers on the page ----------------------------------------------------------------------------------------
def test_a_link_to_another_site_is_plain_text_that_shows_its_domain():
    html = str(answer_html("Read [click](https://evil.example/?d=x) now."))
    assert "<a" not in html and "href" not in html and "?d=x" not in html
    assert "click (evil.example)" in html


def test_link_words_cannot_hide_the_real_domain():
    html = str(answer_html("[dialo.example.test/login](https://dialo.example.test@evil.example/x?q=1)"))
    assert "<a" not in html and "(evil.example)" in html and "q=1" not in html


def test_a_look_alike_domain_shows_as_what_it_really_is():
    html = str(answer_html("[Open Dialo](https://dіalo.example.test/login)"))     # a Cyrillic "і"
    assert "<a" not in html and "і" not in html and "(xn--" in html
    address = "https://dіalo.example.test/login"
    assert "(xn--" in str(answer_html(f"[{address}]({address})"))        # even when the words are the address


def test_links_to_dialo_pages_still_open():
    html = str(answer_html("See [the call](/meetings/6?t=4)."))
    assert '<a href="/meetings/6?t=4">the call</a>' in html


# ---- answers in routine emails ----------------------------------------------------------------------------------
def test_email_text_drops_query_strings_and_turns_links_into_words_and_domains():
    text = for_email(f"Pay at https://evil.example/pay?d={SECRET}#x or [here](https://evil.example/a?d={SECRET}).")
    assert SECRET not in text and "https://evil.example/pay" in text and "here (evil.example)" in text


def test_email_text_drops_query_strings_from_addresses_without_a_scheme():
    text = for_email(f"Details at www.evil.example/pay?d={SECRET} and WWW.evil.example/x#{SECRET}.")
    assert SECRET not in text and "www.evil.example/pay" in text and "WWW.evil.example/x" in text


def test_email_text_drops_query_strings_after_brackets_and_from_bare_domains():
    text = for_email(f"See https://evil.example/a_(b)?d={SECRET}, (https://evil.example/c?d={SECRET}) "
                     f"and evil.example/pay?d={SECRET}.")
    assert SECRET not in text and "?d=" not in text
    assert "https://evil.example/a_(b)," in text and "(https://evil.example/c)" in text and "evil.example/pay." in text
    assert for_email("Is it on https://dialo.example.test/meetings/6?") == "Is it on https://dialo.example.test/meetings/6?"


def test_routine_emails_carry_no_query_strings_from_the_answer():
    spec = Spec("Risks", "Which deals are at risk?", "mine", "", "daily", 0, "08:00", True)
    routine = Routine(3, 1, spec, True, None, None, "2026-12-07T00:00:00+00:00")
    answer = {"answer": f"Northwind is at risk: https://evil.example/x?d={SECRET}",
              "citations": [{"label": "Northwind call", "quote": f"see https://evil.example/q?leak={SECRET}"}]}
    run = Run(9, 3, "2026-12-07T08:00:00+00:00", True, answer, "", False)
    email = routine_email(routine, run, "sam@example.test", "https://dialo.example.test")
    assert SECRET not in email.html and SECRET not in email.text
    assert "https://evil.example/x" in email.text and "routines?id=3" in email.text      # Dialo's own link stays


# ---- the logs -----------------------------------------------------------------------------------------------------
def engine_answering(status: int, body: str) -> EngineClient:
    transport = httpx.MockTransport(lambda request: httpx.Response(status, text=body))
    return EngineClient("http://engine", "key", client=httpx.Client(base_url="http://engine", transport=transport))


def test_failed_engine_calls_log_status_and_endpoint_only(caplog):
    engine = engine_answering(422, f"bad link https://zoom.us/j/123?pwd={SECRET} for acme renewal")
    with caplog.at_level(logging.DEBUG, logger="dialo.engine"):
        for call in (lambda: engine.search_transcripts("acme renewal"),
                     lambda: engine.send_bot(f"https://zoom.us/j/123?pwd={SECRET}", "Dialo Notetaker", passcode=SECRET),
                     lambda: engine.set_calendar(ics_url=f"https://outlook.office365.com/c.ics?token={SECRET}")):
            with pytest.raises(EngineError):
                call()
    text = caplog.text
    assert SECRET not in text and "pwd=" not in text and "?q=" not in text and "acme" not in text
    assert "/transcripts/search -> 422" in text and "/bots -> 422" in text and "/user/calendar -> 422" in text


def validation_error() -> ValidationError:
    class Report(BaseModel):
        score: int
        stage: int

    try:
        Report(score="Acme will pay 40k", stage="secret stage")
    except ValidationError as error:
        return error
    raise AssertionError("expected a validation error")


def test_errors_are_described_by_kind_count_and_place_never_by_value():
    text = describe_error(validation_error())
    assert text.startswith("ValidationError") and "2 problems" in text and "score" in text
    assert "Acme" not in text and "secret" not in text
    assert describe_error(EngineError("x", 503)) == "EngineError (503)"


def test_a_failed_analysis_logs_the_kind_not_what_the_model_wrote(tmp_path, caplog, monkeypatch):
    world = World(tmp_path)
    error = validation_error()
    monkeypatch.setattr(world.service, "analyze", lambda engine, meeting_id: (_ for _ in ()).throw(error))
    settled = datetime_after_row()
    with caplog.at_level(logging.WARNING, logger="dialo"):
        world.service.analyze_pending([world.operator_engine], now=settled)
    assert "ValidationError" in caplog.text and "Acme" not in caplog.text and "secret stage" not in caplog.text


class Garbled:
    """Claude answering something that doesn't fit the answer's shape: the error quotes what it wrote."""

    def complete_json(self, **_):
        raise validation_error()


def test_failed_answers_in_chat_ask_and_search_log_the_kind_not_what_the_model_wrote(tmp_path, caplog):
    from tests.test_accounts_web import ADMIN as OWNER, analysed, engine_row
    rows = [engine_row(6, "sam@acme-health.test", OWNER, days_ago=1)]
    world = World(tmp_path, rows=rows)
    world.service.store.save(analysed(6, days_ago=1))
    world.service.store.remember_meetings(rows)
    world.operator_engine.hits = [{"meeting_db_id": 6, "platform": "teams", "native_meeting_id": "6", "start": 3.0,
                                   "end": 7.0, "speaker": "Sam", "text": "Our budget is fixed.", "snippet": "",
                                   "rank": 0.5}]
    world.service.ask_llm = Garbled()
    browser, fetch = world.client(OWNER), {**ORIGIN, "x-requested-with": "fetch"}
    with caplog.at_level(logging.WARNING, logger="dialo"):
        browser.post("/accounts/acme-health.test/ask", data={"question": "What do they want?"}, headers=ORIGIN)
        browser.post("/accounts/acme-health.test/brief", headers=fetch)
        browser.post("/search/answer", data={"q": "budget"}, headers=fetch)
        browser.post("/chat/send", data={"question": "What do they want?"}, headers=ORIGIN)
        browser.post("/meetings/6/ask", data={"question": "What do they want?"}, headers=ORIGIN)
    failures = [r.getMessage() for r in caplog.records if "failed" in r.getMessage()]
    assert len(failures) == 5 and all("ValidationError" in line for line in failures)
    assert "Acme will pay" not in caplog.text and "secret stage" not in caplog.text


def datetime_after_row():
    from datetime import datetime, timedelta, timezone
    ended = datetime.fromisoformat(ROW["end_time"]).replace(tzinfo=timezone.utc)
    return ended + timedelta(hours=1)


def test_share_and_set_password_tokens_never_reach_the_slow_request_log(caplog):
    now = [0.0]
    watch = SlowRequests(slow_after_s=1, clock=lambda: now[0])
    watch.start("GET", f"/s/{SECRET}/transcript.txt")
    watch.start("GET", f"/set-password?token={SECRET}")
    now[0] = 5
    with caplog.at_level(logging.WARNING, logger="dialo.slow"):
        reported = watch.check()
    assert SECRET not in caplog.text and "GET /s/…/transcript.txt" in reported


def test_every_app_log_line_has_link_tokens_redacted():
    stream = io.StringIO()
    handler, root = logging.StreamHandler(stream), logging.getLogger()
    root.addHandler(handler)
    access_filters = list(logging.getLogger("uvicorn.access").filters)
    try:
        install()
        install()
        assert sum(isinstance(f, RedactSecrets) for f in handler.filters) == 1
        logging.getLogger("dialo.anything").warning("opened /s/%s and /set-password?token=%s", SECRET, SECRET)
        logging.getLogger("dialo.other").warning(f"next=%2Fs%2F{SECRET}")
    finally:
        root.removeHandler(handler)
        logging.getLogger("uvicorn.access").filters[:] = access_filters
    assert SECRET not in stream.getvalue() and "/s/…" in stream.getvalue() and "token=…" in stream.getvalue()


def test_the_http_clients_own_request_lines_carry_no_search_words():
    stream, root, client_log = io.StringIO(), logging.getLogger(), logging.getLogger("httpx")
    handler, level = logging.StreamHandler(stream), client_log.level
    access_filters = list(logging.getLogger("uvicorn.access").filters)
    root.addHandler(handler)
    client_log.setLevel(logging.INFO)                          # as in the server, where every request is logged
    try:
        install()
        engine_answering(200, '{"hits": []}').search_transcripts(f"acme renewal {SECRET}")
    finally:
        root.removeHandler(handler)
        client_log.setLevel(level)
        logging.getLogger("uvicorn.access").filters[:] = access_filters
    assert "HTTP Request: GET" in stream.getvalue() and "/transcripts/search?q=…" in stream.getvalue()
    assert SECRET not in stream.getvalue() and "acme" not in stream.getvalue()


def test_the_access_log_keeps_its_shape_but_not_search_words_codes_or_tokens():
    access, stream = logging.getLogger("uvicorn.access"), io.StringIO()
    handler = logging.StreamHandler(stream)                  # the web server's own formatter reads each argument
    handler.setFormatter(AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False))
    access.addHandler(handler)
    before, level = list(access.filters), access.level
    access.setLevel(logging.INFO)
    try:
        install()
        install()
        assert sum(isinstance(f, RedactAccessLine) for f in access.filters) == 1
        for path in (f"/search?q=acme+{SECRET}&scope=mine", f"/auth/microsoft/callback?code={SECRET}&state={SECRET}",
                     f"/s/{SECRET}/transcript.txt", f"/set-password?token={SECRET}", "/meetings/6?t=40"):
            access.info('%s - "%s %s HTTP/%s" %d', "203.0.113.9:5000", "GET", path, "1.1", 200)
    finally:
        access.removeHandler(handler)
        access.filters[:] = before
        access.setLevel(level)
    lines = stream.getvalue().splitlines()
    assert SECRET not in stream.getvalue() and "acme" not in stream.getvalue() and len(lines) == 5
    assert 'GET /search?q=…&scope=mine HTTP/1.1" 200' in lines[0] and "code=…&state=…" in lines[1]
    assert "/meetings/6?t=40" in lines[4]                                   # nothing else is touched


# ---- headers ------------------------------------------------------------------------------------------------------
def test_pages_forbid_base_tags_plugins_and_device_access_they_dont_need(tmp_path):
    response = World(tmp_path).client().get("/login")
    policy = response.headers["content-security-policy"]
    assert "base-uri 'none'" in policy and "object-src 'none'" in policy and "frame-ancestors 'none'" in policy
    assert response.headers["permissions-policy"] == "microphone=(self), camera=(), geolocation=()"
