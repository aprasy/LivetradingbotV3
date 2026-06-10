"""
tests/conftest.py — Shared pytest fixtures for LiveBotV2 tests.

All fixtures use MagicMock / SimpleNamespace so that tests run without
broker credentials or live network connections.
"""

import threading
import types
from unittest.mock import MagicMock, patch
import pytest


# ── Minimal AppState stand-in ────────────────────────────────────────────────

@pytest.fixture
def mock_state():
    """Minimal AppState-like namespace used by unit tests."""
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
    )
    return state


# ── Mock WebSocket manager ───────────────────────────────────────────────────

@pytest.fixture
def mock_ws():
    """A MagicMock WSManager whose broadcast_sync records calls."""
    ws = MagicMock()
    ws.broadcast_sync = MagicMock()
    return ws


# ── Minimal bot stand-in ─────────────────────────────────────────────────────

@pytest.fixture
def mock_bot(mock_state, mock_ws):
    """
    Lightweight namespace that mimics just enough of WebBotApp for unit tests.
    Broker calls (smart, oce, dhan) are all MagicMock stubs.
    """
    bot = types.SimpleNamespace(
        state=mock_state,
        ws=mock_ws,
        lock=threading.Lock(),
        smart=MagicMock(),
        oce=None,
        oc_data=[],
        oc_ltps={},
        strike_state={},
        is_logged_in=True,
        is_running=False,
        market_ws_running=False,
        market_token_map={},
        _spot_ltp_cache={},
        market_ltp_labels={},
    )
    # Wire is_logged_in / is_running to state so tests can flip them in one place
    bot.is_logged_in = mock_state.is_logged_in
    bot.is_running   = mock_state.is_running
    return bot
