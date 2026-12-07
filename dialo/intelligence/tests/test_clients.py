import json
import subprocess
from pathlib import Path

import httpx
import pytest

from dialo_intel import cli
from dialo_intel.captions import parse_jsonl
from dialo_intel.config import Settings
from dialo_intel.hubspot import build_sync_plan, property_setup_plan, send_plan
from dialo_intel.vexa_client import CaptionsSource, VexaClient, VexaError, meeting_ref
from tests.test_hubspot import stored


def vexa_with(handler) -> VexaClient:
    client = httpx.Client(base_url="http://vexa", transport=httpx.MockTransport(handler))
    return VexaClient("http://vexa", "key", client=client)


def test_vexa_client_reads_meetings_segments_and_sends_bots():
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

    vexa = vexa_with(handler)
    rows = vexa.meetings()
    assert meeting_ref(rows[0]).started_at.year == 2026
    assert vexa.segments(1) == [{"text": "hi"}]
    assert vexa.send_bot("https://teams.microsoft.com/meet/1", "Dialo")["status"] == "requested"
    assert ("POST", "/bots") in seen


def test_vexa_errors_are_readable():
    vexa = vexa_with(lambda request: httpx.Response(503, text="down"))
    with pytest.raises(VexaError, match="503"):
        vexa.meeting(1)
    with pytest.raises(VexaError, match="could not be sent"):
        vexa.send_bot("https://teams.microsoft.com/meet/1", "Dialo")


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
    assert [r["index"] for r in results] == [1, 2] and "/crm/v3/objects/meetings" not in seen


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
    monkeypatch.setenv("VEXA_API_KEY", "vxa_env")
    assert Settings().vexa_api_key() == "vxa_env"
    monkeypatch.delenv("VEXA_API_KEY")
    key = tmp_path / "k"
    key.write_text("vxa_file\n")
    assert Settings(vexa_key_file=key).vexa_api_key() == "vxa_file"
    with pytest.raises(RuntimeError):
        Settings(vexa_key_file=tmp_path / "missing").vexa_api_key()


def test_cli_digest_runs_on_an_empty_store(tmp_path, capsys):
    assert cli.main(["--data-dir", str(tmp_path), "digest"]) == 0
    assert "0 meeting(s)" in capsys.readouterr().out


def test_cli_reports_errors_without_a_traceback(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("VEXA_API_KEY", raising=False)
    code = cli.main(["--vexa-key-file", str(tmp_path / "missing"), "--data-dir", str(tmp_path), "analyze", "1"])
    assert code == 1 and "No Vexa API key" in capsys.readouterr().err
