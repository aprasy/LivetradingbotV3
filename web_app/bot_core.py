"""
web_app/bot_core.py — WebBotApp: web-compatible trading bot.

Key design principles (rewrite):
- AppState is the single source of truth. Only WebBotApp methods write to state;
  main_app.py never touches bot.state directly.
- Proxy vars (_StrProxy etc.) are created lazily via __getattr__ so mixin code
  calling self.index_var.get() still works unchanged.
- Every user-facing operation is a do_*() method that atomically sets state then
  spawns a thread — no race window between state-set and thread start.
- Shared mutable dicts (strike_state, trade_rows, running_positions) are always
  mutated through self.lock.
"""

import threading
import time
import os
import datetime as dt

from web_app.state import AppState
from web_app.ws_manager import manager as _ws_manager


# ─────────────────────────────────────────────────────────────────────────────
# Session-scoped WS bridge
# ─────────────────────────────────────────────────────────────────────────────

class _SessionWSBridge:
    def __init__(self, mgr, session_id: str):
        self._mgr = mgr
        self._sid = session_id

    def broadcast_sync(self, data: dict):
        self._mgr.broadcast_sync_to_session(self._sid, data)


# ─────────────────────────────────────────────────────────────────────────────
# Proxy classes (kept for mixin compatibility — created lazily, not eagerly)
# ─────────────────────────────────────────────────────────────────────────────

class _IntProxy:
    def __init__(self, state, attr):
        self._s = state; self._a = attr
    def get(self): return getattr(self._s, self._a, 0)
    def set(self, v): setattr(self._s, self._a, int(v))

class _StrProxy:
    def __init__(self, state, attr):
        self._s = state; self._a = attr
    def get(self): return getattr(self._s, self._a, "")
    def set(self, v): setattr(self._s, self._a, str(v))

class _BoolProxy:
    def __init__(self, state, attr):
        self._s = state; self._a = attr
    def get(self): return bool(getattr(self._s, self._a, False))
    def set(self, v): setattr(self._s, self._a, bool(v))

class _FloatProxy:
    def __init__(self, state, attr):
        self._s = state; self._a = attr
    def get(self): return float(getattr(self._s, self._a, 0.0))
    def set(self, v): setattr(self._s, self._a, float(v))

class StateAccessor:
    """Mimics PlaceholderEntry.get_value()/.get() for numeric_entries dict."""
    def __init__(self, state, attr):
        self._state = state; self._attr = attr
    def get_value(self):
        v = getattr(self._state, self._attr, "")
        return v if v != "" else None
    def get(self): return getattr(self._state, self._attr, "")
    def set(self, v): setattr(self._state, self._attr, str(v) if v is not None else "")


# ─────────────────────────────────────────────────────────────────────────────
# Lazy-proxy lookup tables  (var_name → state attribute name)
# ─────────────────────────────────────────────────────────────────────────────

_STR_VARS = {
    "index_var":           "index",
    "expiry_var":          "expiry",
    "trade_mode_var":      "trade_mode",
    "entry_mode_var":      "entry_mode",
    "trade_exec_mode_var": "trade_exec_mode",
    "live_interval_var":   "live_interval",
    "spot_detect_mode_var":"spot_detect_mode",
    "spot_candle_tf_var":  "spot_candle_tf",
    "pdh_pdl_target_var":  "pdh_pdl_target",
    "oc_action_var":       "oc_action",
    "strike_mode_var":     "strike_mode",
    "candle_sl_mode_var":  "candle_sl_mode",
    "sl_candle_tf_var":    "sl_candle_tf",
    "sl_ohlc_field_var":   "sl_ohlc_field",
    "target_ohlc_field_var":"target_ohlc_field",
    "gexp_method_var":     "gexp_method",
    "manual_order_type_var":"manual_order_type",
    "login_broker_var":    "login_broker",
    "data_feed_broker_var":"data_feed_broker",
    "oc_feed_var":         "oc_feed",
    "rule_logic_var":      "rule_logic",
    "status_var":          "status",
}

_INT_VARS = {
    "ema_period_var":    "ema_period",
    "ema_fast_var":      "ema_fast",
    "ema_slow_var":      "ema_slow",
    "lots_var":          "lots",
    "oc_lots_var":       "oc_lots",
    "swing_lookback_var":"swing_lookback",
    "pinbar_lookback_var":"pinbar_lookback",
    "custom_range_from_var":"custom_range_from",
    "custom_range_to_var":  "custom_range_to",
    "active_strategy_idx":  "active_strategy_idx",
}

_BOOL_VARS = {
    "use_strongest_strike_var":"use_strongest_strike",
    "enable_tsl_var":          "enable_tsl",
    "gexp_override_var":       "gexp_override",
    "custom_range_ce_var":     "custom_range_ce",
    "custom_range_pe_var":     "custom_range_pe",
    "angel_enabled":           "angel_enabled",
    "kotak_enabled":           "kotak_enabled",
    "dhan_enabled":            "dhan_enabled",
    "pinbar_auto_atm_var":     "pinbar_auto_atm",
}

_FLOAT_VARS = {
    "pdh_value_var":        "pdh_value",
    "pdl_value_var":        "pdl_value",
    "sl_pct_entry_var":     "sl_pct_entry",
    "target_pct_entry_var": "target_pct_entry",
    "enable_tsl_var":       "enable_tsl",   # bool treated as float in some mixins
    "tsl_step_var":         "tsl_step",
    "gexp_sl_pct_var":      "gexp_sl_pct",
    "gexp_rr_var":          "gexp_rr",
    "gexp_tsl_step_var":    "gexp_tsl_step",
    "manual_limit_price_var":"manual_limit_price",
    "manual_sl_pts_var":    "manual_sl_pts",
    "manual_tgt_pts_var":   "manual_tgt_pts",
    "pinbar_rr_var":        "pinbar_rr",
}


# ─────────────────────────────────────────────────────────────────────────────
# Stub classes for tkinter widget compatibility
# ─────────────────────────────────────────────────────────────────────────────

class MockRoot:
    def after(self, delay, fn=None, *args):
        if callable(fn):
            try: fn(*args)
            except Exception as e: print(f"[MockRoot.after] error: {e}")
    def winfo_screenheight(self): return 1080
    def winfo_screenwidth(self):  return 1920

class _MockLabel:
    def __init__(self, text="--"): self._text = text
    def cget(self, key): return self._text if key == "text" else ""
    def config(self, **kw):
        if "text" in kw: self._text = str(kw["text"])

class _NoOpFrame:
    def winfo_children(self): return []
    def grid_columnconfigure(self, *a, **kw): pass
    def update_idletasks(self): pass

class _NoOpCanvas:
    def update_idletasks(self): pass
    def configure(self, **kw): pass
    def bbox(self, *a): return (0, 0, 0, 0)
    def yview_moveto(self, frac): pass

class _FakeProgressBar:
    def __init__(self): self.maximum = 100; self.value = 0
    def __setitem__(self, k, v):
        if k == "maximum": self.maximum = v
    def config(self, **kw):
        if "value" in kw: self.value = kw["value"]

class _FakeProgress:
    def start(self): pass
    def stop(self):  pass


# ─────────────────────────────────────────────────────────────────────────────
# Mixin imports
# ─────────────────────────────────────────────────────────────────────────────

from app.login import LoginMixin
from app.option_chain import OptionChainMixin
from app.signal_filters import SignalFilterMixin
from app.order_manager import OrderManagerMixin
from app.bot_lifecycle import BotLifecycleMixin


# ─────────────────────────────────────────────────────────────────────────────
# WebBotApp
# ─────────────────────────────────────────────────────────────────────────────

class WebBotApp(
    LoginMixin,
    OptionChainMixin,
    SignalFilterMixin,
    OrderManagerMixin,
    BotLifecycleMixin,
):
    """
    Web-compatible application class.

    State ownership rule: only methods on this class (or the mixins it
    inherits) write to self.state.  main_app.py calls do_*() wrappers and
    never touches bot.state directly.
    """

    def __init__(self, session_id: str = "default"):
        self.session_id = session_id
        self.state = AppState()
        self.ws    = _SessionWSBridge(_ws_manager, session_id)
        self.root  = MockRoot()
        self.lock  = threading.Lock()

        os.makedirs(self.state.output_folder, exist_ok=True)

        # output_folder proxy (bot_lifecycle uses .get())
        self.output_folder = _StrProxy(self.state, "output_folder")

        # numeric_entries dict (used by many mixins)
        self.numeric_entries = {
            "Entry Price":   StateAccessor(self.state, "entry_price"),
            "Tolerance":     StateAccessor(self.state, "tolerance"),
            "SL Points":     StateAccessor(self.state, "sl_points"),
            "Target Points": StateAccessor(self.state, "target_points"),
        }
        self.spot_entry = StateAccessor(self.state, "spot_time")

        # Indicator labels
        self.login_indicator  = _MockLabel("●")
        self.master_indicator = _MockLabel("●")
        self.start_indicator  = _MockLabel("●")
        self.feed_indicator   = _MockLabel("●")

        self.market_ltp_labels = {
            "NIFTY": _MockLabel("--"), "BANKNIFTY": _MockLabel("--"),
            "SENSEX": _MockLabel("--"), "CRUDEOIL": _MockLabel("--"),
        }
        self.market_change_labels = {}
        self.strike_ltp_labels    = {}

        # No-op widget stubs
        self.oc_row_frames  = {}
        self.oc_ltp_labels  = {}
        self.oc_inner       = _NoOpFrame()
        self.oc_canvas      = _NoOpCanvas()
        self.strike_rows_frame = _NoOpFrame()
        self.strike_canvas     = _NoOpCanvas()
        self.trade_inner       = _NoOpFrame()
        self.oc_sel_label      = _MockLabel("")

        # Misc stubs
        self.ltp_font            = ("Segoe UI", 9)
        self.strike_row_lots_vars = {}
        self._lbl_pending        = {}
        self._pnl_pending        = {}
        self.progress            = _FakeProgress()
        self.last_tick_time      = time.time()

        # Manual trade override slots (read by some mixin paths)
        self._manual_sl_override  = None
        self._manual_tgt_override = None
        self._manual_order_type   = None
        self._manual_limit_price  = None

    # ─────────────────────────────────────────────────────────────────────────
    # Lazy proxy creation — mixin code calls self.xxx_var.get()/.set()
    # ─────────────────────────────────────────────────────────────────────────

    def __getattr__(self, name):
        # Avoid recursion during __init__ (state not yet set)
        state = object.__getattribute__(self, '__dict__').get('state')
        if state is None:
            raise AttributeError(name)
        if name in _STR_VARS:
            proxy = _StrProxy(state, _STR_VARS[name])
            object.__setattr__(self, name, proxy)
            return proxy
        if name in _INT_VARS:
            proxy = _IntProxy(state, _INT_VARS[name])
            object.__setattr__(self, name, proxy)
            return proxy
        if name in _BOOL_VARS:
            proxy = _BoolProxy(state, _BOOL_VARS[name])
            object.__setattr__(self, name, proxy)
            return proxy
        if name in _FLOAT_VARS:
            proxy = _FloatProxy(state, _FLOAT_VARS[name])
            object.__setattr__(self, name, proxy)
            return proxy
        raise AttributeError(f"'{type(self).__name__}' has no attribute '{name}'")

    # ─────────────────────────────────────────────────────────────────────────
    # Properties delegating to self.state (mixins write directly to self.xxx)
    # ─────────────────────────────────────────────────────────────────────────

    @property
    def smart(self): return self.state.smart
    @smart.setter
    def smart(self, v): self.state.smart = v

    @property
    def jwt_token(self): return self.state.jwt_token
    @jwt_token.setter
    def jwt_token(self, v): self.state.jwt_token = v

    @property
    def feed_token(self): return self.state.feed_token
    @feed_token.setter
    def feed_token(self, v): self.state.feed_token = v

    @property
    def client_code(self): return self.state.client_code
    @client_code.setter
    def client_code(self, v): self.state.client_code = v

    @property
    def kotak(self): return self.state.kotak
    @kotak.setter
    def kotak(self, v): self.state.kotak = v

    @property
    def dhan(self): return self.state.dhan
    @dhan.setter
    def dhan(self, v): self.state.dhan = v

    @property
    def dhan_context(self): return self.state.dhan_context
    @dhan_context.setter
    def dhan_context(self, v): self.state.dhan_context = v

    @property
    def angel_logged_in(self): return self.state.angel_logged_in
    @angel_logged_in.setter
    def angel_logged_in(self, v): self.state.angel_logged_in = v

    @property
    def kotak_logged_in(self): return self.state.kotak_logged_in
    @kotak_logged_in.setter
    def kotak_logged_in(self, v): self.state.kotak_logged_in = v

    @property
    def dhan_logged_in(self): return self.state.dhan_logged_in
    @dhan_logged_in.setter
    def dhan_logged_in(self, v): self.state.dhan_logged_in = v

    @property
    def is_logged_in(self): return self.state.is_logged_in
    @is_logged_in.setter
    def is_logged_in(self, v): self.state.is_logged_in = v

    @property
    def is_running(self): return self.state.is_running
    @is_running.setter
    def is_running(self, v): self.state.is_running = v

    @property
    def _angel_sub_sessions(self): return self.state._angel_sub_sessions
    @_angel_sub_sessions.setter
    def _angel_sub_sessions(self, v): self.state._angel_sub_sessions = v

    @property
    def _kotak_sub_sessions(self): return self.state._kotak_sub_sessions
    @_kotak_sub_sessions.setter
    def _kotak_sub_sessions(self, v): self.state._kotak_sub_sessions = v

    @property
    def _dhan_sub_sessions(self): return self.state._dhan_sub_sessions
    @_dhan_sub_sessions.setter
    def _dhan_sub_sessions(self, v): self.state._dhan_sub_sessions = v

    @property
    def instrument_master(self): return self.state.instrument_master
    @instrument_master.setter
    def instrument_master(self, v): self.state.instrument_master = v

    @property
    def selected_strikes(self): return self.state.selected_strikes
    @selected_strikes.setter
    def selected_strikes(self, v): self.state.selected_strikes = v

    @property
    def strike_state(self): return self.state.strike_state
    @strike_state.setter
    def strike_state(self, v): self.state.strike_state = v

    @property
    def oc_data(self): return self.state.oc_data
    @oc_data.setter
    def oc_data(self, v): self.state.oc_data = v

    @property
    def oc_selected_token(self): return self.state.oc_selected_token
    @oc_selected_token.setter
    def oc_selected_token(self, v): self.state.oc_selected_token = v

    @property
    def oc_selected_type(self): return self.state.oc_selected_type
    @oc_selected_type.setter
    def oc_selected_type(self, v): self.state.oc_selected_type = v

    @property
    def oc_selected_strike(self): return self.state.oc_selected_strike
    @oc_selected_strike.setter
    def oc_selected_strike(self, v): self.state.oc_selected_strike = v

    @property
    def trade_log(self): return self.state.trade_log
    @trade_log.setter
    def trade_log(self, v): self.state.trade_log = v

    @property
    def running_positions(self): return self.state.running_positions
    @running_positions.setter
    def running_positions(self, v): self.state.running_positions = v

    @property
    def completed_trades(self): return self.state.completed_trades
    @completed_trades.setter
    def completed_trades(self, v): self.state.completed_trades = v

    @property
    def cumulative_pnl(self): return self.state.cumulative_pnl
    @cumulative_pnl.setter
    def cumulative_pnl(self, v): self.state.cumulative_pnl = v

    @property
    def trade_rows(self): return self.state.trade_rows
    @trade_rows.setter
    def trade_rows(self, v): self.state.trade_rows = v

    @property
    def last_adaptive_atm(self): return self.state.last_adaptive_atm
    @last_adaptive_atm.setter
    def last_adaptive_atm(self, v): self.state.last_adaptive_atm = v

    @property
    def adaptive_threshold(self): return self.state.adaptive_threshold
    @adaptive_threshold.setter
    def adaptive_threshold(self, v): self.state.adaptive_threshold = v

    @property
    def order_registry(self): return self.state.order_registry
    @order_registry.setter
    def order_registry(self, v): self.state.order_registry = v

    @property
    def oce(self): return self.state.oce
    @oce.setter
    def oce(self, v): self.state.oce = v

    @property
    def ce(self): return self.state.ce
    @ce.setter
    def ce(self, v): self.state.ce = v

    @property
    def tee(self): return self.state.tee
    @tee.setter
    def tee(self, v): self.state.tee = v

    @property
    def _oc_engine(self): return self.state._oc_engine
    @_oc_engine.setter
    def _oc_engine(self, v): self.state._oc_engine = v

    @property
    def _broker_pipelines(self): return self.state._broker_pipelines
    @_broker_pipelines.setter
    def _broker_pipelines(self, v): self.state._broker_pipelines = v

    @property
    def angel_position_state(self): return self.state.angel_position_state
    @angel_position_state.setter
    def angel_position_state(self, v): self.state.angel_position_state = v

    @property
    def kotak_position_state(self): return self.state.kotak_position_state
    @kotak_position_state.setter
    def kotak_position_state(self, v): self.state.kotak_position_state = v

    @property
    def dhan_position_state(self): return self.state.dhan_position_state
    @dhan_position_state.setter
    def dhan_position_state(self, v): self.state.dhan_position_state = v

    @property
    def _dhan_token_cache(self): return self.state._dhan_token_cache
    @_dhan_token_cache.setter
    def _dhan_token_cache(self, v): self.state._dhan_token_cache = v

    @property
    def _dhan_scrip_master_path(self): return self.state._dhan_scrip_master_path
    @_dhan_scrip_master_path.setter
    def _dhan_scrip_master_path(self, v): self.state._dhan_scrip_master_path = v

    @property
    def rule_conditions(self): return self.state.rule_conditions
    @rule_conditions.setter
    def rule_conditions(self, v): self.state.rule_conditions = v

    @property
    def _pinbar_candle_a(self): return self.state._pinbar_candle_a
    @_pinbar_candle_a.setter
    def _pinbar_candle_a(self, v): self.state._pinbar_candle_a = v

    @property
    def _pinbar_b_confirmed(self): return self.state._pinbar_b_confirmed
    @_pinbar_b_confirmed.setter
    def _pinbar_b_confirmed(self, v): self.state._pinbar_b_confirmed = v

    @property
    def _spot_ltp_cache(self): return self.state._spot_ltp_cache
    @_spot_ltp_cache.setter
    def _spot_ltp_cache(self, v): self.state._spot_ltp_cache = v

    @property
    def _spot_15min_df(self): return self.state._spot_15min_df
    @_spot_15min_df.setter
    def _spot_15min_df(self, v): self.state._spot_15min_df = v

    @property
    def strategies(self): return self.state.strategies
    @strategies.setter
    def strategies(self, v): self.state.strategies = v

    @property
    def sws_market(self): return self.state.sws_market
    @sws_market.setter
    def sws_market(self, v): self.state.sws_market = v

    @property
    def market_ws_running(self): return self.state.market_ws_running
    @market_ws_running.setter
    def market_ws_running(self, v): self.state.market_ws_running = v

    @property
    def market_token_map(self): return self.state.market_token_map
    @market_token_map.setter
    def market_token_map(self, v): self.state.market_token_map = v

    @property
    def selected_feed(self): return self.state.selected_feed
    @selected_feed.setter
    def selected_feed(self, v): self.state.selected_feed = v

    @property
    def active_feed_engine(self): return self.state.active_feed_engine
    @active_feed_engine.setter
    def active_feed_engine(self, v): self.state.active_feed_engine = v

    @property
    def _dhan_scrip_cache(self): return self.state._dhan_scrip_cache
    @_dhan_scrip_cache.setter
    def _dhan_scrip_cache(self, v): self.state._dhan_scrip_cache = v

    @property
    def _dhan_scrip_loaded(self): return self.state._dhan_scrip_loaded
    @_dhan_scrip_loaded.setter
    def _dhan_scrip_loaded(self, v): self.state._dhan_scrip_loaded = v

    @property
    def _kotak_scrip_cache(self): return self.state._kotak_scrip_cache
    @_kotak_scrip_cache.setter
    def _kotak_scrip_cache(self, v): self.state._kotak_scrip_cache = v

    @property
    def oc_ltps(self): return self.state.oc_ltps
    @oc_ltps.setter
    def oc_ltps(self, v): self.state.oc_ltps = v

    @property
    def strike_row_lots(self): return self.state.strike_row_lots
    @strike_row_lots.setter
    def strike_row_lots(self, v): self.state.strike_row_lots = v

    @property
    def market_ltps(self): return self.state.market_ltps
    @market_ltps.setter
    def market_ltps(self, v): self.state.market_ltps = v

    # ─────────────────────────────────────────────────────────────────────────
    # Tkinter GUI stubs (no-ops)
    # ─────────────────────────────────────────────────────────────────────────

    def update_gap_controls(self): pass

    def _get_rule_conditions(self):
        return self.state.rule_conditions

    # ─────────────────────────────────────────────────────────────────────────
    # Broadcast helpers
    # ─────────────────────────────────────────────────────────────────────────

    def log(self, msg: str):
        self.state._log_pending.append(f"{msg}\n")
        if len(self.state._log_pending) > 500:
            self.state._log_pending = self.state._log_pending[-400:]
        self.ws.broadcast_sync({"type": "log", "message": msg})

    def _broadcast_state(self):
        self.ws.broadcast_sync({"type": "full_state", "state": self._state_snapshot()})

    def _broadcast_log(self, msg: str):
        self.ws.broadcast_sync({"type": "log", "message": msg})

    def _broadcast_ltp_update(self, token: str, ltp: float, source: str = ""):
        self.ws.broadcast_sync({"type": "oc_ltp", "token": token, "ltp": ltp})

    def _strike_ltp_msg(self, token: str, ltp: float) -> dict:
        """Build strike_ltp_update message, including live P&L when a trade is open."""
        msg = {"type": "strike_ltp_update", "token": token, "ltp": round(ltp, 2)}
        st = self.strike_state.get(token)
        if st and st.get("trade_open"):
            row      = self.trade_rows.get(token, {})
            pos      = self.running_positions.get(token, {})
            # trade_rows always carries the correct side/qty for web-opened trades —
            # running_positions is only populated for the legacy tkinter engine flow.
            side     = (row.get("side") or pos.get("side") or "BUY").upper()
            entry    = row.get("entry_price") or pos.get("EntryPrice") or st.get("entry_price")
            lot_size = row.get("qty") or st.get("lot_size", 1)
            if entry:
                pnl = (round((entry - ltp) * lot_size, 2)
                       if side == "SELL"
                       else round((ltp - entry) * lot_size, 2))
                msg["pnl"] = pnl
                # Persist into trade_rows so reconnecting clients see latest values
                if row:
                    row["pnl"] = pnl
                    row["ltp"] = ltp
        return msg

    def _broadcast_trade_update(self):
        self.ws.broadcast_sync({
            "type": "trade_update",
            "positions": {t: _safe_pos(p) for t, p in self.running_positions.items()},
            "pnl": self.cumulative_pnl,
        })

    def _broadcast_market_ltp(self, sym: str, ltp: float, chg: float, pct: float):
        self.ws.broadcast_sync({"type": "market_ltp",
                                 "sym": sym, "ltp": ltp, "chg": chg, "pct": pct})

    def _refresh_broker_indicators(self):
        self.ws.broadcast_sync({
            "type": "broker_status",
            "angel": self.angel_logged_in,
            "kotak": self.kotak_logged_in,
            "dhan":  self.dhan_logged_in,
            "any":   self.is_logged_in,
        })

    def _state_snapshot(self):
        s = self.state
        return {
            "angel_logged_in":    s.angel_logged_in,
            "kotak_logged_in":    s.kotak_logged_in,
            "dhan_logged_in":     s.dhan_logged_in,
            "is_logged_in":       s.is_logged_in,
            "is_running":         s.is_running,
            "status":             s.status,
            "index":              s.index,
            "expiry":             s.expiry,
            "expiry_list":        s.expiry_list,
            "trade_mode":         s.trade_mode,
            "entry_mode":         s.entry_mode,
            "trade_exec_mode":    s.trade_exec_mode,
            "live_interval":      s.live_interval,
            "spot_detect_mode":   s.spot_detect_mode,
            "spot_time":          s.spot_time,
            "entry_price":        s.entry_price,
            "tolerance":          s.tolerance,
            "sl_points":          s.sl_points,
            "target_points":      s.target_points,
            "lots":               s.lots,
            "strike_mode":        s.strike_mode,
            "enable_tsl":         s.enable_tsl,
            "tsl_step":           s.tsl_step,
            "gexp_override":      s.gexp_override,
            "output_folder":      s.output_folder,
            "oc_data":            s.oc_data,
            "oc_ltps":            s.oc_ltps,
            "oc_selected_token":  s.oc_selected_token,
            "oc_selected_type":   s.oc_selected_type,
            "oc_selected_strike": s.oc_selected_strike,
            "market_ltps":        s.market_ltps,
            "strike_rows":        _safe_dict(s.strike_rows),
            "trade_rows":         _safe_dict(s.trade_rows),
            "running_positions":  {t: _safe_pos(p) for t, p in s.running_positions.items()},
            "cumulative_pnl":     s.cumulative_pnl,
            "completed_trades":   s.completed_trades[-50:],
            "strategies":         s.strategies,
            "data_feed_broker":   s.data_feed_broker,
            "selected_feed":      s.selected_feed,
            "feed_status":        s.feed_status,
            "master_loaded":      s.master_loaded,
            "logs":               s._log_pending[-200:],
        }

    # ─────────────────────────────────────────────────────────────────────────
    # Thread-safe trade dict helpers
    # ─────────────────────────────────────────────────────────────────────────

    def _set_trade_row(self, token: str, data: dict):
        with self.lock:
            self.state.trade_rows[token] = data

    def _update_trade_row(self, token: str, **fields):
        with self.lock:
            if token in self.state.trade_rows:
                self.state.trade_rows[token].update(fields)

    def _del_trade_row(self, token: str):
        with self.lock:
            self.state.trade_rows.pop(token, None)
            self.state.running_positions.pop(token, None)

    def _set_strike_state(self, token: str, data: dict):
        with self.lock:
            self.state.strike_state[token] = data

    def _update_strike_state(self, token: str, **fields):
        with self.lock:
            if token in self.state.strike_state:
                self.state.strike_state[token].update(fields)

    # ─────────────────────────────────────────────────────────────────────────
    # Strike panel helpers (web versions — no tkinter widgets)
    # ─────────────────────────────────────────────────────────────────────────

    def _add_strike_ltp_row(self, token, strike, opt_type, lot_size):
        with self.lock:
            self.state.strike_rows[token] = {
                "strike":   strike,
                "type":     opt_type,
                "lot_size": lot_size,
                "ltp":      None,
                "pnl":      0.0,
                "status":   "IDLE",
            }
            self.strike_row_lots_vars[token] = 1
            self.state.strike_row_lots[token] = 1
        self.strike_ltp_labels[token] = _MockLabel("--")
        self.ws.broadcast_sync({
            "type":     "strike_row_add",
            "token":    token,
            "strike":   strike,
            "opt_type": opt_type,
            "lot_size": lot_size,
        })

    def clear_strike_panel(self):
        with self.lock:
            self.state.strike_rows.clear()
            self.state.strike_row_lots.clear()
            to_remove = [
                tok for tok, st in self.state.strike_state.items()
                if not st.get("trade_open")
            ]
            for tok in to_remove:
                self.state.strike_state.pop(tok, None)
        self.strike_ltp_labels.clear()
        self.strike_row_lots_vars.clear()
        self.ws.broadcast_sync({"type": "strike_panel_clear"})

    def remove_strike(self, token, row=None):
        with self.lock:
            self.state.strike_rows.pop(token, None)
            self.state.strike_row_lots.pop(token, None)
            trade_row = self.state.trade_rows.get(token, {})
            if trade_row.get("status") != "RUNNING":
                self.state.strike_state.pop(token, None)
        self.strike_ltp_labels.pop(token, None)
        self.strike_row_lots_vars.pop(token, None)
        self.ws.broadcast_sync({"type": "strike_row_remove", "token": token})

    # ─────────────────────────────────────────────────────────────────────────
    # Trade row helpers (lock-guarded overrides)
    # ─────────────────────────────────────────────────────────────────────────

    def add_trade_row(self, token, entry_price, side="BUY"):
        data       = self.state.strike_state.get(token, {})
        entry_time = dt.datetime.now().strftime("%H:%M:%S")
        sym = data.get("tradingsymbol", "")
        if sym.startswith("SENSEX"):      idx_name = "SENSEX"
        elif sym.startswith("BANKNIFTY"): idx_name = "BANKNIFTY"
        elif sym.startswith("NIFTY"):     idx_name = "NIFTY"
        elif sym.startswith("CRUDEOIL"):  idx_name = "CRUDEOIL"
        else:                             idx_name = self.state.index.upper()

        instrument  = f"{idx_name} {data.get('strike', '')} {data.get('type', '')}".strip()
        tgt_disp    = round(data["targets"][0], 2) if data.get("targets") else 0
        sl_disp     = round(data["sl"], 2) if data.get("sl") is not None else 0
        raw_qty     = data.get("lot_size", 0)
        unit        = self.get_lot_size()
        lots_count  = (raw_qty // unit) if unit else raw_qty
        order_type  = getattr(self, '_manual_order_type', 'MARKET') or 'MARKET'
        market_ltp  = data.get("ltp") or entry_price
        initial_status = "PENDING" if order_type == "LIMIT" else "RUNNING"

        row = {
            "entry_time":  entry_time,
            "instrument":  instrument,
            "side":        side,
            "opt_type":    data.get("type", ""),
            "entry_price": entry_price,
            "ltp":         market_ltp,
            "sl":          sl_disp,
            "target":      tgt_disp,
            "qty":         raw_qty,
            "lots":        lots_count,
            "pnl":         0.0,
            "status":      initial_status,
        }
        self._set_trade_row(token, row)
        self.ws.broadcast_sync({"type": "trade_open", "token": token, "data": row})
        self.ws.broadcast_sync({"type": "status", "value": f"{token} {side} @ {entry_price}"})

    def add_lots_to_trade(self, token: str, lots: int):
        unit = self.get_lot_size()
        qty  = lots * unit

        def _do():
            try:
                row  = self.state.trade_rows.get(token, {})
                side = (row.get("side") or "BUY").upper()
                # Adding lots increases the existing position — same direction as entry.
                self.place_order(token, side, qty_override=qty)

                # Read-modify-write must be atomic: concurrent/rapid '+' clicks each
                # spawn their own thread, and without the lock a second thread can
                # read stale old_qty/old_entry before the first thread's write lands,
                # silently dropping that addition from the weighted average.
                with self.lock:
                    row       = self.state.trade_rows.get(token, {})
                    st        = self.state.strike_state.get(token, {})
                    fill_px   = st.get("ltp") or row.get("ltp") or row.get("entry_price", 0)
                    old_qty   = row.get("qty", 0)
                    old_entry = row.get("entry_price", 0)
                    new_qty   = old_qty + qty
                    # Average Price = Σ(Quantity × Price) / Σ Quantity
                    avg_entry = (round((old_entry * old_qty + fill_px * qty) / new_qty, 2)
                                 if new_qty else fill_px)
                    new_lots  = row.get("lots", 0) + lots
                    if token in self.state.trade_rows:
                        self.state.trade_rows[token]["lots"]        = new_lots
                        self.state.trade_rows[token]["qty"]         = new_qty
                        self.state.trade_rows[token]["entry_price"] = avg_entry
                    if token in self.state.strike_state:
                        self.state.strike_state[token]["lot_size"] = new_qty
                        self.state.strike_state[token]["entry_price"] = avg_entry

                updated = self.state.trade_rows.get(token, {})
                self.ws.broadcast_sync({
                    "type": "lots_update", "token": token,
                    "lots": updated.get("lots", 0),
                    "entry_price": updated.get("entry_price", 0),
                })
                self.ws.broadcast_sync({"type": "log",
                    "message": f"Added {lots} lot(s) to {token} @ {fill_px:.2f} — avg entry {avg_entry:.2f}"})
            except Exception as e:
                self.ws.broadcast_sync({"type": "log", "message": f"add_lots error: {e}"})

        threading.Thread(target=_do, daemon=True).start()

    def remove_lots_from_trade(self, token: str, lots: int):
        with self.lock:
            row           = self.state.trade_rows.get(token, {})
            current_lots  = row.get("lots", 0)
            side          = (row.get("side") or "BUY").upper()
        if lots > current_lots:
            raise ValueError("Current lot size is lesser, please change the right lot size")
        unit = self.get_lot_size()
        qty  = lots * unit
        # Removing lots partially closes the position — opposite direction of entry.
        exit_tx = "SELL" if side == "BUY" else "BUY"

        def _do():
            try:
                self.place_order(token, exit_tx, qty_override=qty)
                new_lots = max(0, current_lots - lots)
                new_qty  = max(0, self.state.trade_rows.get(token, {}).get("qty", 0) - qty)
                self._update_trade_row(token, lots=new_lots, qty=new_qty)
                with self.lock:
                    if token in self.state.strike_state:
                        self.state.strike_state[token]["lot_size"] = new_qty
                self.ws.broadcast_sync({"type": "lots_update", "token": token, "lots": new_lots})
                self.ws.broadcast_sync({"type": "log", "message": f"Removed {lots} lot(s) from {token}"})
                if new_lots == 0:
                    self.manual_close_trade(token)
            except Exception as e:
                self.ws.broadcast_sync({"type": "log", "message": f"remove_lots error: {e}"})

        threading.Thread(target=_do, daemon=True).start()

    # ─────────────────────────────────────────────────────────────────────────
    # do_*() wrappers — called by main_app.py endpoints
    # Each method owns: (1) atomic state update, (2) thread spawn
    # main_app.py never writes to bot.state directly
    # ─────────────────────────────────────────────────────────────────────────

    def do_login(self, broker: str, creds: dict):
        """Initiate broker login in a background thread; auto-load the
        instrument master on success so the user doesn't need a separate click."""
        def _do():
            ok, msg = False, "Unknown broker"
            if broker == "angel":   ok, msg = self._login_angel(creds)
            elif broker == "kotak": ok, msg = self._login_kotak(creds)
            elif broker == "dhan":  ok, msg = self._login_dhan(creds)
            if ok:
                from app.login import _save_broker_credentials
                _save_broker_credentials(broker, creds)
            self.ws.broadcast_sync({"type": "login_status",
                                    "broker": broker, "logged_in": ok, "message": msg})
            if ok:
                self.log(f"🔄 {broker.capitalize()} login successful — loading instrument master…")
                self.ws.broadcast_sync({"type": "loading", "value": True})
                self.load_master_threaded()
        threading.Thread(target=_do, daemon=True).start()

    def do_logout(self, broker: str):
        """Log out of a broker (synchronous — fast)."""
        if broker == "angel":   self._logout_angel()
        elif broker == "kotak": self._logout_kotak()
        elif broker == "dhan":  self._logout_dhan()

    def do_load_master(self):
        """Load instrument master in a background thread."""
        self.ws.broadcast_sync({"type": "loading", "value": True})
        threading.Thread(target=self.load_master_threaded, daemon=True).start()

    def do_connect_feed(self, broker: str):
        """Connect market data feed in a background thread."""
        self.state.data_feed_broker = broker
        threading.Thread(target=self.connect_data_feed, daemon=True).start()

    def do_disconnect_feed(self):
        """Disconnect the currently connected market data feed."""
        def _do():
            try:
                feed = getattr(self, "active_feed_engine", None)
                if feed is not None:
                    try:
                        feed.stop()
                    except Exception:
                        pass
                    self.active_feed_engine = None
                self.selected_feed = None
                self.state.feed_status = "off"
                self.ws.broadcast_sync({"type": "feed_status", "color": "off"})
                self.log("🔌 Data feed disconnected")
            except Exception as e:
                self.ws.broadcast_sync({"type": "log", "message": f"disconnect_feed error: {e}"})
        threading.Thread(target=_do, daemon=True).start()

    def do_set_index(self, index: str):
        """Update index and refresh expiry list."""
        self.state.index = index.upper()
        threading.Thread(target=self.update_expiry_list, daemon=True,
                         name="expiry-reload").start()

    def do_set_expiry(self, expiry: str):
        """Update expiry and refresh option chain."""
        self.state.expiry = expiry
        threading.Thread(target=self.refresh_option_chain, daemon=True,
                         name="oc-expiry-change").start()

    def do_refresh_oc(self):
        """Refresh option chain in background."""
        threading.Thread(target=self.refresh_option_chain, daemon=True).start()

    def do_oc_select(self, token: str, strike: int, opt_type: str, symbol: str):
        """Record OC selection and broadcast."""
        self.state.oc_selected_token  = token
        self.state.oc_selected_type   = opt_type
        self.state.oc_selected_strike = strike
        self.ws.broadcast_sync({
            "type": "oc_selection", "token": token,
            "strike": strike, "opt_type": opt_type, "symbol": symbol,
        })

    def do_add_strike(self, token: str | None, opt_type: str | None,
                      strike: int | None, side: str = "BUY"):
        """Add a strike to the panel (sets state then spawns thread)."""
        if token:
            self.state.oc_selected_token  = token
            self.state.oc_selected_type   = opt_type
            self.state.oc_selected_strike = strike
            self.state.oc_action          = side or "BUY"
        threading.Thread(target=self.add_oc_strike, daemon=True).start()

    def do_start_bot(self, params: dict):
        """Apply all config params atomically then start bot in background."""
        s = self.state
        _map = {
            "index": "index", "expiry": "expiry", "spot_time": "spot_time",
            "entry_price": "entry_price", "tolerance": "tolerance",
            "sl_points": "sl_points", "target_points": "target_points",
            "lots": "lots", "trade_mode": "trade_mode", "entry_mode": "entry_mode",
            "trade_exec_mode": "trade_exec_mode", "live_interval": "live_interval",
            "spot_detect_mode": "spot_detect_mode", "ema_fast": "ema_fast",
            "ema_slow": "ema_slow", "spot_candle_tf": "spot_candle_tf",
            "pdh_pdl_target": "pdh_pdl_target", "pdh_value": "pdh_value",
            "pdl_value": "pdl_value", "data_feed_broker": "data_feed_broker",
            "enable_tsl": "enable_tsl", "tsl_step": "tsl_step",
            "gexp_override": "gexp_override", "gexp_method": "gexp_method",
            "gexp_sl_pct": "gexp_sl_pct", "gexp_rr": "gexp_rr",
            "gexp_tsl_step": "gexp_tsl_step", "strike_mode": "strike_mode",
            "custom_range_from": "custom_range_from", "custom_range_to": "custom_range_to",
            "custom_range_ce": "custom_range_ce", "custom_range_pe": "custom_range_pe",
            "angel_enabled": "angel_enabled", "kotak_enabled": "kotak_enabled",
            "dhan_enabled": "dhan_enabled",
        }
        for k, attr in _map.items():
            if params.get(k) is not None:
                setattr(s, attr, params[k])
        if params.get("directional_vars"):
            for lv, flags in params["directional_vars"].items():
                if lv in s.directional_vars and isinstance(flags, dict):
                    s.directional_vars[lv].update(flags)
        if params.get("legacy_gap_vars"):
            for lv, enabled in params["legacy_gap_vars"].items():
                s.legacy_gap_vars[lv] = bool(enabled)
        self.ws.broadcast_sync({"type": "loading", "value": True})
        threading.Thread(target=self.start_bot, daemon=True).start()

    def do_run_strategy(self, strategy: str, lots: int, sl_pts: float, tgt_pts: float):
        """Run a pre-defined strategy (e.g. Iron Fly) in a background thread."""
        if strategy == "iron_fly":
            threading.Thread(
                target=self.run_iron_fly,
                args=(lots, sl_pts, tgt_pts),
                daemon=True, name="iron-fly"
            ).start()
        else:
            self.ws.broadcast_sync({"type": "log", "message": f"❌ Unknown strategy: {strategy}"})

    def do_stop_bot(self):
        """Stop the bot in background and immediately broadcast stopped status."""
        threading.Thread(target=self.stop_bot, daemon=True).start()
        self.ws.broadcast_sync({"type": "bot_status", "running": False})

    def do_place_manual_trade(self, token, opt_type, strike, side,
                               lots, order_type, limit_price,
                               sl_pts, tgt_pts, current_ltp):
        """
        Atomically capture all trade params then dispatch to place_manual_trade().
        Eliminates the race condition where state was set in main_app before spawning.
        """
        self.state.update(
            oc_selected_token  = token,
            oc_selected_type   = opt_type,
            oc_action          = side,
            oc_lots            = lots,
            manual_order_type  = order_type,
            manual_limit_price = limit_price,
            manual_sl_pts      = sl_pts,
            manual_tgt_pts     = tgt_pts,
            manual_current_ltp = current_ltp,
        )
        if strike:
            self.state.oc_selected_strike = strike
        # Snapshot the params into closure so late state changes don't affect this thread
        _token, _type, _strike = token, opt_type, strike
        _side, _lots = side, lots
        _order_type, _limit_price = order_type, limit_price
        _sl_pts, _tgt_pts, _current_ltp = sl_pts, tgt_pts, current_ltp

        def _do():
            # Re-apply into state in case another request raced in
            self.state.update(
                oc_selected_token  = _token,
                oc_selected_type   = _type,
                oc_action          = _side,
                oc_lots            = _lots,
                manual_order_type  = _order_type,
                manual_limit_price = _limit_price,
                manual_sl_pts      = _sl_pts,
                manual_tgt_pts     = _tgt_pts,
                manual_current_ltp = _current_ltp,
            )
            if _strike:
                self.state.oc_selected_strike = _strike
            self.place_manual_trade()

        threading.Thread(target=_do, daemon=True).start()

    def do_close_trade(self, token: str, ltp: float = None):
        """Close an open trade in background. `ltp` is the frontend's currently
        displayed price — the most reliable source, same priority as manual trade entry."""
        threading.Thread(target=self.manual_close_trade, args=(token, ltp), daemon=True).start()

    def do_add_lots(self, token: str, lots: int):
        """Add lots to an open position."""
        self.add_lots_to_trade(token, lots)

    def do_remove_lots(self, token: str, lots: int):
        """Remove lots from an open position. Raises ValueError on over-sell."""
        self.remove_lots_from_trade(token, lots)

    def do_update_sl_tgt(self, token: str, sl: float, tgt: float):
        """Update SL/target for an open position."""
        self._apply_sl_tgt_edit(token, new_sl=sl, new_tgt=tgt)

    def do_set_output_folder(self, folder: str):
        """Set and persist output folder."""
        os.makedirs(folder, exist_ok=True)
        self.state.output_folder = folder
        self.ws.broadcast_sync({"type": "output_folder", "folder": folder})

    def do_set_rules(self, conditions: list, logic: str = "AND"):
        """Update rule-builder conditions."""
        self.state.rule_conditions = conditions
        self.state.rule_logic      = logic

    def do_save_strategy(self, strategy: dict):
        """Append a strategy and broadcast."""
        self.state.strategies.append(strategy)
        self.ws.broadcast_sync({"type": "strategies_update",
                                 "strategies": self.state.strategies})

    def do_delete_strategy(self, idx: int):
        """Delete strategy by index. Returns True on success."""
        if 0 <= idx < len(self.state.strategies):
            self.state.strategies.pop(idx)
            self.ws.broadcast_sync({"type": "strategies_update",
                                    "strategies": self.state.strategies})
            return True
        return False


# ─────────────────────────────────────────────────────────────────────────────
# Serialization helpers
# ─────────────────────────────────────────────────────────────────────────────

def _safe_pos(pos: dict) -> dict:
    out = {}
    for k, v in pos.items():
        if hasattr(v, "isoformat"):
            out[k] = str(v)
        else:
            try:
                import json; json.dumps(v)
                out[k] = v
            except Exception:
                out[k] = str(v)
    return out


def _safe_dict(d: dict) -> dict:
    out = {}
    for k, v in d.items():
        out[k] = _safe_pos(v) if isinstance(v, dict) else str(v)
    return out
