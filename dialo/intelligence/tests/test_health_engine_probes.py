"""System health asks the engine's three services side by side, so a slow engine holds the page up for one probe's
time limit, not three; a probe still running at the page's deadline shows as down instead of holding it longer."""
import threading
import time
from html import unescape

import pytest

from dialo_intel import health_probe, web_health
from tests.fakes import World

ADMIN = "admin@example.test"


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.client(ADMIN)
    return w


def test_the_three_engine_services_are_probed_side_by_side(world, monkeypatch):
    together = threading.Barrier(3, timeout=2)        # passes only when all three probes run at the same time

    def probe(url, timeout_s=2.0, transport=None):
        try:
            together.wait()
        except threading.BrokenBarrierError:
            return health_probe.Probe(False, 2000, None, {}, "ReadTimeout")
        return health_probe.Probe(True, 5, 200, {}, "")
    monkeypatch.setattr(health_probe, "probe", probe)
    page = unescape(world.client(ADMIN).get("/admin/health").text)
    assert page.count('<span class="pill good">up</span>') == 3 and "ReadTimeout" not in page


def test_a_probe_past_the_deadline_shows_as_down_without_holding_the_page(world, monkeypatch):
    release = threading.Event()

    def probe(url, timeout_s=2.0, transport=None):
        if url.startswith(world.settings.engine_admin_url):
            release.wait(5)                             # the account service hangs
        return health_probe.Probe(True, 5, 200, {}, "")
    monkeypatch.setattr(health_probe, "probe", probe)
    monkeypatch.setattr(web_health, "PROBE_DEADLINE_S", 0.3)
    try:
        started = time.monotonic()
        page = unescape(world.client(ADMIN).get("/admin/health").text)
        assert time.monotonic() - started < 3
    finally:
        release.set()
    assert page.count('<span class="pill good">up</span>') == 2 and "Didn't answer in time" in page
