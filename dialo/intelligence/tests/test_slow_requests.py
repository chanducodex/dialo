"""The slow-request watchdog logs where every thread is, once, when a request hangs."""
import logging

from dialo_intel.slow_requests import SlowRequests


def test_a_hanging_request_is_reported_once_with_every_threads_stack(caplog):
    now = [0.0]
    watch = SlowRequests(slow_after_s=60, clock=lambda: now[0])
    rid = watch.start("GET", "/meetings/24")
    now[0] = 30
    assert watch.check() == []
    now[0] = 61
    with caplog.at_level(logging.WARNING, logger="dialo.slow"):
        assert watch.check() == ["GET /meetings/24"]
    assert "--- thread" in caplog.text and "test_a_hanging_request" in caplog.text
    now[0] = 200
    assert watch.check() == []                          # once per request
    watch.end(rid)


def test_streams_that_run_long_by_design_are_left_out():
    now = [0.0]
    watch = SlowRequests(slow_after_s=1, clock=lambda: now[0])
    assert watch.start("GET", "/meetings/24/live/stream") is None
    assert watch.start("GET", "/meetings/24/recording") is None
    now[0] = 100
    assert watch.check() == []


def test_a_finished_request_is_forgotten():
    now = [0.0]
    watch = SlowRequests(slow_after_s=1, clock=lambda: now[0])
    watch.end(watch.start("POST", "/ask"))
    now[0] = 100
    assert watch.check() == []
