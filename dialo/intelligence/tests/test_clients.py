import json
import subprocess
from pathlib import Path

import httpx
import pytest

from dialo_intel import cli
from dialo_intel.captions import parse_jsonl
from dialo_intel.config import Settings
from dialo_intel.hubspot import build_sync_plan, property_setup_plan, send_plan
from dialo_intel.engine_client import CaptionsSource, EngineClient, EngineError, meeting_ref, platform_name
from tests.test_hubspot import stored


def engine_with(handler) -> EngineClient:
    client = httpx.Client(base_url="http://engine", transport=httpx.MockTransport(handler))
    return EngineClient("http://engine", "key", client=client)


def test_engine_client_reads_meetings_segments_and_sends_bots():
    seen = []

    def handler(request: httpx.Request):
        seen.append((request.method, request.url.path))
        if request.url.path == "/meetings":
            return httpx.Response(200, json={"meetings": [{"id": 1, "platform": "teams", "native_meeting_id": "9",
                                                           "start_time": "2026-12-07T10:00:00Z"}]})
        if request.url.path == "/transcripts/by-id/1":
            return httpx.Response(200, json={"segments": [{"text": "hi"}]})
        if request.url.path == "/bots":
            return httpx.Response(201, json={"status": "requested"})
        return httpx.Response(200, json={"id": 1})

    engine = engine_with(handler)
    rows = engine.meetings()
    assert meeting_ref(rows[0]).started_at.year == 2026
    assert engine.segments(1) == [{"text": "hi"}]
    assert engine.send_bot("https://teams.microsoft.com/meet/1", "Dialo")["status"] == "requested"
    assert ("POST", "/bots") in seen


def test_engine_errors_are_readable():
    engine = engine_with(lambda request: httpx.Response(503, text="down"))
    with pytest.raises(EngineError, match="had a problem") as failed:
        engine.meeting(1)
    assert failed.value.status == 503 and "503" in failed.value.detail
    with pytest.raises(EngineError, match="couldn't start the notetaker"):
        engine.send_bot("https://teams.microsoft.com/meet/1", "Dialo")
    refused = engine_with(lambda request: httpx.Response(400, text="bad"))
    with pytest.raises(EngineError, match="couldn't be sent"):
        refused.send_bot("https://teams.microsoft.com/meet/1", "Dialo")


@pytest.mark.parametrize("status", [500, 502, 503])
def test_a_failed_bot_launch_says_what_to_do(status):
    # The engine answers 5xx when it cannot start the bot's container (e.g. its launcher lost Docker). The person
    # sending the notetaker gets a next step, never "see the log", and no engine detail (it can echo the link).
    engine = engine_with(lambda request: httpx.Response(status, json={"detail": "runtime kernel returned 502: refused"}))
    with pytest.raises(EngineError) as raised:
        engine.send_bot("https://teams.microsoft.com/meet/1?p=secret", "Dialo")
    message = str(raised.value)
    assert "couldn't start the notetaker" in message and "System health" in message
    assert "log" not in message and "kernel" not in message and "secret" not in message


def test_captions_are_copied_out_of_the_bot_container(tmp_path):
    calls = []

    def runner(args, **kwargs):
        calls.append(args)
        if args[1] == "ps":
            return subprocess.CompletedProcess(args, 0, "vexa-mtg-6-abc\n", "")
        target = Path(args[-1])
        (target / "x.captions.jsonl").write_text(
            json.dumps({"type": "caption", "name": "Sam", "text": "Hello there", "t": 5}) + "\nnot json\n",
            encoding="utf-8")
        return subprocess.CompletedProcess(args, 0, "", "")

    lines = CaptionsSource(runner=runner).lines(6)
    assert [(line.speaker, line.text) for line in lines] == [("Sam", "Hello there")]
    assert calls[1][:2] == ["docker", "cp"] and calls[1][2] == "vexa-mtg-6-abc:/tmp/captured-signal/."


def test_no_container_means_no_captions():
    runner = lambda args, **kw: subprocess.CompletedProcess(args, 0, "", "")  # noqa: E731
    assert CaptionsSource(runner=runner).lines(99) == []


def test_missing_docker_means_no_captions_instead_of_a_crash():
    def runner(args, **kwargs):
        raise FileNotFoundError("docker")

    assert CaptionsSource(runner=runner).lines(6) == []


def test_network_errors_stop_the_send_and_are_reported():
    plan = build_sync_plan(stored(), deal_id="9001")

    def handler(request):
        raise httpx.ConnectTimeout("slow")

    client = httpx.Client(base_url="https://api.hubapi.com", transport=httpx.MockTransport(handler))
    results = send_plan(plan, "tok", client=client)
    assert len(results) == 1 and results[0]["ok"] is False and "network error" in results[0]["error"]


def test_send_plan_can_skip_steps_already_sent():
    plan = build_sync_plan(stored(), deal_id="9001")
    seen = []
    client = httpx.Client(base_url="https://api.hubapi.com",
                          transport=httpx.MockTransport(lambda r: seen.append(r.url.path) or httpx.Response(200, json={})))
    results = send_plan(plan, "tok", client=client, skip=1)
    assert results[0]["index"] == 1 and "/crm/v3/objects/meetings" not in seen


def test_parse_jsonl_skips_garbage():
    assert parse_jsonl('{"a": 1}\nnope\n{bad json\n') == [{"a": 1}]


def test_send_plan_posts_every_step_and_stops_at_the_first_failure():
    plan = build_sync_plan(stored(), deal_id="9001")
    statuses = iter([201, 400])

    def handler(request):
        assert request.headers["Authorization"] == "Bearer tok"
        return httpx.Response(next(statuses), json={"id": "m1"})

    client = httpx.Client(base_url="https://api.hubapi.com", transport=httpx.MockTransport(handler))
    results = send_plan(plan, "tok", client=client)
    assert [r["ok"] for r in results] == [True, False] and "error" in results[-1]
    with pytest.raises(ValueError):
        send_plan(plan, "")


def test_property_setup_includes_custom_fields():
    names = [s.body.get("name") for s in property_setup_plan().steps]
    assert "dialo_lead_score" in names and "dialo_cf_number_of_vendors" in names


def test_settings_read_the_key_from_env_or_file(tmp_path, monkeypatch):
    monkeypatch.setenv("DIALO_ENGINE_KEY", "vxa_env")
    assert Settings().engine_api_key() == "vxa_env"
    monkeypatch.delenv("DIALO_ENGINE_KEY")
    key = tmp_path / "k"
    key.write_text("vxa_file\n")
    assert Settings(engine_key_file=key).engine_api_key() == "vxa_file"
    with pytest.raises(RuntimeError):
        Settings(engine_key_file=tmp_path / "missing").engine_api_key()


def test_cli_digest_runs_on_an_empty_store(tmp_path, capsys):
    assert cli.main(["--data-dir", str(tmp_path), "digest"]) == 0
    assert "0 meeting(s)" in capsys.readouterr().out


def test_cli_reports_errors_without_a_traceback(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("DIALO_ENGINE_KEY", raising=False)
    code = cli.main(["--engine-key-file", str(tmp_path / "missing"), "--data-dir", str(tmp_path), "analyze", "1"])
    assert code == 1 and "No Dialo engine key" in capsys.readouterr().err


# ---- the engine's admin API and the per-person calendar calls ---------------------------------
from dialo_intel.engine_admin import EngineAdmin, EngineAdminError  # noqa: E402


def admin_with(handler) -> EngineAdmin:
    client = httpx.Client(base_url="http://admin", transport=httpx.MockTransport(handler))
    return EngineAdmin("http://admin", "admin-key", client=client)


def test_admin_api_finds_creates_and_issues_keys():
    seen = []

    def handler(request: httpx.Request):
        seen.append((request.method, request.url.path, dict(request.url.params)))
        if request.url.path.startswith("/admin/users/email/new") or request.url.path.endswith("/404"):
            return httpx.Response(404, json={"detail": "User not found"})
        if request.url.path == "/admin/users" and request.method == "POST":
            return httpx.Response(201, json={"id": 7, "email": "new@example.test"})
        if request.url.path == "/admin/users/7/tokens":
            return httpx.Response(201, json={"id": 31, "token": "vx-secret", "user_id": 7, "scopes": ["bot", "tx"]})
        if request.url.path == "/admin/tokens/31":
            return httpx.Response(204)
        if request.url.path == "/admin/tokens/32":
            return httpx.Response(404)
        return httpx.Response(200, json={"id": 7, "max_concurrent_bots": 4})

    admin = admin_with(handler)
    assert admin.create_user("new@example.test")["id"] == 7
    assert admin.issue_key(7) == {"id": 31, "token": "vx-secret"}
    assert seen[-1][2] == {"scopes": "bot,tx", "name": "dialo"}
    assert admin.user(7)["max_concurrent_bots"] == 4 and admin.user(404) is None
    assert admin.set_bot_limit(7, 4)["max_concurrent_bots"] == 4
    admin.revoke_key(31)
    admin.revoke_key(32)                       # already gone is fine
    assert ("PATCH", "/admin/users/7", {}) in seen


def test_only_a_brand_new_engine_account_is_made_for_an_unproven_address():
    fresh = admin_with(lambda request: httpx.Response(201, json={"id": 7, "email": "new@example.test"}))
    assert fresh.create_new_user("new@example.test")["id"] == 7
    existing = admin_with(lambda request: httpx.Response(200, json={"id": 3, "email": "old@example.test"}))
    assert existing.create_new_user("old@example.test") is None          # the engine already had this address
    with pytest.raises(EngineAdminError, match="without an id"):
        admin_with(lambda request: httpx.Response(201, json={})).create_new_user("a@example.test")


def test_admin_api_failures_are_readable():
    with pytest.raises(EngineAdminError, match="refused the admin key"):
        admin_with(lambda request: httpx.Response(403)).user(1)
    with pytest.raises(EngineAdminError, match="unreadable"):
        admin_with(lambda request: httpx.Response(200, text="<html>")).create_user("a@example.test")
    with pytest.raises(EngineAdminError, match="without an id"):
        admin_with(lambda request: httpx.Response(200, json={"email": "a@example.test"})).create_user("a@example.test")
    with pytest.raises(EngineAdminError, match="key without an id"):
        admin_with(lambda request: httpx.Response(201, json={"token": "x"})).issue_key(1)
    with pytest.raises(EngineAdminError, match="couldn't create the account. Try again") as failed:
        admin_with(lambda request: httpx.Response(500)).create_user("a@example.test")
    assert "500" not in str(failed.value)                  # the status goes to the log, not to the person

    def offline(request):
        raise httpx.ConnectError("refused")

    with pytest.raises(EngineAdminError, match="can't reach its account service"):
        admin_with(offline).user(1)


def test_engine_calendar_calls_and_account():
    seen = []

    def handler(request: httpx.Request):
        seen.append((request.method, request.url.path, request.content))
        if request.url.path == "/auth/me":
            return httpx.Response(200, json={"user_id": 1, "email": "op@example.test", "scopes": ["bot", "tx"]})
        if request.url.path == "/user/calendar" and request.method == "PUT":
            return httpx.Response(200, json={"ics_url_set": True, "auto_join": True, "bot_name": "Dialo Notetaker"})
        if request.url.path == "/user/calendar":
            return httpx.Response(200, json={"ics_url_set": False})
        return httpx.Response(200, json={"last_sync": "2026-12-07T10:00:00Z", "last_error": None})

    engine = engine_with(handler)
    assert engine.me()["user_id"] == 1 and engine.calendar() == {"ics_url_set": False}
    assert engine.set_calendar(ics_url="https://outlook.office365.com/a.ics", bot_name="Dialo Notetaker")["ics_url_set"]
    assert json.loads(seen[-1][2]) == {"ics_url": "https://outlook.office365.com/a.ics", "bot_name": "Dialo Notetaker"}
    assert engine.calendar_sync()["last_error"] is None and engine.calendar_status()["last_sync"]
    assert [s[0] for s in seen[-2:]] == ["POST", "GET"]


def test_engine_calendar_errors_never_echo_the_feed_link():
    engine = engine_with(lambda request: httpx.Response(422, text="bad https://secret.example/feed.ics"))
    with pytest.raises(EngineError) as caught:
        engine.set_calendar(ics_url="https://secret.example/feed.ics")
    assert caught.value.status == 422 and "secret" not in str(caught.value) and "secret" not in caught.value.detail

    def offline(request):
        raise httpx.ConnectError("refused")

    with pytest.raises(EngineError, match="can't reach"):
        engine_with(offline).calendar_sync()


def test_the_server_trusts_forwarded_headers_only_from_its_proxy(monkeypatch):
    from dialo_intel.cli import serve_options
    for name in ("DIALO_FORWARDED_ALLOW_IPS", "DIALO_BEHIND_PROXY"):
        monkeypatch.delenv(name, raising=False)
    local = serve_options(Settings())
    assert local["proxy_headers"] is False and local["forwarded_allow_ips"] is None
    assert local["timeout_graceful_shutdown"] == 5                      # open live streams never hold up a deploy
    proxied = serve_options(Settings(behind_proxy=True))
    assert proxied["proxy_headers"] is True and proxied["forwarded_allow_ips"] == "127.0.0.1"   # never "*"
    monkeypatch.setenv("DIALO_BEHIND_PROXY", "1")
    monkeypatch.setenv("DIALO_FORWARDED_ALLOW_IPS", " 10.250.250.10 ")
    assert serve_options(Settings.from_env())["forwarded_allow_ips"] == "10.250.250.10"


def test_settings_read_sign_in_options_from_the_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("DIALO_ALLOWED_EMAIL_DOMAINS", " Atlas.test, @atlas.test ,other.test")
    monkeypatch.setenv("DIALO_ALLOW_REGISTRATIONS", "false")
    monkeypatch.setenv("DIALO_SESSION_DAYS", "0")
    monkeypatch.setenv("DIALO_ENGINE_ADMIN_KEY", "from-env")
    settings = Settings.from_env()
    assert settings.allowed_email_domains == ("atlas.test", "other.test")
    assert not settings.allow_registrations and settings.session_days == 1
    assert settings.engine_admin_key() == "from-env"
    monkeypatch.delenv("DIALO_ENGINE_ADMIN_KEY")
    missing = Settings(engine_admin_key_file=tmp_path / "none")
    with pytest.raises(RuntimeError, match="DIALO_ENGINE_ADMIN_KEY"):
        missing.engine_admin_key()
    (tmp_path / "k").write_text("from-file\n", encoding="utf-8")
    assert Settings(engine_admin_key_file=tmp_path / "k").engine_admin_key() == "from-file"


def test_captions_only_come_from_this_stacks_container():
    def runner_with(names):
        return lambda args, **kwargs: subprocess.CompletedProcess(args, 0, names, "")

    assert CaptionsSource(runner=runner_with("vexa-mtg-6-abc\n")).container_for(6) == "vexa-mtg-6-abc"
    assert CaptionsSource(runner=runner_with("other-mtg-6-abc\nvexa-mtg-61-x\n")).container_for(6) is None
    assert CaptionsSource(runner=runner_with("vexa-mtg-6-a\nvexa-mtg-6-b\n")).container_for(6) is None
    assert CaptionsSource(prefix="dialo-mtg-", runner=runner_with("dialo-mtg-6-a\n")).container_for(6) == "dialo-mtg-6-a"
    with pytest.raises(ValueError):
        CaptionsSource(prefix="bad prefix")


def test_engine_errors_say_whether_the_engine_refused_or_was_down():
    refused = engine_with(lambda request: httpx.Response(404, json={"detail": "nope"}))
    with pytest.raises(EngineError) as caught:
        refused.meeting(9)
    assert caught.value.status == 404 and caught.value.refused

    def offline(request):
        raise httpx.ConnectError("refused")

    with pytest.raises(EngineError) as down:
        engine_with(offline).meeting(9)
    assert down.value.status is None and not down.value.refused
    engine_with(offline).close()


@pytest.mark.parametrize(("platform", "shown"), [("google_meet", "Google Meet"), ("teams", "Teams"), ("zoom", "Zoom"),
                                                  ("jitsi", "Jitsi"), ("", ""), (None, ""), ("new_thing", "New thing")])
def test_platforms_have_display_names(platform, shown):
    assert platform_name(platform) == shown


@pytest.mark.parametrize(("base", "ws"), [("http://127.0.0.1:18056", "ws://127.0.0.1:18056/ws"),
                                          ("https://engine.example.test/", "wss://engine.example.test/ws")])
def test_the_live_feed_address_follows_the_engine_address(base, ws):
    engine = EngineClient(base, "key-123")
    try:
        assert engine.live_feed() == (ws, "key-123")
    finally:
        engine.close()


def test_closing_a_recording_stream_releases_the_connection_even_unread():
    # Closed explicitly by whoever streams it, never by a garbage-collection hook: those can run in a thread that
    # already holds the connection pool's lock, and then every later request on that account hangs.
    closed = []

    class Tracked(httpx.ByteStream):
        def close(self):
            closed.append(True)

    engine = engine_with(lambda request: httpx.Response(200, stream=Tracked(b"OGG!"),
                                                        headers={"content-type": "audio/webm"}))
    status, headers, stream = engine.media(1, 2)
    assert status == 200 and headers["content-type"] == "audio/webm" and not closed
    stream.close()
    assert closed, "the engine connection must be released"


def test_a_recording_stream_reads_its_bytes():
    engine = engine_with(lambda request: httpx.Response(206, content=b"WEBMDATA",
                                                        headers={"content-type": "video/webm"}))
    status, _headers, stream = engine.media(1, 2, "bytes=0-7")
    assert status == 206 and b"".join(stream) == b"WEBMDATA"
    stream.close()


def test_the_engine_client_registers_no_garbage_collection_hooks():
    import inspect
    from dialo_intel import engine_client
    assert "weakref" not in inspect.getsource(engine_client)
