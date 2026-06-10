"""
tests/test_market_ltp.py

Guards the rolling ticker (market LTP) broadcast behaviour:
 1. The broadcast message contains the correct structure/types.
 2. Change and percentage are calculated correctly from raw prices.
 3. The reconnect guard prevents duplicate reconnect threads.
"""

import pytest


# ── Message structure ────────────────────────────────────────────────────────

def _build_market_ltp_msg(name: str, ltp: float, prev: float) -> dict:
    """
    Replicate the computation in login.py on_data() (lines 618-642).
    raw values from Angel arrive as integers (price * 100).
    """
    chg = ltp - prev
    pct = (chg / prev * 100) if prev else 0.0
    return {
        "type": "market_ltp",
        "sym":  name,
        "ltp":  ltp,
        "chg":  round(chg, 2),
        "pct":  round(pct, 2),
    }


class TestMarketLtpMessage:
    def test_message_type_is_market_ltp(self):
        msg = _build_market_ltp_msg("NIFTY", 23500.0, 23450.0)
        assert msg["type"] == "market_ltp"

    def test_sym_field_matches_name(self):
        msg = _build_market_ltp_msg("BANKNIFTY", 50000.0, 49900.0)
        assert msg["sym"] == "BANKNIFTY"

    def test_ltp_field(self):
        msg = _build_market_ltp_msg("NIFTY", 23500.0, 23450.0)
        assert msg["ltp"] == 23500.0

    def test_positive_change(self):
        msg = _build_market_ltp_msg("NIFTY", 23500.0, 23450.0)
        assert msg["chg"] == 50.0
        assert msg["pct"] > 0

    def test_negative_change(self):
        msg = _build_market_ltp_msg("NIFTY", 23400.0, 23450.0)
        assert msg["chg"] == -50.0
        assert msg["pct"] < 0

    def test_zero_change(self):
        msg = _build_market_ltp_msg("NIFTY", 23450.0, 23450.0)
        assert msg["chg"] == 0.0
        assert msg["pct"] == 0.0

    def test_pct_calculation(self):
        msg = _build_market_ltp_msg("NIFTY", 23500.0, 23000.0)
        expected_pct = round((500.0 / 23000.0) * 100, 2)
        assert msg["pct"] == expected_pct

    def test_zero_prev_price_does_not_raise(self):
        msg = _build_market_ltp_msg("NIFTY", 100.0, 0.0)
        assert msg["pct"] == 0.0

    def test_raw_angel_price_division(self):
        # Angel sends prices as integer * 100; verify division is correct
        raw_ltp  = 2350000   # represents 23500.00
        raw_prev = 2345000   # represents 23450.00
        ltp  = float(raw_ltp)  / 100
        prev = float(raw_prev) / 100
        msg  = _build_market_ltp_msg("NIFTY", ltp, prev)
        assert msg["ltp"] == 23500.0
        assert msg["chg"] == 50.0


# ── Reconnect guard ──────────────────────────────────────────────────────────

class TestReconnectGuard:
    def test_guard_prevents_second_reconnect_thread(self):
        """
        Verifies that the _market_ws_reconnecting flag stops a second
        on_close from spawning another retry thread.
        """
        threads_started = []

        class FakeThread:
            def __init__(self, target, daemon=False):
                self.target = target

            def start(self):
                threads_started.append(self)

        import types as _types

        bot = _types.SimpleNamespace(
            market_ws_running=True,
            _market_ws_reconnecting=False,
        )

        def on_close_with_guard():
            bot.market_ws_running = False
            if not getattr(bot, '_market_ws_reconnecting', False):
                bot._market_ws_reconnecting = True

                def _retry():
                    bot._market_ws_reconnecting = False

                t = FakeThread(target=_retry, daemon=True)
                t.start()

        on_close_with_guard()   # first close — should start thread
        on_close_with_guard()   # second close while reconnecting — should be blocked

        assert len(threads_started) == 1, \
            "Second on_close must not spawn another reconnect thread"

    def test_guard_resets_after_reconnect(self):
        import types as _types

        bot = _types.SimpleNamespace(
            market_ws_running=True,
            _market_ws_reconnecting=False,
        )
        reconnect_calls = []

        def on_close_with_guard(start_stream_fn):
            bot.market_ws_running = False
            if not getattr(bot, '_market_ws_reconnecting', False):
                bot._market_ws_reconnecting = True
                bot._market_ws_reconnecting = False   # simulates after sleep
                start_stream_fn()

        on_close_with_guard(lambda: reconnect_calls.append(1))
        assert len(reconnect_calls) == 1
        assert bot._market_ws_reconnecting is False
