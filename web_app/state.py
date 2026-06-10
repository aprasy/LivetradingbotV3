"""
web_app/state.py — Plain Python AppState class.
Replaces all tkinter StringVar / IntVar / BooleanVar / DoubleVar with
plain Python values. WebBotApp exposes these via properties.
"""

import threading


class AppState:
    """All mutable application state, stored as plain Python values."""

    def __init__(self):
        self._lock = threading.Lock()

        # ── Auth / login ──────────────────────────────────────────
        self.angel_logged_in  = False
        self.kotak_logged_in  = False
        self.dhan_logged_in   = False
        self.is_logged_in     = False
        self.is_running       = False

        # ── Broker API objects ────────────────────────────────────
        self.smart        = None   # SmartConnect
        self.jwt_token    = None
        self.feed_token   = None
        self.client_code  = None
        self.kotak        = None   # NeoAPI
        self.dhan         = None   # dhanhq
        self.dhan_context = None   # DhanContext

        # ── Sub-account sessions ──────────────────────────────────
        self._angel_sub_sessions = []
        self._kotak_sub_sessions = []
        self._dhan_sub_sessions  = []

        # ── Index / expiry / trade mode ───────────────────────────
        self.index       = "SENSEX"
        self.expiry      = ""
        self.expiry_list = []
        self.trade_mode  = "Paper"    # "Paper" | "Live"
        self.entry_mode  = "PRICE_BAND"  # "MARKET"|"PRICE_BAND"|"VWAP_RECLAIM"|"RULE_BUILDER"
        self.trade_exec_mode = "Auto"   # "Auto" | "Manual"

        # ── Live interval / EMA ───────────────────────────────────
        self.live_interval  = "3M"
        self.ema_period     = 20

        # ── Spot detection ────────────────────────────────────────
        self.spot_detect_mode = "TIME"    # "TIME"|"EMA_CROSS"|"PDH_PDL"
        self.spot_time        = ""        # "HH:MM"
        self.ema_fast         = 20
        self.ema_slow         = 50
        self.spot_candle_tf   = "3M"
        self.pdh_pdl_target   = "BOTH"
        self.pdh_value        = 0.0
        self.pdl_value        = 0.0

        # ── Numeric trade params ──────────────────────────────────
        self.entry_price   = ""
        self.tolerance     = ""
        self.sl_points     = ""
        self.target_points = ""
        self.lots          = 1

        # ── Candle SL mode ────────────────────────────────────────
        self.candle_sl_mode    = "points"
        self.sl_candle_tf      = "5min"
        self.sl_ohlc_field     = "low"
        self.target_ohlc_field = "high"
        self.sl_pct_entry      = 2.0
        self.target_pct_entry  = 4.0
        self.swing_lookback    = 5

        # ── Strike mode ───────────────────────────────────────────
        self.strike_mode            = "RELATIVE"
        self.use_strongest_strike   = False
        # Legacy gap vars: level → bool
        self.legacy_gap_vars        = {"ATM": True, "+1": False, "-1": False,
                                       "+2": False, "-2": False}
        # Directional vars: level → {"CE": bool, "PE": bool}
        # Levels are logical multipliers: +1 = 1 step above ATM, +2 = 2 steps, etc.
        # Step = 50 for NIFTY, 100 for BANKNIFTY/SENSEX (applied at strike generation time).
        self.directional_vars       = {
            "ATM": {"CE": True,  "PE": True},
            "+1":  {"CE": False, "PE": False},
            "-1":  {"CE": False, "PE": False},
            "+2":  {"CE": False, "PE": False},
            "-2":  {"CE": False, "PE": False},
            "+3":  {"CE": False, "PE": False},
            "-3":  {"CE": False, "PE": False},
        }
        self.custom_range_from      = -200
        self.custom_range_to        = 0
        self.custom_range_ce        = True
        self.custom_range_pe        = True

        # ── Broker selection (live) ───────────────────────────────
        self.login_broker       = "Angelone"
        self.angel_enabled      = True
        self.kotak_enabled      = True
        self.dhan_enabled       = True
        self.data_feed_broker   = "Angel"
        self.oc_feed            = "Angel"
        self.selected_feed      = "Angel"
        self.active_feed_engine = None

        # ── TSL / GExp ────────────────────────────────────────────
        self.enable_tsl     = False
        self.tsl_step       = 10.0
        self.gexp_override  = False
        self.gexp_method    = "approach1"
        self.gexp_sl_pct    = 30.0
        self.gexp_rr        = 3.0
        self.gexp_tsl_step  = 20.0

        # ── Manual trade entry ────────────────────────────────────
        self.manual_order_type   = "MARKET"
        self.manual_limit_price  = 0.0
        self.manual_sl_pts       = 50.0
        self.manual_tgt_pts      = 100.0
        self.manual_current_ltp  = 0.0   # frontend-observed LTP sent with every order

        # ── Option chain state ────────────────────────────────────
        self.oc_data            = []   # list of {strike, ce_token, ce_sym, pe_token, pe_sym}
        self.oc_ltps            = {}   # {token: ltp}
        self.oc_selected_token  = None
        self.oc_selected_type   = None
        self.oc_selected_strike = None
        self.oc_lots            = 1
        self.oc_action          = "BUY"

        # ── Strike LTP panel state ────────────────────────────────
        self.strike_rows        = {}   # {token: {strike, type, lot_size, ltp, pnl, ...}}
        self.strike_row_lots    = {}   # {token: int}  per-row lots

        # ── Market LTPs ───────────────────────────────────────────
        self.market_ltps    = {}   # {sym: {ltp, chg, pct}}

        # ── Core instrument data ──────────────────────────────────
        self.instrument_master  = []
        self.selected_strikes   = []
        self.strike_state       = {}   # {token: state_dict}

        # ── Feed / master state (for reconnect replay) ───────────
        self.feed_status        = "off"   # "off" | "orange" | "green" | "red"
        self.master_loaded      = False

        # ── Market WebSocket ──────────────────────────────────────
        self.sws_market         = None
        self.market_ws_running  = False
        self.market_token_map   = {}
        self.market_ltp_labels  = {}   # kept for compat; not tkinter widgets

        # ── Trade state ───────────────────────────────────────────
        self.trade_log          = []
        self.running_positions  = {}
        self.completed_trades   = []
        self.cumulative_pnl     = 0.0
        self.trade_rows         = {}   # {token: row_data_dict}

        # ── Adaptive ATM ──────────────────────────────────────────
        self.last_adaptive_atm  = None
        self.adaptive_threshold = 100

        # ── Order tracking ────────────────────────────────────────
        self.order_registry     = {}

        # ── Engines ───────────────────────────────────────────────
        self.oce  = None   # OptionChainEngine
        self.ce   = None   # CandleEngine
        self.tee  = None   # TradeExecutionEngine
        self._oc_engine        = None
        self._broker_pipelines = {}

        # ── Position states by broker ─────────────────────────────
        self.angel_position_state = {}
        self.kotak_position_state = {}
        self.dhan_position_state  = {}
        self._dhan_token_cache    = {}
        self._dhan_scrip_master_path = None

        # ── Pinbar / Rule Builder ─────────────────────────────────
        self.rule_conditions      = []
        self.rule_logic           = "AND"
        self.pinbar_lookback      = 5
        self.pinbar_rr            = 2.0
        self.pinbar_auto_atm      = True
        self._spot_15min_df       = None
        self._pinbar_candle_a     = None
        self._pinbar_b_confirmed  = False
        self._spot_ltp_cache      = {}

        # ── Multi-strategy ────────────────────────────────────────
        self.strategies          = []
        self.active_strategy_idx = 0

        # ── Output / status ───────────────────────────────────────
        self.output_folder  = "/tmp/live_trade_result"
        self.status         = "Idle"

        # ── Log buffer (thread-safe) ──────────────────────────────
        self._log_pending   = []   # list[str]

        # ── Scrip caches ──────────────────────────────────────────
        self._kotak_scrip_cache = {}
        self._dhan_scrip_cache  = {}
        self._dhan_scrip_loaded = False

    def update(self, **kwargs):
        """Atomically set multiple state fields in one call."""
        for k, v in kwargs.items():
            setattr(self, k, v)
