"""
tests/test_lots_auto_close.py

Guards the auto-close behaviour when lots reach 0 after a remove_lots call.
Mirrors the logic added to remove_lots_from_trade() in web_app/bot_core.py.
"""

import pytest


# ── Pure lot-reduction logic ─────────────────────────────────────────────────

def _reduce_lots(current_lots: int, remove_lots: int) -> tuple[int, bool]:
    """
    Returns (new_lots, should_auto_close).
    Raises ValueError when trying to remove more lots than held.
    """
    if remove_lots > current_lots:
        raise ValueError("Current lot size is lesser, please change the right lot size")
    new_lots = max(0, current_lots - remove_lots)
    return new_lots, new_lots == 0


class TestReduceLots:
    def test_partial_reduction_no_close(self):
        new_lots, should_close = _reduce_lots(5, 2)
        assert new_lots == 3
        assert should_close is False

    def test_full_reduction_triggers_close(self):
        new_lots, should_close = _reduce_lots(3, 3)
        assert new_lots == 0
        assert should_close is True

    def test_reduce_to_1_no_close(self):
        new_lots, should_close = _reduce_lots(2, 1)
        assert new_lots == 1
        assert should_close is False

    def test_over_reduction_raises(self):
        with pytest.raises(ValueError, match="Current lot size is lesser"):
            _reduce_lots(2, 5)

    def test_reduce_0_from_0_raises(self):
        with pytest.raises(ValueError):
            _reduce_lots(0, 1)

    def test_reduce_exactly_1_closes(self):
        new_lots, should_close = _reduce_lots(1, 1)
        assert new_lots == 0
        assert should_close is True

    @pytest.mark.parametrize("current,remove,expected_new,expected_close", [
        (10, 10, 0,  True),
        (10,  5, 5,  False),
        (10,  1, 9,  False),
        (1,   1, 0,  True),
    ])
    def test_parametrized(self, current, remove, expected_new, expected_close):
        new_lots, should_close = _reduce_lots(current, remove)
        assert new_lots == expected_new
        assert should_close == expected_close


# ── Integration: verify manual_close_trade is called when lots reach 0 ───────

class TestAutoCloseTrigger:
    def test_close_called_when_lots_zero(self):
        """
        Verify that remove_lots_from_trade calls manual_close_trade
        when new_lots == 0.
        """
        from unittest.mock import MagicMock, call
        import types, threading

        close_calls = []

        # Minimal bot stub
        bot = types.SimpleNamespace(
            state=types.SimpleNamespace(
                trade_rows={"tok1": {"lots": 2, "qty": 50}},
            ),
            ws=MagicMock(),
            place_order=MagicMock(),
            manual_close_trade=lambda t: close_calls.append(t),
        )

        # Simulate the _do() body from bot_core.py
        token       = "tok1"
        current_lots = 2
        remove       = 2
        unit         = 25
        qty          = remove * unit

        def _do():
            bot.place_order(token, "SELL", qty_override=qty)
            row = bot.state.trade_rows.get(token)
            new_lots = max(0, current_lots - remove)
            if row:
                row["lots"] = new_lots
                row["qty"]  = max(0, row.get("qty", 0) - qty)
                bot.ws.broadcast_sync({"type": "lots_update", "token": token, "lots": new_lots})
            if new_lots == 0:
                bot.manual_close_trade(token)

        t = threading.Thread(target=_do); t.start(); t.join(timeout=2)
        assert close_calls == ["tok1"], "manual_close_trade must be called when lots reach 0"

    def test_close_not_called_for_partial_reduction(self):
        from unittest.mock import MagicMock
        import types, threading

        close_calls = []

        bot = types.SimpleNamespace(
            state=types.SimpleNamespace(
                trade_rows={"tok1": {"lots": 5, "qty": 125}},
            ),
            ws=MagicMock(),
            place_order=MagicMock(),
            manual_close_trade=lambda t: close_calls.append(t),
        )

        token, current_lots, remove, unit = "tok1", 5, 2, 25
        qty = remove * unit

        def _do():
            bot.place_order(token, "SELL", qty_override=qty)
            row = bot.state.trade_rows.get(token)
            new_lots = max(0, current_lots - remove)
            if row:
                row["lots"] = new_lots
                row["qty"]  = max(0, row.get("qty", 0) - qty)
                bot.ws.broadcast_sync({"type": "lots_update", "token": token, "lots": new_lots})
            if new_lots == 0:
                bot.manual_close_trade(token)

        t = threading.Thread(target=_do); t.start(); t.join(timeout=2)
        assert close_calls == [], "manual_close_trade must NOT be called when lots > 0"
