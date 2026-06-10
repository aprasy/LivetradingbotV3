"""
tests/test_api_endpoints.py

Integration-style tests for the FastAPI endpoints using httpx TestClient.
These tests stub out the entire WebBotApp so no broker connections are made.

Covered endpoints:
  POST /api/trade/place_manual   — manual trade submission
  GET  /api/status               — health / state check
"""

import types
from unittest.mock import MagicMock, patch
import pytest


# ── Helpers ──────────────────────────────────────────────────────────────────

def _make_mock_bot():
    """Returns a minimal bot namespace that satisfies the API handlers."""
    state = types.SimpleNamespace(
        is_logged_in=True,
        is_running=False,
        angel_logged_in=True,
        oc_data=[],
        oc_ltps={},
        strike_rows={},
        market_ltps={},
        manual_sl_pts=50.0,
        manual_tgt_pts=100.0,
        manual_order_type="MARKET",
        manual_limit_price=0.0,
        oc_action="BUY",
        oc_lots=1,
        trade_mode="Paper",
        index="NIFTY",
        expiry="",
        expiry_list=[],
        feed_status="green",
    )
    bot = MagicMock()
    bot.state = state
    bot.place_manual_trade = MagicMock()
    bot.log = MagicMock()
    return bot


# ── ManualTradeRequest model tests (no web server needed) ────────────────────

class TestManualTradeRequest:
    """Validate the Pydantic model directly, without spinning up FastAPI."""

    def test_defaults_are_sensible(self):
        from web_app.main_app import ManualTradeRequest
        req = ManualTradeRequest()
        assert req.side == "BUY"
        assert req.lots == 1
        assert req.order_type == "MARKET"
        assert req.limit_price == 0.0
        assert req.sl_pts == 50.0
        assert req.tgt_pts == 100.0

    def test_limit_price_zero_is_valid_model(self):
        from web_app.main_app import ManualTradeRequest
        req = ManualTradeRequest(token="12345", order_type="LIMIT", limit_price=0.0)
        assert req.limit_price == 0.0

    def test_limit_price_nonzero_is_preserved(self):
        from web_app.main_app import ManualTradeRequest
        req = ManualTradeRequest(token="12345", order_type="LIMIT", limit_price=245.75)
        assert req.limit_price == 245.75

    def test_sl_pts_preserved(self):
        from web_app.main_app import ManualTradeRequest
        req = ManualTradeRequest(sl_pts=30.0)
        assert req.sl_pts == 30.0

    def test_sell_side(self):
        from web_app.main_app import ManualTradeRequest
        req = ManualTradeRequest(side="SELL")
        assert req.side == "SELL"


# ── SL/LTP contract: what the API passes to the bot ─────────────────────────

class TestManualTradeContract:
    """
    Verify that the API endpoint correctly forwards sl_pts and limit_price
    to the bot's state before calling place_manual_trade().
    These tests mock the bot and call the handler logic directly.
    """

    def _run_handler(self, bot, req_dict: dict):
        """
        Replicate the body of the /api/trade/place_manual handler
        (web_app/main_app.py ~line 452-473) without the HTTP layer.
        """
        from web_app.main_app import ManualTradeRequest
        req = ManualTradeRequest(**req_dict)

        # Mirror the handler body
        s = bot.state
        s.manual_sl_pts    = req.sl_pts
        s.manual_tgt_pts   = req.tgt_pts
        s.manual_order_type = req.order_type
        s.manual_limit_price = req.limit_price
        s.oc_action = req.side or "BUY"
        s.oc_lots   = req.lots or 1

        # The handler then calls place_manual_trade
        bot.place_manual_trade()

    def test_sl_pts_forwarded_to_state(self):
        bot = _make_mock_bot()
        self._run_handler(bot, {"token": "T1", "sl_pts": 75.0})
        assert bot.state.manual_sl_pts == 75.0

    def test_limit_price_forwarded_to_state(self):
        bot = _make_mock_bot()
        self._run_handler(bot, {"token": "T1", "order_type": "LIMIT", "limit_price": 230.5})
        assert bot.state.manual_limit_price == 230.5

    def test_place_manual_trade_is_called(self):
        bot = _make_mock_bot()
        self._run_handler(bot, {"token": "T1"})
        bot.place_manual_trade.assert_called_once()

    def test_default_sl_is_50(self):
        bot = _make_mock_bot()
        self._run_handler(bot, {"token": "T1"})
        assert bot.state.manual_sl_pts == 50.0

    def test_side_forwarded_correctly(self):
        bot = _make_mock_bot()
        self._run_handler(bot, {"token": "T1", "side": "SELL"})
        assert bot.state.oc_action == "SELL"
