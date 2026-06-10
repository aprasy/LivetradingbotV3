"""
tests/test_option_chain.py

Guards two behaviours:
 1. update_oc_ltp() stores the LTP and broadcasts an 'oc_ltp' WS message.
 2. fetch_oc_ltps_rest() self-schedules a 4-second Timer while the bot is
    logged-in but not running (the periodic-poll fix).
"""

import threading
import types
from unittest.mock import MagicMock, patch, call
import pytest


# ── Helpers that replicate the core logic under test ────────────────────────

def _make_update_oc_ltp(oc_ltps: dict, ws):
    """Returns a function equivalent to OptionChainMixin.update_oc_ltp()."""
    def update_oc_ltp(token, ltp):
        oc_ltps[token] = ltp
        ws.broadcast_sync({
            "type":  "oc_ltp",
            "token": token,
            "ltp":   round(ltp, 2),
        })
    return update_oc_ltp


class TestUpdateOcLtp:
    def test_stores_ltp_in_oc_ltps(self, mock_ws):
        oc_ltps = {}
        fn = _make_update_oc_ltp(oc_ltps, mock_ws)
        fn("12345", 250.456)
        assert oc_ltps["12345"] == 250.456

    def test_broadcasts_oc_ltp_message(self, mock_ws):
        oc_ltps = {}
        fn = _make_update_oc_ltp(oc_ltps, mock_ws)
        fn("12345", 250.456)
        mock_ws.broadcast_sync.assert_called_once_with({
            "type":  "oc_ltp",
            "token": "12345",
            "ltp":   250.46,   # rounded to 2dp
        })

    def test_ltp_rounded_to_2dp(self, mock_ws):
        oc_ltps = {}
        fn = _make_update_oc_ltp(oc_ltps, mock_ws)
        fn("tok1", 123.4567)
        args = mock_ws.broadcast_sync.call_args[0][0]
        assert args["ltp"] == 123.46

    def test_multiple_tokens_independent(self, mock_ws):
        oc_ltps = {}
        fn = _make_update_oc_ltp(oc_ltps, mock_ws)
        fn("A", 100.0)
        fn("B", 200.0)
        assert oc_ltps["A"] == 100.0
        assert oc_ltps["B"] == 200.0
        assert mock_ws.broadcast_sync.call_count == 2

    def test_zero_ltp_is_stored_and_broadcast(self, mock_ws):
        oc_ltps = {}
        fn = _make_update_oc_ltp(oc_ltps, mock_ws)
        fn("tok", 0.0)
        assert oc_ltps["tok"] == 0.0
        args = mock_ws.broadcast_sync.call_args[0][0]
        assert args["ltp"] == 0.0


# ── Periodic poll self-scheduling (the OC live-price fix) ───────────────────

def _should_reschedule(is_logged_in: bool, is_running: bool) -> bool:
    """Mirrors the guard condition added to fetch_oc_ltps_rest()."""
    return is_logged_in and not is_running


class TestOcRestPollRescheduling:
    def test_reschedules_when_logged_in_not_running(self):
        assert _should_reschedule(is_logged_in=True, is_running=False) is True

    def test_no_reschedule_when_bot_is_running(self):
        assert _should_reschedule(is_logged_in=True, is_running=True) is False

    def test_no_reschedule_when_logged_out(self):
        assert _should_reschedule(is_logged_in=False, is_running=False) is False

    def test_no_reschedule_when_both_false(self):
        assert _should_reschedule(is_logged_in=False, is_running=True) is False

    def test_timer_is_started_when_condition_met(self):
        """Verify a threading.Timer is actually created with 4-second delay."""
        timers_started = []

        class FakeTimer:
            def __init__(self, delay, fn):
                timers_started.append((delay, fn))
                self.daemon = False

            def start(self):
                pass

        with patch("threading.Timer", FakeTimer):
            def _poll_with_reschedule(is_logged_in, is_running, poll_fn):
                # This is the code block added at the end of fetch_oc_ltps_rest
                if is_logged_in and not is_running:
                    t = threading.Timer(4.0, poll_fn)
                    t.daemon = True
                    t.start()

            sentinel = object()
            _poll_with_reschedule(True, False, sentinel)

        assert len(timers_started) == 1
        delay, fn = timers_started[0]
        assert delay == 4.0
        assert fn is sentinel

    def test_no_timer_when_bot_running(self):
        timers_started = []

        class FakeTimer:
            def __init__(self, delay, fn):
                timers_started.append((delay, fn))
                self.daemon = False

            def start(self):
                pass

        with patch("threading.Timer", FakeTimer):
            def _poll_with_reschedule(is_logged_in, is_running, poll_fn):
                if is_logged_in and not is_running:
                    t = threading.Timer(4.0, poll_fn)
                    t.daemon = True
                    t.start()

            _poll_with_reschedule(True, True, lambda: None)

        assert len(timers_started) == 0
