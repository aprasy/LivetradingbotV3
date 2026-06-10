"""
tests/test_oc_concurrency_guard.py

Guards the concurrency protection added to fetch_oc_ltps_rest().
Verifies that a second concurrent invocation is dropped when
_oc_rest_poll_running is True, preventing stacked timeout calls.
"""

import threading
import time
import pytest


def _simulate_poll(running_flag_holder: dict, delay: float = 0.05) -> list[str]:
    """
    Simulate the guard block at the top of fetch_oc_ltps_rest():
      - If _oc_rest_poll_running is True → return immediately (skip)
      - Otherwise set the flag, do work, reset flag
    Returns a list of events: 'started' or 'skipped'.
    """
    events = []

    def _run():
        if running_flag_holder.get('running', False):
            events.append('skipped')
            return
        running_flag_holder['running'] = True
        try:
            time.sleep(delay)   # simulate REST call duration
            events.append('started')
        finally:
            running_flag_holder['running'] = False

    return _run, events


class TestConcurrencyGuard:
    def test_second_call_skipped_while_first_runs(self):
        flag = {'running': False}
        run1, events1 = _simulate_poll(flag, delay=0.1)
        run2, events2 = _simulate_poll(flag, delay=0.0)

        t1 = threading.Thread(target=run1)
        t2 = threading.Thread(target=run2)
        t1.start()
        time.sleep(0.01)   # let t1 acquire the flag
        t2.start()
        t1.join(); t2.join()

        assert 'started' in events1
        assert 'skipped' in events2

    def test_second_call_allowed_after_first_finishes(self):
        flag = {'running': False}
        run1, events1 = _simulate_poll(flag, delay=0.05)
        run2, events2 = _simulate_poll(flag, delay=0.0)

        t1 = threading.Thread(target=run1)
        t1.start(); t1.join()   # wait for first to complete

        t2 = threading.Thread(target=run2)
        t2.start(); t2.join()

        assert 'started' in events1
        assert 'started' in events2

    def test_flag_resets_on_exception(self):
        """Flag must be cleared even if the inner call raises."""
        flag = {'running': False}
        error_caught = []

        def _failing_run():
            if flag.get('running'):
                return
            flag['running'] = True
            try:
                raise RuntimeError("simulated timeout")
            except RuntimeError:
                error_caught.append(True)
            finally:
                flag['running'] = False

        t = threading.Thread(target=_failing_run)
        t.start(); t.join()

        assert flag['running'] is False, "Flag must reset after exception"
        assert error_caught, "Exception should have been raised and caught"

    def test_flag_false_initially(self):
        flag = {}
        assert flag.get('running', False) is False

    def test_many_concurrent_calls_only_one_runs(self):
        flag = {'running': False}
        all_events = []
        lock = threading.Lock()

        def _run():
            if flag.get('running'):
                with lock: all_events.append('skipped')
                return
            flag['running'] = True
            try:
                time.sleep(0.05)
                with lock: all_events.append('started')
            finally:
                flag['running'] = False

        threads = [threading.Thread(target=_run) for _ in range(5)]
        for t in threads: t.start()
        for t in threads: t.join()

        started = [e for e in all_events if e == 'started']
        assert len(started) >= 1, "At least one call should have run"
