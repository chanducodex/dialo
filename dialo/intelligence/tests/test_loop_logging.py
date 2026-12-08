"""The background loops survive a failing pass and log it with its traceback, so the cause can be found."""
import logging
import threading
from types import SimpleNamespace

import pytest

from dialo_intel.email_worker import worker_loop
from dialo_intel.routines import routines_loop
from dialo_intel.scheduler import planner_loop
from dialo_intel.web import _auto_analyze_loop


def _boom(done: threading.Event):
    def fail(*_args, **_kwargs):
        done.set()                                   # one pass, then the loop ends
        raise RuntimeError("the stack restarted")
    return fail


def _auto_analysis(done):
    _auto_analyze_loop(SimpleNamespace(analyze_pending=_boom(done)), SimpleNamespace(active_engines=list), 0, done)


def _planner(done):
    planner_loop(SimpleNamespace(run_once=_boom(done), wait_for_work=lambda every_s, stop: None), 0, done)


def _emails(done):
    worker_loop(SimpleNamespace(run_once=_boom(done)), 0, done)


def _routines(done):
    routines_loop(SimpleNamespace(run_due=_boom(done)), 0, done)


@pytest.mark.parametrize("run", [_auto_analysis, _planner, _emails, _routines])
def test_a_failing_pass_is_logged_with_its_traceback(run, caplog):
    done = threading.Event()
    with caplog.at_level(logging.WARNING):
        run(done)
    failed = [r for r in caplog.records if r.levelno == logging.WARNING and "failed" in r.getMessage()]
    assert failed and failed[0].exc_info is not None and failed[0].exc_info[0] is RuntimeError
