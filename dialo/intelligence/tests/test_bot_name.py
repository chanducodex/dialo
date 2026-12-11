"""The notetaker always joins as Dialo's name: the engine's per-person default (used for meetings planned by hand)
is set when a person gets their engine key and once at startup, and System health lists anyone who differs."""
import logging
import time
from html import unescape

import pytest
from fastapi.testclient import TestClient

from dialo_intel import health_probe
from tests.fakes import World

ADMIN, SAM, ANA = "admin@example.test", "sam@example.test", "ana@example.test"
UPSTREAM = "Vexa"                          # the engine's own default; never shown in Dialo


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(health_probe, "probe",
                        lambda url, timeout_s=2.0: health_probe.Probe(False, 2000, None, {}, "ConnectError"))
    return World(tmp_path)


def wrong_name(engine):
    engine.calendar_config = {**engine.calendar_config, "bot_name": UPSTREAM}


def name_calls(engine):
    return [c for c in engine.calendar_calls if c["bot_name"] is not None]


def test_a_new_engine_key_brings_the_default_name_into_line(world):
    world.sign_in(ADMIN)
    engine = world.operator_engine
    assert engine.calendar_config["bot_name"] == world.settings.bot_name == "Dialo Notetaker"
    assert name_calls(engine) == [{"ics_url": None, "auto_join": None, "bot_name": "Dialo Notetaker"}]


def test_only_accounts_whose_name_differs_are_changed(world):
    world.sign_in(ADMIN)
    world.sign_in(SAM)
    admin_engine, sam_engine = world.operator_engine, world.engine_of(SAM)
    wrong_name(sam_engine)
    before = len(name_calls(admin_engine)), len(name_calls(sam_engine))
    assert world.accounts.ensure_bot_names() == {"changed": 1, "failed": 0}
    assert len(name_calls(admin_engine)) == before[0] and len(name_calls(sam_engine)) == before[1] + 1
    assert sam_engine.calendar_config["bot_name"] == "Dialo Notetaker"


def test_one_unreadable_account_never_stops_the_others(world, caplog):
    world.sign_in(ADMIN)
    world.sign_in(SAM)
    world.sign_in(ANA)
    wrong_name(world.engine_of(SAM))
    wrong_name(world.engine_of(ANA))
    world.engine_of(SAM).down = True
    with caplog.at_level(logging.WARNING, logger="dialo.accounts"):
        assert world.accounts.ensure_bot_names() == {"changed": 1, "failed": 1}
    assert world.engine_of(ANA).calendar_config["bot_name"] == "Dialo Notetaker"
    assert SAM in caplog.text and UPSTREAM not in caplog.text


def test_someone_turned_back_on_gets_the_name_at_their_next_sign_in(world):
    world.sign_in(ADMIN)
    sam, _ = world.sign_in(SAM)
    admin = world.accounts.users.by_email(ADMIN)
    world.accounts.set_active(admin, sam.id, False)
    wrong_name(world.engines[sam.engine_user_id])
    world.accounts.set_active(admin, sam.id, True)
    world.sign_in(SAM)
    assert world.engine_of(SAM).calendar_config["bot_name"] == "Dialo Notetaker"


def test_startup_checks_every_active_account(world):
    world.sign_in(ADMIN)
    world.sign_in(SAM)
    wrong_name(world.engine_of(SAM))
    with TestClient(world.app):
        deadline = time.monotonic() + 3
        while world.engine_of(SAM).calendar_config["bot_name"] != "Dialo Notetaker" and time.monotonic() < deadline:
            time.sleep(0.02)
    assert world.engine_of(SAM).calendar_config["bot_name"] == "Dialo Notetaker"


def test_a_slow_account_never_holds_the_report_up(world):
    world.sign_in(ADMIN)
    world.sign_in(SAM)
    world.sign_in(ANA)
    wrong_name(world.engine_of(ANA))
    slow = world.engine_of(SAM)
    slow.calendar = lambda: time.sleep(2) or {"bot_name": "Dialo Notetaker"}
    started = time.monotonic()
    report = world.accounts.bot_name_report(deadline_s=0.3)
    assert time.monotonic() - started < 1.5
    assert [u.email for u in report["unreadable"]] == [SAM] and [u.email for u in report["different"]] == [ANA]


def test_system_health_says_when_a_name_couldnt_be_read(world):
    admin = world.client(ADMIN)
    world.client(SAM)
    world.engine_of(SAM).down = True
    page = " ".join(unescape(admin.get("/admin/health").text).split())
    assert "couldn't read the notetaker name" in page and "couldn't be read" in page
    assert "join with another name" not in page


def test_system_health_lists_accounts_with_another_name_without_showing_it(world):
    admin = world.client(ADMIN)
    world.client(SAM)
    assert "Every active account joins as Dialo Notetaker" in unescape(admin.get("/admin/health").text)
    wrong_name(world.engine_of(SAM))
    page = unescape(admin.get("/admin/health").text)
    assert "Notetaker name" in page and SAM in page and "another name" in page
    assert UPSTREAM not in page.split("</head>", 1)[1]
