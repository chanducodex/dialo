"""What Dialo says about its own setup: one log line per integration when it starts (never a secret), the same on
System health, a clear reason when email isn't set up, clear messages for unusable settings, and emails a stopped
Dialo left half-sent explained instead of silent."""
import json
import logging
from html import unescape

import pytest
from fastapi.testclient import TestClient

from dialo_intel import health_probe, web_ready
from dialo_intel.config import ConfigError, Settings
from dialo_intel.email_log import EmailLog
from dialo_intel.integrations import integrations, log_report
from dialo_intel.llm_api import build_backends
from dialo_intel.mailer import load_mail_config
from dialo_intel.settings_store import SettingsStore
from tests.fakes import World

ADMIN = "admin@example.test"
TENANT = "11111111-2222-3333-4444-555555555555"
KEY = "sk-ant-test-NOT-A-REAL-KEY-5678"
TOKEN = "pat-na1-NOT-A-REAL-TOKEN-9"
GMAIL_SECRET = "gmail-secret-NOT-REAL"


@pytest.fixture(autouse=True)
def quiet_engine(monkeypatch):
    monkeypatch.setattr(health_probe, "probe",
                        lambda url, timeout_s=2.0, transport=None: health_probe.Probe(True, 3, 200, {}, ""))
    monkeypatch.setattr(web_ready, "CACHE_S", 0)
    for name in ("DIALO_MAIL_TRANSPORT", "DIALO_GRAPH_TENANT_ID", "DIALO_GRAPH_CLIENT_ID", "DIALO_GRAPH_CLIENT_SECRET",
                 "DIALO_MAIL_SENDER", "DIALO_GRAPH_ENV_FILE", "DIALO_GMAIL_TOKEN_FILE", "DIALO_GMAIL_TOKEN_JSON",
                 "ANTHROPIC_API_KEY", "DIALO_ANTHROPIC_KEY_FILE", "DIALO_LLM", "DIALO_STT_URL", "DIALO_ENGINE_ENV_FILE"):
        monkeypatch.delenv(name, raising=False)


# ---- why email isn't set up ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("env, reason", [
    ({"DIALO_MAIL_TRANSPORT": "gmial"}, "DIALO_MAIL_TRANSPORT names an unknown transport: use graph or gmail."),
    ({}, "Microsoft 365 email needs DIALO_GRAPH_TENANT_ID, DIALO_GRAPH_CLIENT_ID, its client secret and "
         "DIALO_MAIL_SENDER."),
    ({"DIALO_GRAPH_TENANT_ID": TENANT, "DIALO_GRAPH_CLIENT_ID": "app", "DIALO_GRAPH_CLIENT_SECRET": "s"},
     "Microsoft 365 email needs DIALO_MAIL_SENDER."),
    ({"DIALO_GRAPH_TENANT_ID": "not a tenant", "DIALO_GRAPH_CLIENT_ID": "app", "DIALO_GRAPH_CLIENT_SECRET": "s",
      "DIALO_MAIL_SENDER": "dialo@example.test"}, "DIALO_GRAPH_TENANT_ID isn't a tenant id or domain."),
    ({"DIALO_GRAPH_TENANT_ID": TENANT, "DIALO_GRAPH_CLIENT_ID": "app", "DIALO_GRAPH_CLIENT_SECRET": "s",
      "DIALO_MAIL_SENDER": "nobody"}, "DIALO_MAIL_SENDER isn't an email address."),
    ({"DIALO_MAIL_TRANSPORT": "gmail"}, "Gmail needs DIALO_GMAIL_TOKEN_FILE or DIALO_GMAIL_TOKEN_JSON."),
    ({"DIALO_MAIL_TRANSPORT": "gmail", "DIALO_GMAIL_TOKEN_JSON": "{not json"}, "DIALO_GMAIL_TOKEN_JSON isn't valid JSON."),
    ({"DIALO_MAIL_TRANSPORT": "gmail", "DIALO_GMAIL_TOKEN_JSON": json.dumps({"client_id": "c"})},
     "DIALO_GMAIL_TOKEN_JSON lacks refresh_token, client_id or client_secret."),
])
def test_email_that_isnt_set_up_says_why_naming_settings_never_values(env, reason):
    config = load_mail_config(env)
    assert not config.configured and config.why_not == reason


def test_an_unreadable_gmail_token_file_says_so(tmp_path):
    config = load_mail_config({"DIALO_MAIL_TRANSPORT": "gmail", "DIALO_GMAIL_TOKEN_FILE": str(tmp_path / "gone.json")})
    assert config.why_not == "The Gmail token file (DIALO_GMAIL_TOKEN_FILE) can't be read."


def test_email_that_is_set_up_has_no_reason():
    config = load_mail_config({"DIALO_GRAPH_TENANT_ID": TENANT, "DIALO_GRAPH_CLIENT_ID": "app",
                               "DIALO_GRAPH_CLIENT_SECRET": "s", "DIALO_MAIL_SENDER": "dialo@example.test"})
    assert config.configured and config.why_not == ""


def test_a_misnamed_mail_transport_shows_its_reason_on_health(tmp_path, monkeypatch):
    monkeypatch.setenv("DIALO_MAIL_TRANSPORT", "gmial")
    world = World(tmp_path)
    page = unescape(world.client(ADMIN).get("/admin/health").text)
    assert "DIALO_MAIL_TRANSPORT names an unknown transport: use graph or gmail." in page


# ---- the startup report --------------------------------------------------------------------------------------------
def test_one_line_per_integration_and_never_a_secret(tmp_path, caplog):
    env = {"ANTHROPIC_API_KEY": KEY, "DIALO_MAIL_TRANSPORT": "gmail",
           "DIALO_GMAIL_TOKEN_JSON": json.dumps({"refresh_token": "r", "client_id": "c", "client_secret": GMAIL_SECRET})}
    settings = Settings(data_dir=tmp_path, hubspot_token=TOKEN)
    names = [item.name for item in integrations(settings, env)]
    assert names == ["Email", "AI", "HubSpot", "Speech-to-text for dictation"]
    with caplog.at_level(logging.INFO, logger="dialo.startup"):
        log_report(settings, env)
    lines = [r.getMessage() for r in caplog.records if r.name == "dialo.startup"]
    assert any(line.startswith("Email: set up through Gmail") for line in lines)
    assert any(line.startswith("AI: Claude API") and "commercial terms" in line for line in lines)
    assert any(line.startswith("HubSpot: live") for line in lines)
    assert any(line.startswith("Speech-to-text for dictation: not set up") for line in lines)
    assert not any(secret in caplog.text for secret in (KEY, TOKEN, GMAIL_SECRET))


def test_the_report_names_what_is_missing(tmp_path):
    found = {item.name: item for item in integrations(Settings(data_dir=tmp_path), {"DIALO_MAIL_TRANSPORT": "smtp"})}
    assert not found["Email"].ready and "use graph or gmail" in found["Email"].reason
    assert found["HubSpot"].state == "preview only" and "HUBSPOT_TOKEN" in found["HubSpot"].reason
    assert found["AI"].state.startswith("Claude Code subscription") and "consumer terms" in found["AI"].reason


def test_dialo_logs_the_report_when_it_starts(tmp_path, caplog):
    world = World(tmp_path, rows=[])
    with caplog.at_level(logging.INFO, logger="dialo.startup"):
        with TestClient(world.app, base_url="http://127.0.0.1:3220"):
            pass
    lines = [r.getMessage() for r in caplog.records if r.name == "dialo.startup"]
    assert any(line.startswith("Email: not set up") for line in lines)
    assert any(line.startswith("Notetakers: at most 4 at once") for line in lines)


def test_health_shows_each_integration_and_its_reason(tmp_path):
    world = World(tmp_path, hubspot_token=TOKEN)
    page = unescape(world.client(ADMIN).get("/admin/health").text)
    assert "Configuration" in page and "Speech-to-text for dictation" in page and "HubSpot" in page
    assert TOKEN not in page


# ---- settings Dialo can't use ----------------------------------------------------------------------------------
@pytest.mark.parametrize("name, value, message", [
    ("DIALO_PORT", "32x0", "DIALO_PORT must be a whole number."),
    ("DIALO_PORT", "70000", "DIALO_PORT must be at most 65535."),
    ("DIALO_MAX_LIVE_NOTETAKERS", "-1", "DIALO_MAX_LIVE_NOTETAKERS must be at least 0."),
    ("DIALO_AUTO_ANALYZE_LOOKBACK_H", "a day", "DIALO_AUTO_ANALYZE_LOOKBACK_H must be a whole number."),
    ("DIALO_AUTO_ANALYZE_EVERY_S", "2", "DIALO_AUTO_ANALYZE_EVERY_S must be at least 10."),
    ("DIALO_AUTO_ANALYZE", "maybe", "DIALO_AUTO_ANALYZE must be true or false."),
    ("DIALO_SECURE_COOKIES", "ture", "DIALO_SECURE_COOKIES must be true or false."),
])
def test_unusable_settings_stop_dialo_with_a_clear_message(monkeypatch, name, value, message):
    monkeypatch.setenv(name, value)
    with pytest.raises(ConfigError) as raised:
        Settings.from_env()
    assert str(raised.value) == message


def test_settings_defaults_and_spellings(monkeypatch):
    for name in ("DIALO_MAX_LIVE_NOTETAKERS", "DIALO_EXIT_WHEN_STALLED", "DIALO_AUTO_ANALYZE_EVERY_S"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DIALO_AUTO_ANALYZE", "off")
    monkeypatch.setenv("DIALO_CAPTIONS", "On")
    settings = Settings.from_env()
    assert settings.max_live_notetakers == 4 and settings.exit_when_stalled is False
    assert settings.auto_analyze is False and settings.captions is True and settings.auto_analyze_every_s == 60
    monkeypatch.setenv("DIALO_MAX_LIVE_NOTETAKERS", "0")
    monkeypatch.setenv("DIALO_AUTO_ANALYZE_EVERY_S", "120")
    again = Settings.from_env()
    assert again.max_live_notetakers == 0 and again.auto_analyze_every_s == 120


def test_dialo_llm_auto_means_the_api_when_a_key_is_set(tmp_path):
    store = SettingsStore(tmp_path / "s.db")
    _analysis, _ask, label = build_backends(store, cli_model="sonnet", analysis_timeout_s=600, ask_timeout_s=120,
                                            env={"DIALO_LLM": "auto", "ANTHROPIC_API_KEY": KEY})
    assert label == "claude-api"
    _analysis, _ask, label = build_backends(store, cli_model="sonnet", analysis_timeout_s=600, ask_timeout_s=120,
                                            env={"DIALO_LLM": "auto"})
    assert label == "claude-cli:sonnet"


# ---- emails left half-sent by a stopped Dialo ----------------------------------------------------------------------
def test_a_send_cut_off_by_a_stop_is_explained_and_never_retried_by_itself(tmp_path):
    log = EmailLog(tmp_path / "dialo.db")
    assert log.reserve("recap:6", "recap", ["sam@example.test"], "Recap", "automatic") is None
    log.reserve("recap:7", "recap", ["sam@example.test"], "Recap", "automatic")
    log.finish("recap:7", False, "Gmail didn't answer in time.", uncertain=True)
    assert log.mark_interrupted() == 1
    cut = log.send_state("recap:6")
    assert cut["status"] == "sending" and "stopped while sending" in cut["error"]
    assert log.send_state("recap:7")["error"] == "Gmail didn't answer in time."      # its own reason stays
    assert log.mark_interrupted() == 0


def test_a_retry_claim_starts_without_the_last_failures_reason(tmp_path):
    log = EmailLog(tmp_path / "dialo.db")
    log.reserve("recap:6", "recap", ["sam@example.test"], "Recap", "automatic")
    log.finish("recap:6", False, "Can't reach Gmail (ConnectError).")
    assert log.reserve("recap:6", "recap", ["sam@example.test"], "Recap", "admin", manual=True) is None
    assert log.send_state("recap:6")["error"] == ""
    assert log.mark_interrupted() == 1


def test_dialo_explains_half_sent_emails_when_it_starts(tmp_path, caplog):
    world = World(tmp_path, rows=[])
    EmailLog(tmp_path / "dialo.db").reserve("recap:6", "recap", ["sam@example.test"], "Recap", "automatic")
    with caplog.at_level(logging.WARNING, logger="dialo.startup"):
        with TestClient(world.app, base_url="http://127.0.0.1:3220"):
            pass
    assert "1 email was being sent when Dialo last stopped" in caplog.text
    assert "stopped while sending" in EmailLog(tmp_path / "dialo.db").send_state("recap:6")["error"]
