"""Reading many engine accounts at once: results in call order, failures and late answers reported (never raised),
and the whole read bounded by its deadline however slow one account is."""
import threading
import time

from dialo_intel.engine_client import EngineError
from dialo_intel.engine_fanout import fan_out


def test_results_come_back_in_the_order_asked_with_failures_reported():
    def fails():
        raise EngineError("The Dialo meeting engine answered 401 for /meetings.", 401)

    outcomes = fan_out([lambda: 1, fails, lambda: 3], deadline_s=2)
    assert [o.value for o in outcomes] == [1, None, 3]
    assert [o.ok for o in outcomes] == [True, False, True]
    assert isinstance(outcomes[1].error, EngineError) and not outcomes[1].late


def test_a_hung_call_is_reported_late_and_does_not_hold_up_the_rest():
    release = threading.Event()
    started = time.monotonic()
    outcomes = fan_out([lambda: release.wait(30) and "late", lambda: "quick"], deadline_s=0.3)
    elapsed = time.monotonic() - started
    release.set()
    assert elapsed < 1.5
    assert outcomes[0].late and not outcomes[0].ok and outcomes[0].value is None
    assert outcomes[1].value == "quick"


def test_calls_run_side_by_side_within_the_worker_limit():
    def slow(n):
        return lambda: time.sleep(0.2) or n

    started = time.monotonic()
    outcomes = fan_out([slow(n) for n in range(20)], deadline_s=5, max_workers=10)
    assert [o.value for o in outcomes] == list(range(20))
    assert time.monotonic() - started < 1.5                     # 20 x 0.2 s one after another would be 4 s


def test_nothing_to_do_is_quick():
    assert fan_out([], deadline_s=1) == []
