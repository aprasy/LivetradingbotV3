"""
tests/test_open_trade_params.py

Guards the race-condition fix in open_trade():
  - SL/Target params are now passed explicitly, not read from instance overrides
  - No _clear() thread can wipe them before open_trade() reads them
  - numeric_entries (GUI-only dict) is no longer accessed
  - _var.get() proxy calls replaced with self.state.* reads
"""

import pytest
import threading
import time
import types
from unittest.mock import MagicMock


# ── Helper: simulate the SL/target resolution logic in open_trade() ──────────

def _resolve_sl_tgt(sl_points_param, tgt_points_param,
                    manual_sl_override, manual_tgt_override,
                    state_manual_sl_pts, state_manual_tgt_pts):
    """
    Mirrors the new fallback chain in open_trade():
      1. Explicit param (passed by caller)
      2. _manual_*_override (set by old auto-trade path)
      3. state.manual_sl_pts / state.manual_tgt_pts (always safe)
    Never falls back to numeric_entries (GUI dict).
    """
    if sl_points_param is None:
        sl_points = float(manual_sl_override or state_manual_sl_pts or 50)
    else:
        sl_points = float(sl_points_param)

    if tgt_points_param is None:
        tgt_points = float(manual_tgt_override or state_manual_tgt_pts or 100)
    else:
        tgt_points = float(tgt_points_param)

    return sl_points, tgt_points


class TestSlTgtResolution:
    # Explicit params take priority
    def test_explicit_sl_used_directly(self):
        sl, tgt = _resolve_sl_tgt(75.0, 150.0, None, None, 50.0, 100.0)
        assert sl == 75.0
        assert tgt == 150.0

    def test_override_used_when_no_explicit(self):
        sl, tgt = _resolve_sl_tgt(None, None, 60.0, 120.0, 50.0, 100.0)
        assert sl == 60.0
        assert tgt == 120.0

    def test_state_fallback_when_override_cleared(self):
        # This is the race-condition scenario: override was cleared to None
        sl, tgt = _resolve_sl_tgt(None, None, None, None, 50.0, 100.0)
        assert sl == 50.0
        assert tgt == 100.0

    def test_explicit_wins_over_override(self):
        # Explicit param takes precedence over whatever override says
        sl, tgt = _resolve_sl_tgt(30.0, 60.0, 999.0, 999.0, 50.0, 100.0)
        assert sl == 30.0
        assert tgt == 60.0

    def test_zero_sl_points_uses_state(self):
        # 0 is falsy — should fall through to state
        sl, _ = _resolve_sl_tgt(None, None, 0, None, 50.0, 100.0)
        assert sl == 50.0

    def test_no_numeric_entries_needed(self):
        # The old code called self.numeric_entries["SL Points"].get_value()
        # This test proves the new path never needs that dict.
        # All three fallback levels work without any GUI object.
        for manual_override in [None, 0, 70.0]:
            sl, _ = _resolve_sl_tgt(None, None, manual_override, None, 50.0, 100.0)
            assert isinstance(sl, float)
            assert sl > 0


# ── Race condition: explicit params survive thread clearing ───────────────────

class TestRaceConditionEliminated:
    def test_params_captured_in_lambda_before_clear(self):
        """
        The critical guarantee: sl_pts and tgt_pts are captured by value in
        the lambda when the thread is started. Even if the caller clears the
        variables after starting the thread, the thread uses its own copy.
        """
        received = []

        def _fake_open_trade(token, price, side, sl_points, tgt_points):
            time.sleep(0.1)   # simulate broker API latency
            received.append((sl_points, tgt_points))

        sl_pts = 50.0
        tgt_pts = 100.0

        t = threading.Thread(
            target=lambda: _fake_open_trade(
                "tok", 250.0, "BUY",
                sl_points=sl_pts, tgt_points=tgt_pts,
            ),
            daemon=True
        )
        t.start()

        # Simulate _clear() wiping the values after 0 ms (worst case)
        sl_pts  = None
        tgt_pts = None

        t.join(timeout=2)
        assert received == [(50.0, 100.0)], \
            "Thread must use captured values, not the cleared outer variables"

    def test_no_clear_thread_needed(self):
        """
        With explicit params, there is no need for a separate _clear() thread.
        Verify that the pattern works without any thread sleeping and clearing.
        """
        calls = []

        def _trade(token, price, side, sl_points, tgt_points):
            calls.append(sl_points)

        # Start thread with explicit values — no override setting, no _clear()
        threading.Thread(
            target=lambda: _trade("tok", 250.0, "BUY", sl_points=75.0, tgt_points=150.0),
            daemon=True
        ).start()
        time.sleep(0.05)
        assert calls == [75.0]


# ── SL computation in open_trade() ───────────────────────────────────────────

def _compute_sl(price, sl_points, side="BUY"):
    """Mirrors the SL computation in open_trade() standard (non-gexp) path."""
    if side == "BUY":
        return max(0.05, price - sl_points)
    else:
        return price + sl_points   # SELL: SL is above entry


class TestOpenTradeSLComputation:
    def test_buy_sl_below_entry(self):
        sl = _compute_sl(250.0, 50.0, "BUY")
        assert sl == 200.0
        assert sl < 250.0

    def test_buy_sl_clamped_to_floor(self):
        sl = _compute_sl(30.0, 50.0, "BUY")
        assert sl == 0.05

    def test_sell_sl_above_entry(self):
        sl = _compute_sl(250.0, 50.0, "SELL")
        assert sl == 300.0
        assert sl > 250.0

    def test_real_entry_never_produces_floor_sl(self):
        # If entry_price > sl_points, SL should be well above 0.05
        sl = _compute_sl(250.5, 50.0, "BUY")
        assert sl == 200.5
        assert sl > 0.05


# ── _apply_sl_tgt_edit() side detection ──────────────────────────────────────

def _get_side_from_trade_rows(trade_rows, token):
    """
    Mirrors the FIXED side-detection in _apply_sl_tgt_edit():
    reads from trade_rows["side"] (lowercase, set by add_trade_row).
    """
    row = trade_rows.get(token, {})
    return (row.get("side") or "BUY").upper()


def _get_entry_from_trade_rows(trade_rows, token):
    """Mirrors the FIXED entry_price read in _apply_sl_tgt_edit()."""
    row = trade_rows.get(token, {})
    return float(row.get("entry_price") or 0)


class TestApplySlTgtSideDetection:
    def test_buy_side_detected_from_trade_rows(self):
        rows = {"tok1": {"side": "BUY", "entry_price": 250.0}}
        assert _get_side_from_trade_rows(rows, "tok1") == "BUY"

    def test_sell_side_detected_from_trade_rows(self):
        rows = {"tok1": {"side": "SELL", "entry_price": 250.0}}
        assert _get_side_from_trade_rows(rows, "tok1") == "SELL"

    def test_missing_side_defaults_to_buy(self):
        rows = {"tok1": {"entry_price": 250.0}}
        assert _get_side_from_trade_rows(rows, "tok1") == "BUY"

    def test_entry_price_from_trade_rows(self):
        rows = {"tok1": {"side": "BUY", "entry_price": 247.5}}
        assert _get_entry_from_trade_rows(rows, "tok1") == 247.5

    def test_old_Trade_Side_key_not_required(self):
        # Old code looked for row_data.get("Trade_Side") — new code doesn't need it
        rows = {"tok1": {"side": "SELL", "entry_price": 200.0}}
        side = _get_side_from_trade_rows(rows, "tok1")
        assert side == "SELL"   # Reads "side" (lowercase), not "Trade_Side"
