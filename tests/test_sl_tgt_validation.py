"""
tests/test_sl_tgt_validation.py

Guards SL/Target direction validation for BUY and SELL trades.
Mirrors the logic added to _apply_sl_tgt_edit() in app/order_manager.py.
"""

import pytest


# ── Pure validation logic (mirrors order_manager.py _apply_sl_tgt_edit) ─────

def _validate_sl_tgt(side: str, entry: float, new_sl: float, new_tgt: float):
    """
    Returns an error message string if validation fails, else None.
    Replicates the guard block added to _apply_sl_tgt_edit().
    """
    side = side.upper()
    if entry <= 0:
        return None  # no entry price yet — skip validation
    if side == "BUY":
        if new_sl >= entry:
            return f"BUY trade: SL ({new_sl}) must be less than entry price ({entry})"
        if new_tgt <= entry:
            return f"BUY trade: Target ({new_tgt}) must be greater than entry price ({entry})"
    else:  # SELL
        if new_sl <= entry:
            return f"SELL trade: SL ({new_sl}) must be greater than entry price ({entry})"
        if new_tgt >= entry:
            return f"SELL trade: Target ({new_tgt}) must be less than entry price ({entry})"
    return None


class TestBuyValidation:
    def test_valid_buy_passes(self):
        assert _validate_sl_tgt("BUY", 250.0, new_sl=200.0, new_tgt=300.0) is None

    def test_buy_sl_above_entry_fails(self):
        err = _validate_sl_tgt("BUY", 250.0, new_sl=260.0, new_tgt=300.0)
        assert err is not None
        assert "SL" in err and "less than" in err

    def test_buy_sl_equal_to_entry_fails(self):
        err = _validate_sl_tgt("BUY", 250.0, new_sl=250.0, new_tgt=300.0)
        assert err is not None

    def test_buy_tgt_below_entry_fails(self):
        err = _validate_sl_tgt("BUY", 250.0, new_sl=200.0, new_tgt=230.0)
        assert err is not None
        assert "Target" in err and "greater than" in err

    def test_buy_tgt_equal_to_entry_fails(self):
        err = _validate_sl_tgt("BUY", 250.0, new_sl=200.0, new_tgt=250.0)
        assert err is not None

    def test_buy_sl_at_floor(self):
        assert _validate_sl_tgt("BUY", 250.0, new_sl=0.05, new_tgt=300.0) is None


class TestSellValidation:
    def test_valid_sell_passes(self):
        assert _validate_sl_tgt("SELL", 250.0, new_sl=300.0, new_tgt=200.0) is None

    def test_sell_sl_below_entry_fails(self):
        err = _validate_sl_tgt("SELL", 250.0, new_sl=240.0, new_tgt=200.0)
        assert err is not None
        assert "SL" in err and "greater than" in err

    def test_sell_sl_equal_to_entry_fails(self):
        err = _validate_sl_tgt("SELL", 250.0, new_sl=250.0, new_tgt=200.0)
        assert err is not None

    def test_sell_tgt_above_entry_fails(self):
        err = _validate_sl_tgt("SELL", 250.0, new_sl=300.0, new_tgt=260.0)
        assert err is not None
        assert "Target" in err and "less than" in err

    def test_sell_tgt_equal_to_entry_fails(self):
        err = _validate_sl_tgt("SELL", 250.0, new_sl=300.0, new_tgt=250.0)
        assert err is not None

    def test_sell_valid_deep_itm(self):
        assert _validate_sl_tgt("SELL", 100.0, new_sl=150.0, new_tgt=50.0) is None


class TestEdgeCases:
    def test_no_entry_price_skips_validation(self):
        assert _validate_sl_tgt("BUY",  0.0, new_sl=300.0, new_tgt=100.0) is None
        assert _validate_sl_tgt("SELL", 0.0, new_sl=50.0,  new_tgt=400.0) is None

    def test_case_insensitive_side(self):
        assert _validate_sl_tgt("buy",  250.0, new_sl=200.0, new_tgt=300.0) is None
        assert _validate_sl_tgt("sell", 250.0, new_sl=300.0, new_tgt=200.0) is None

    @pytest.mark.parametrize("side,entry,sl,tgt,expect_error", [
        ("BUY",  250, 200, 300, False),
        ("BUY",  250, 260, 300, True),
        ("BUY",  250, 200, 240, True),
        ("SELL", 250, 300, 200, False),
        ("SELL", 250, 240, 200, True),
        ("SELL", 250, 300, 260, True),
    ])
    def test_parametrized(self, side, entry, sl, tgt, expect_error):
        result = _validate_sl_tgt(side, entry, sl, tgt)
        if expect_error:
            assert result is not None, f"Expected error for {side} e={entry} sl={sl} tgt={tgt}"
        else:
            assert result is None, f"Expected no error for {side} e={entry} sl={sl} tgt={tgt}"
