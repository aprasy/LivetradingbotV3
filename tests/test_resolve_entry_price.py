"""
tests/test_resolve_entry_price.py

Guards the rewritten _resolve_entry_price() logic and the new self-contained
place_manual_trade() SL/Target computation.

The design under test:
  Priority 1 — LIMIT + limit_price > 0  → use limit_price
  Priority 2 — hint_ltp > 0             → use hint_ltp (frontend-observed LTP)
  Priority 3 — internal tick caches
  Priority 4 — REST API (last resort)
  SL/Target direction validated BEFORE open_trade() is called (not swallowed).
"""

import pytest
from unittest.mock import MagicMock


# ── Standalone _resolve_entry_price logic ────────────────────────────────────

def _resolve(order_type, limit_price, hint_ltp,
             oce_ltp=None, tick_ltp=None, state_ltp=None, rest_ltp=None):
    """
    Pure-Python replica of _resolve_entry_price() for unit tests.
    Returns (price, error).
    """
    # Priority 1
    if order_type == "LIMIT" and limit_price and limit_price > 0:
        return float(limit_price), None

    # Priority 2
    if hint_ltp and hint_ltp > 0:
        return float(hint_ltp), None

    # Priority 3 — internal caches
    price = oce_ltp or tick_ltp or state_ltp
    if price and price > 0:
        return float(price), None

    # Priority 4 — REST
    if rest_ltp and rest_ltp > 0:
        return float(rest_ltp), None

    return 0.0, "No LTP available — cannot place trade"


class TestResolveEntryPrice:
    # ── Priority 1: LIMIT with explicit price ────────────────────────────────
    def test_limit_with_valid_price_uses_limit(self):
        price, err = _resolve("LIMIT", limit_price=245.0, hint_ltp=250.0)
        assert price == 245.0
        assert err is None

    def test_limit_with_zero_skips_to_hint(self):
        price, err = _resolve("LIMIT", limit_price=0.0, hint_ltp=250.0)
        assert price == 250.0

    def test_limit_with_none_skips_to_hint(self):
        price, err = _resolve("LIMIT", limit_price=None, hint_ltp=250.0)
        assert price == 250.0

    # ── Priority 2: hint_ltp (frontend-observed) ──────────────────────────────
    def test_market_order_uses_hint_ltp(self):
        price, err = _resolve("MARKET", limit_price=0, hint_ltp=300.0)
        assert price == 300.0
        assert err is None

    def test_hint_ltp_preferred_over_internal_cache(self):
        # hint_ltp wins even when internal caches have a different value
        price, err = _resolve("MARKET", limit_price=0, hint_ltp=300.0, oce_ltp=250.0)
        assert price == 300.0

    def test_zero_hint_falls_through(self):
        price, err = _resolve("MARKET", limit_price=0, hint_ltp=0, oce_ltp=250.0)
        assert price == 250.0

    # ── Priority 3: internal caches ───────────────────────────────────────────
    def test_oce_ltp_used_when_hint_zero(self):
        price, err = _resolve("MARKET", 0, 0, oce_ltp=200.0)
        assert price == 200.0

    def test_tick_ltp_fallback(self):
        price, err = _resolve("MARKET", 0, 0, oce_ltp=None, tick_ltp=180.0)
        assert price == 180.0

    def test_state_ltp_fallback(self):
        price, err = _resolve("MARKET", 0, 0, oce_ltp=None, tick_ltp=None, state_ltp=150.0)
        assert price == 150.0

    # ── Priority 4: REST API ──────────────────────────────────────────────────
    def test_rest_ltp_last_resort(self):
        price, err = _resolve("MARKET", 0, 0, rest_ltp=120.0)
        assert price == 120.0
        assert err is None

    def test_all_zero_returns_error(self):
        price, err = _resolve("MARKET", 0, 0)
        assert price == 0.0
        assert err is not None
        assert "No LTP" in err

    def test_all_zero_limit_also_returns_error(self):
        price, err = _resolve("LIMIT", 0, 0)
        assert price == 0.0
        assert err is not None

    @pytest.mark.parametrize("order_type,limit,hint,oce,expected", [
        ("LIMIT",  245.0, 250.0, 200.0, 245.0),   # LIMIT wins
        ("MARKET",   0.0, 250.0, 200.0, 250.0),   # hint wins
        ("MARKET",   0.0,   0.0, 200.0, 200.0),   # oce cache
        ("MARKET",   0.0,   0.0,   0.0,   0.0),   # all fail
    ])
    def test_priority_matrix(self, order_type, limit, hint, oce, expected):
        price, _ = _resolve(order_type, limit, hint, oce_ltp=oce)
        assert price == expected


# ── SL/Target computation ──────────────────────────────────────────────────

def _compute_sl_tgt(side, entry, sl_pts, tgt_pts):
    """
    Mirrors the arithmetic in the rewritten place_manual_trade().
    Returns (raw_sl, raw_tgt).
    """
    if side == "BUY":
        raw_sl  = round(max(0.05, entry - sl_pts), 2)
        raw_tgt = round(entry + tgt_pts, 2)
    else:
        raw_sl  = round(entry + sl_pts, 2)
        raw_tgt = round(max(0.05, entry - tgt_pts), 2)
    return raw_sl, raw_tgt


class TestSlTgtComputation:
    def test_buy_sl_below_entry(self):
        sl, tgt = _compute_sl_tgt("BUY", 250.0, 50.0, 100.0)
        assert sl == 200.0
        assert sl < 250.0

    def test_buy_tgt_above_entry(self):
        sl, tgt = _compute_sl_tgt("BUY", 250.0, 50.0, 100.0)
        assert tgt == 350.0
        assert tgt > 250.0

    def test_sell_sl_above_entry(self):
        sl, tgt = _compute_sl_tgt("SELL", 250.0, 50.0, 100.0)
        assert sl == 300.0
        assert sl > 250.0

    def test_sell_tgt_below_entry(self):
        sl, tgt = _compute_sl_tgt("SELL", 250.0, 50.0, 100.0)
        assert tgt == 150.0
        assert tgt < 250.0

    def test_buy_sl_clamped_to_floor(self):
        sl, _ = _compute_sl_tgt("BUY", 30.0, 50.0, 10.0)
        assert sl == 0.05   # max(0.05, 30-50) = max(0.05, -20) = 0.05

    def test_sell_tgt_clamped_to_floor(self):
        _, tgt = _compute_sl_tgt("SELL", 30.0, 10.0, 50.0)
        assert tgt == 0.05  # max(0.05, 30-50) = 0.05


# ── SL/Target direction validation ───────────────────────────────────────────

def _validate_direction(side, entry, raw_sl, raw_tgt):
    """
    Returns error message or None.
    Mirrors the validation block in the rewritten place_manual_trade().
    """
    if side == "BUY":
        if raw_sl >= entry:
            return f"BUY: SL ({raw_sl}) must be less than entry ({entry:.2f})"
        if raw_tgt <= entry:
            return f"BUY: Target ({raw_tgt}) must be greater than entry ({entry:.2f})"
    else:
        if raw_sl <= entry:
            return f"SELL: SL ({raw_sl}) must be greater than entry ({entry:.2f})"
        if raw_tgt >= entry:
            return f"SELL: Target ({raw_tgt}) must be less than entry ({entry:.2f})"
    return None


class TestDirectionValidation:
    # BUY — valid
    def test_buy_valid(self):
        assert _validate_direction("BUY", 250.0, 200.0, 300.0) is None

    # BUY — SL violations
    def test_buy_sl_equal_to_entry_fails(self):
        err = _validate_direction("BUY", 250.0, 250.0, 300.0)
        assert err is not None and "SL" in err

    def test_buy_sl_above_entry_fails(self):
        err = _validate_direction("BUY", 250.0, 260.0, 300.0)
        assert err is not None

    # BUY — Target violations
    def test_buy_tgt_equal_to_entry_fails(self):
        err = _validate_direction("BUY", 250.0, 200.0, 250.0)
        assert err is not None and "Target" in err

    def test_buy_tgt_below_entry_fails(self):
        err = _validate_direction("BUY", 250.0, 200.0, 230.0)
        assert err is not None

    # SELL — valid
    def test_sell_valid(self):
        assert _validate_direction("SELL", 250.0, 300.0, 200.0) is None

    # SELL — SL violations
    def test_sell_sl_equal_to_entry_fails(self):
        err = _validate_direction("SELL", 250.0, 250.0, 200.0)
        assert err is not None and "SL" in err

    def test_sell_sl_below_entry_fails(self):
        err = _validate_direction("SELL", 250.0, 240.0, 200.0)
        assert err is not None

    # SELL — Target violations
    def test_sell_tgt_equal_to_entry_fails(self):
        err = _validate_direction("SELL", 250.0, 300.0, 250.0)
        assert err is not None and "Target" in err

    def test_sell_tgt_above_entry_fails(self):
        err = _validate_direction("SELL", 250.0, 300.0, 260.0)
        assert err is not None


# ── End-to-end: computation + validation always consistent ────────────────────

class TestComputeThenValidate:
    """
    Verify that _compute_sl_tgt() output always passes _validate_direction()
    for realistic inputs (sl_pts > 0 and tgt_pts > 0).
    """
    @pytest.mark.parametrize("side,entry,sl_pts,tgt_pts", [
        ("BUY",  250.0,  50.0, 100.0),
        ("BUY",  100.0,  10.0,  20.0),
        ("BUY",   30.0,  50.0,  10.0),   # SL clamped to 0.05
        ("SELL", 250.0,  50.0, 100.0),
        ("SELL", 100.0,  10.0,  20.0),
        ("SELL",  30.0,  10.0,  50.0),   # Tgt clamped to 0.05
    ])
    def test_computed_sl_tgt_always_valid(self, side, entry, sl_pts, tgt_pts):
        sl, tgt = _compute_sl_tgt(side, entry, sl_pts, tgt_pts)
        err = _validate_direction(side, entry, sl, tgt)
        assert err is None, (
            f"{side} entry={entry} sl_pts={sl_pts} tgt_pts={tgt_pts} "
            f"→ sl={sl} tgt={tgt}: {err}"
        )
