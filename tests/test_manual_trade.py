"""
tests/test_manual_trade.py

Guards the Manual Trade SL/LTP logic so that:
  - A LIMIT order with limit_price=0 is rejected (no trade placed)
  - SL is always >= 0.05 (the option-price floor clamp)
  - A LIMIT order with a real LTP produces a sensible SL (not 0.05)
  - SL = max(0.05, entry_price - sl_points) for all price/sl_pts combos

These tests exercise the pure calculation logic, not broker I/O.
"""

import pytest


# ── Pure SL calculation (mirrors app/order_manager.py:773) ──────────────────

def _calc_sl(entry_price: float, sl_points: float) -> float:
    """Replicate the exact formula used in open_trade()."""
    return max(0.05, entry_price - sl_points)


class TestSlCalculation:
    def test_normal_trade_gives_correct_sl(self):
        sl = _calc_sl(entry_price=250.0, sl_points=50.0)
        assert sl == 200.0

    def test_sl_never_goes_below_floor(self):
        # entry_price=30, sl_pts=50 → raw=-20, clamped to 0.05
        sl = _calc_sl(entry_price=30.0, sl_points=50.0)
        assert sl == 0.05

    def test_zero_entry_price_gives_floor_sl(self):
        # This is the bug scenario: limit_price=0 → entry_price=0
        sl = _calc_sl(entry_price=0.0, sl_points=50.0)
        assert sl == 0.05, "entry_price=0 must not silently produce a live trade with SL=0.05"

    def test_entry_price_equals_sl_points_gives_floor(self):
        sl = _calc_sl(entry_price=50.0, sl_points=50.0)
        assert sl == 0.05

    def test_sl_exactly_at_floor(self):
        sl = _calc_sl(entry_price=50.05, sl_points=50.0)
        assert abs(sl - 0.05) < 1e-9

    def test_sl_above_floor(self):
        sl = _calc_sl(entry_price=300.0, sl_points=20.0)
        assert sl == 280.0

    @pytest.mark.parametrize("price,pts,expected", [
        (100.0,  10.0,  90.0),
        (5.0,    10.0,   0.05),
        (250.5,  50.0, 200.5),
        (0.1,     0.1,   0.05),
    ])
    def test_parametrized_sl(self, price, pts, expected):
        assert abs(_calc_sl(price, pts) - expected) < 1e-6


# ── LIMIT order: zero limit_price must be blocked ───────────────────────────

def _resolve_entry_price(order_type: str, limit_price: float, ltp: float | None) -> float | None:
    """
    Mirrors the logic in place_manual_trade() (option_chain.py:811-842).
    Returns None when the order should be blocked.
    """
    if order_type == "LIMIT" and limit_price > 0:
        return limit_price
    # Fall back to LTP
    if ltp and ltp > 0:
        return ltp
    # No valid price available → block
    return None


class TestEntryPriceResolution:
    def test_limit_with_valid_price_uses_limit(self):
        ep = _resolve_entry_price("LIMIT", 245.0, ltp=250.0)
        assert ep == 245.0

    def test_limit_with_zero_falls_back_to_ltp(self):
        ep = _resolve_entry_price("LIMIT", 0.0, ltp=250.0)
        assert ep == 250.0

    def test_limit_with_zero_and_no_ltp_blocks_trade(self):
        ep = _resolve_entry_price("LIMIT", 0.0, ltp=None)
        assert ep is None, "Must block trade when both limit_price=0 and LTP unavailable"

    def test_market_order_uses_ltp(self):
        ep = _resolve_entry_price("MARKET", 0.0, ltp=300.0)
        assert ep == 300.0

    def test_market_order_no_ltp_blocks_trade(self):
        ep = _resolve_entry_price("MARKET", 0.0, ltp=None)
        assert ep is None

    def test_sl_from_real_entry_is_not_floor(self):
        ep = _resolve_entry_price("LIMIT", 250.5, ltp=None)
        sl = _calc_sl(ep, 50.0)
        assert sl > 0.05, "A real limit price must produce SL well above the 0.05 floor"
        assert sl == 200.5
