import tkinter as tk
from tkinter import ttk, messagebox, filedialog, font
import datetime as dt
import time

from widgets import PlaceholderEntry
from tkcalendar import DateEntry


class GUIBuilderMixin:
    """GUI layout and helper methods for Strategy2LiveBotApp."""

    def build_gui(self):
        self.root.configure(bg="#1e1e1e")

        # ── UI update throttle buffers ────────────────────────────
        # All per-tick label/log/PnL updates write into these dicts
        # instead of calling root.after(0, ...) directly.  A single
        # 150 ms flush loop drains them on the main thread, capping
        # Tkinter message-queue depth regardless of tick frequency.
        self._lbl_pending = {}   # key → (widget, text)   label text updates
        self._log_pending = []   # list[str]               log lines
        self._pnl_pending = {}   # token → (labels, ltp, pnl, fg)

        def _ui_flush():
            # 1. Label updates (LTPs for OC, strike panel, market)
            for _k, (lbl, txt) in list(self._lbl_pending.items()):
                try:
                    lbl.config(text=txt)
                except Exception:
                    pass
            self._lbl_pending.clear()

            # 2. Log messages (batched into one insert)
            if self._log_pending:
                batch = "".join(self._log_pending)
                self._log_pending.clear()
                try:
                    self.log_box.insert("end", batch)
                    self.log_box.see("end")
                    # Cap log at 500 lines to prevent unbounded memory growth
                    end_line = int(self.log_box.index("end-1c").split(".")[0])
                    if end_line > 500:
                        self.log_box.delete("1.0", f"{end_line - 500}.0")
                except Exception:
                    pass

            # 3. Trade P&L updates
            for _tok, (ls, ltp_v, pnl_v, fg) in list(self._pnl_pending.items()):
                try:
                    ls[5].config(text=str(ltp_v))
                    ls[8].config(text=f"{pnl_v:.2f}", fg=fg)
                except Exception:
                    pass
            self._pnl_pending.clear()

            self.root.after(150, _ui_flush)

        self.root.after(150, _ui_flush)

        # Main canvas with both vertical and horizontal scrollbars
        canvas    = tk.Canvas(self.root, bg="#1e1e1e", highlightthickness=0)
        v_scroll  = tk.Scrollbar(self.root, orient="vertical",
                                 command=canvas.yview)
        h_scroll  = tk.Scrollbar(self.root, orient="horizontal",
                                 command=canvas.xview)
        self.scroll_frame = tk.Frame(canvas, bg="#1e1e1e")

        self.scroll_frame.bind(
            "<Configure>",
            lambda e: canvas.configure(
                scrollregion=canvas.bbox("all")))

        canvas.create_window((0, 0), window=self.scroll_frame, anchor="nw")
        canvas.configure(yscrollcommand=v_scroll.set,
                         xscrollcommand=h_scroll.set)
        # Pack order: scrollbars first so canvas fills remaining space
        v_scroll.pack(side="right", fill="y")
        h_scroll.pack(side="bottom", fill="x")
        canvas.pack(fill="both", expand=True)

        # ── Smart mousewheel dispatcher ──────────────────────────
        # Tracks which scrollable canvas the mouse is currently over.
        # When hovering a sub-panel (strike / trade), wheel scrolls that
        # panel only; everywhere else scrolls the main canvas.
        _scroll_target = [canvas]   # mutable single-element list

        def _set_target(c):
            return (lambda e: _scroll_target.__setitem__(0, c))

        def _reset_target(e):
            _scroll_target[0] = canvas

        def _bind_panel_scroll(widget, panel_canvas):
            """Redirect mousewheel to panel_canvas while mouse is inside widget."""
            widget.bind("<Enter>", _set_target(panel_canvas), add="+")
            widget.bind("<Leave>", _reset_target,              add="+")

        self._bind_panel_scroll = _bind_panel_scroll   # store for later use

        def _mw(e):
            _scroll_target[0].yview_scroll(int(-1 * (e.delta / 120)), "units")
        def _su(e):
            _scroll_target[0].yview_scroll(-1, "units")
        def _sd(e):
            _scroll_target[0].yview_scroll(1, "units")

        canvas.bind_all("<MouseWheel>", _mw)
        canvas.bind_all("<Button-4>",   _su)
        canvas.bind_all("<Button-5>",   _sd)

        main = self.scroll_frame

        tk.Label(main, text="Strategy 2 - Premium Expansion v3",
                 bg="#1e1e1e", fg="#00bcd4",
                 font=("Segoe UI", 16, "bold")).pack(pady=10)

        content_frame = tk.Frame(main, bg="#1e1e1e")
        content_frame.pack(fill="both", expand=True)

        left_frame = tk.Frame(content_frame, bg="#1e1e1e")
        left_frame.pack(side="left", fill="both", expand=True, padx=20)

        right_frame = tk.Frame(content_frame, bg="#1e1e1e")
        right_frame.pack(side="right", fill="y", padx=20)
        right_frame.pack_propagate(False)
        right_frame.config(width=780)

        # ── Login + Load Master ──────────────────────────────
        top_frame = tk.Frame(left_frame, bg="#1e1e1e")
        top_frame.pack(pady=5, anchor="w")

        self.login_broker_combo = ttk.Combobox(
            top_frame, textvariable=self.login_broker_var,
            values=["Angelone", "Kotak", "Dhan"],
            width=10, state="readonly",
            font=("Segoe UI", 8))
        self.login_broker_combo.pack(side="left", padx=(0, 4))
        self.login_btn = tk.Button(top_frame, text="Login",
                                   command=self._on_login_btn,
                                   font=("Segoe UI", 8))
        self.login_btn.pack(side="left", padx=(0, 5))

        self.login_indicator = tk.Label(top_frame, text="●",
                                        fg="red", bg="#1e1e1e")
        self.login_indicator.pack(side="left")

        self.master_btn = tk.Button(top_frame, text="Load Master",
                                    command=self.load_master_threaded)
        self.master_btn.pack(side="left", padx=10)

        self.master_indicator = tk.Label(top_frame, text="●",
                                         fg="red", bg="#1e1e1e")
        self.master_indicator.pack(side="left")

        # WebSocket feed selector + Connect button
        tk.Label(top_frame, text="WebSocket:",
                 bg="#1e1e1e", fg="#888888",
                 font=("Segoe UI", 8)).pack(side="left", padx=(12, 2))
        self.feed_combo = ttk.Combobox(
            top_frame, textvariable=self.data_feed_broker_var,
            values=["Angel", "Kotak", "Dhan"],
            width=8, state="readonly",
            font=("Segoe UI", 8))
        self.feed_combo.pack(side="left")
        self.connect_btn = tk.Button(
            top_frame, text="Connect",
            command=self.connect_data_feed,
            font=("Segoe UI", 8))
        self.connect_btn.pack(side="left", padx=(4, 0))
        self.feed_indicator = tk.Label(top_frame, text="●",
                                       fg="grey", bg="#1e1e1e")
        self.feed_indicator.pack(side="left", padx=(2, 8))
        # Refresh OC feed label colour when selection changes
        self.data_feed_broker_var.trace_add(
            "write", lambda *_: self._refresh_broker_indicators())

        self.progress = ttk.Progressbar(top_frame, mode="indeterminate",
                                        length=150)
        self.progress.pack(side="left", padx=10)

        # ── Index + Expiry ───────────────────────────────────
        index_frame = tk.Frame(left_frame, bg="#2b2b2b", padx=15, pady=15)
        index_frame.pack(pady=10, fill="x")

        tk.Label(index_frame, text="Select Index",
                 bg="#2b2b2b", fg="white").grid(row=0, column=0, sticky="w")
        self.index_combo = ttk.Combobox(
            index_frame, textvariable=self.index_var,
            values=["NIFTY", "BANKNIFTY", "SENSEX", "CRUDEOIL"],
            state="readonly", width=15)
        self.index_combo.grid(row=0, column=1, padx=10)
        self.index_combo.bind("<<ComboboxSelected>>",
            lambda e: [self.update_expiry_list(), self.update_gap_controls(),
                       self._update_lot_info_label()])

        tk.Label(index_frame, text="Expiry",
                 bg="#2b2b2b", fg="white").grid(row=1, column=0, sticky="w")
        self.expiry_combo = ttk.Combobox(
            index_frame, textvariable=self.expiry_var,
            width=15, state="readonly")
        self.expiry_combo.grid(row=1, column=1, padx=10)
        # Auto-refresh option chain when expiry changes
        self.expiry_combo.bind("<<ComboboxSelected>>",
            lambda e: self.refresh_option_chain())

        # ── Entry Mode (Auto / Manual) — right side of Index/Expiry row ──
        tk.Frame(index_frame, bg="#444444", width=1).grid(
            row=0, column=2, rowspan=2, sticky="ns", padx=(18, 12))
        tk.Label(index_frame, text="Entry Mode",
                 bg="#2b2b2b", fg="#00e676",
                 font=("Segoe UI", 9, "bold")).grid(row=0, column=3, sticky="w")
        exec_row = tk.Frame(index_frame, bg="#2b2b2b")
        exec_row.grid(row=1, column=3, sticky="w")
        tk.Radiobutton(exec_row, text="Auto",
                       variable=self.trade_exec_mode_var, value="Auto",
                       bg="#2b2b2b", fg="#00e676", selectcolor="#2b2b2b",
                       font=("Segoe UI", 9, "bold"),
                       activebackground="#2b2b2b").pack(side="left")
        tk.Radiobutton(exec_row, text="Manual",
                       variable=self.trade_exec_mode_var, value="Manual",
                       bg="#2b2b2b", fg="#ffd740", selectcolor="#2b2b2b",
                       font=("Segoe UI", 9, "bold"),
                       activebackground="#2b2b2b").pack(side="left", padx=(10, 0))

        # ── Input fields ─────────────────────────────────────
        input_frame = tk.Frame(left_frame, bg="#2b2b2b", padx=15, pady=15)
        input_frame.pack(pady=10, fill="x")

        tk.Label(input_frame, text="⚙️  Trade Setup",
                 bg="#2b2b2b", fg="#ffd740",
                 font=("Segoe UI", 10, "bold")).grid(
                     row=0, column=0, columnspan=3, sticky="w", pady=(0, 4))

        dt_row = tk.Frame(input_frame, bg="#2b2b2b")
        dt_row.grid(row=1, column=0, columnspan=3, sticky="w", pady=(0, 6))
        tk.Label(dt_row, text="📅", bg="#2b2b2b", fg="#00e676",
                 font=("Segoe UI", 9)).pack(side="left")
        self.datetime_label = tk.Label(dt_row, text="", bg="#2b2b2b",
                                       fg="#00e676",
                                       font=("Segoe UI", 9, "bold"))
        self.datetime_label.pack(side="left", padx=4)
        self._update_clock()

        tk.Label(input_frame, text="Spot Time",
                 bg="#2b2b2b", fg="white").grid(row=2, column=0, sticky="w")
        self.spot_entry = PlaceholderEntry(input_frame, "HH:MM",
                                           width=12, bg="#1e1e1e")
        self.spot_entry.grid(row=2, column=1, padx=10, pady=5)
        current_time = dt.datetime.now().strftime("%H:%M")
        self.spot_entry.delete(0, "end")
        self.spot_entry.insert(0, current_time)
        self.spot_entry.config(fg="#ffffff")

        def _spot_auto_colon(event):
            txt = self.spot_entry.get()
            if (len(txt) == 2 and ":" not in txt
                    and event.keysym not in ("BackSpace", "Delete", "colon")):
                self.spot_entry.insert(2, ":")
                self.spot_entry.icursor(3)
        self.spot_entry.bind("<KeyRelease>", _spot_auto_colon)

        tk.Label(input_frame, text="Candle Interval",
                 bg="#2b2b2b", fg="white").grid(row=3, column=0, sticky="w")
        ttk.Combobox(input_frame, textvariable=self.live_interval_var,
                     values=["1min", "3min", "5min"],
                     state="readonly", width=10
                     ).grid(row=3, column=1, padx=10, pady=5, sticky="w")

        labels_list = ["Entry Price", "Tolerance", "SL Points", "Target Points"]
        self.numeric_entries = {}
        for i, text in enumerate(labels_list):
            tk.Label(input_frame, text=text,
                     bg="#2b2b2b", fg="white").grid(
                         row=i + 4, column=0, sticky="w")
            entry = PlaceholderEntry(input_frame, "Enter",
                                     width=12, bg="#1e1e1e")
            entry.grid(row=i + 4, column=1, padx=10, pady=5)
            self.numeric_entries[text] = entry

        # ── Lots before trade entry ───────────────────────────
        tk.Label(input_frame, text="Lots",
                 bg="#2b2b2b", fg="#00e676",
                 font=("Segoe UI", 9, "bold")).grid(row=8, column=0, sticky="w")
        lot_spin_row = tk.Frame(input_frame, bg="#2b2b2b")
        lot_spin_row.grid(row=8, column=1, columnspan=2, sticky="w", padx=10, pady=5)
        tk.Spinbox(lot_spin_row, textvariable=self.lots_var,
                   from_=1, to=200, width=5,
                   bg="#1e1e1e", fg="white",
                   buttonbackground="#37474f",
                   font=("Segoe UI", 9)).pack(side="left")
        self.lot_size_info_label = tk.Label(
            lot_spin_row, text="",
            bg="#2b2b2b", fg="#888888",
            font=("Segoe UI", 8))
        self.lot_size_info_label.pack(side="left", padx=8)
        self._update_lot_info_label()

        # ── Spot Detection Mode ───────────────────────────────
        sdm_frame = tk.Frame(left_frame, bg="#2b2b2b", padx=15, pady=12)
        sdm_frame.pack(pady=5, fill="x")
        tk.Label(sdm_frame, text="Spot Detection Mode",
                 bg="#2b2b2b", fg="#00e676",
                 font=("Segoe UI", 10, "bold")).pack(anchor="w")
        tk.Label(sdm_frame,
                 text="How the bot detects the spot price / trigger moment",
                 bg="#2b2b2b", fg="#888888",
                 font=("Segoe UI", 8)).pack(anchor="w", pady=(0, 6))

        for txt, val in [
            ("Fixed Time  (candle-close aligned)", "TIME"),
            ("EMA Cross  (fast EMA crosses slow EMA)",  "EMA_CROSS"),
            ("PDH / PDL Touch  (candle reaches prev day H/L)", "PDH_PDL"),
        ]:
            tk.Radiobutton(sdm_frame, text=txt,
                           variable=self.spot_detect_mode_var, value=val,
                           command=self._toggle_spot_detect_ui,
                           bg="#2b2b2b", fg="white",
                           selectcolor="#2b2b2b").pack(anchor="w")

        # ── EMA Cross sub-panel ───────────────────────────────
        self.ema_cross_frame = tk.Frame(sdm_frame, bg="#1e2e1e",
                                        padx=10, pady=8,
                                        highlightbackground="#00e676",
                                        highlightthickness=1)
        self.ema_cross_frame.pack(anchor="w", fill="x", pady=4)
        tk.Label(self.ema_cross_frame,
                 text="EMA Cross Settings",
                 bg="#1e2e1e", fg="#00e676",
                 font=("Segoe UI", 9, "bold")).grid(
                     row=0, column=0, columnspan=4, sticky="w")
        tk.Label(self.ema_cross_frame, text="Fast EMA:",
                 bg="#1e2e1e", fg="white").grid(row=1, column=0, sticky="w", pady=3)
        tk.Entry(self.ema_cross_frame, textvariable=self.ema_fast_var,
                 width=6, bg="#1e1e1e", fg="white").grid(row=1, column=1, padx=5)
        tk.Label(self.ema_cross_frame, text="Slow EMA:",
                 bg="#1e2e1e", fg="white").grid(row=1, column=2, sticky="w", padx=(10,0))
        tk.Entry(self.ema_cross_frame, textvariable=self.ema_slow_var,
                 width=6, bg="#1e1e1e", fg="white").grid(row=1, column=3, padx=5)
        tk.Label(self.ema_cross_frame,
                 text="Candle Interval used for EMA calculation:",
                 bg="#1e2e1e", fg="#aaaaaa",
                 font=("Segoe UI", 8)).grid(row=2, column=0, columnspan=2, sticky="w")
        ttk.Combobox(self.ema_cross_frame,
                     textvariable=self.spot_candle_tf_var,
                     values=["1min", "3min", "5min", "15min"],
                     state="readonly", width=8).grid(row=2, column=2, columnspan=2,
                                                      padx=5, sticky="w")

        # ── PDH/PDL sub-panel ─────────────────────────────────
        self.pdh_pdl_frame = tk.Frame(sdm_frame, bg="#1e1e2e",
                                      padx=10, pady=8,
                                      highlightbackground="#ffd740",
                                      highlightthickness=1)
        self.pdh_pdl_frame.pack(anchor="w", fill="x", pady=4)
        tk.Label(self.pdh_pdl_frame,
                 text="PDH / PDL Settings",
                 bg="#1e1e2e", fg="#ffd740",
                 font=("Segoe UI", 9, "bold")).grid(
                     row=0, column=0, columnspan=4, sticky="w")
        tk.Label(self.pdh_pdl_frame, text="Detect on:",
                 bg="#1e1e2e", fg="white").grid(row=1, column=0, sticky="w", pady=3)
        ttk.Combobox(self.pdh_pdl_frame,
                     textvariable=self.pdh_pdl_target_var,
                     values=["PDH", "PDL", "BOTH"],
                     state="readonly", width=8).grid(row=1, column=1, padx=5)
        tk.Label(self.pdh_pdl_frame, text="Timeframe:",
                 bg="#1e1e2e", fg="white").grid(row=1, column=2, sticky="w", padx=(10,0))
        ttk.Combobox(self.pdh_pdl_frame,
                     textvariable=self.spot_candle_tf_var,
                     values=["1min", "3min", "5min", "15min"],
                     state="readonly", width=8).grid(row=1, column=3, padx=5)
        tk.Label(self.pdh_pdl_frame,
                 text="Manual PDH override (0 = auto from index data):",
                 bg="#1e1e2e", fg="#aaaaaa",
                 font=("Segoe UI", 8)).grid(row=2, column=0, columnspan=2, sticky="w")
        pdh_row = tk.Frame(self.pdh_pdl_frame, bg="#1e1e2e")
        pdh_row.grid(row=3, column=0, columnspan=4, sticky="w", pady=2)
        tk.Label(pdh_row, text="PDH:", bg="#1e1e2e", fg="white", width=5).pack(side="left")
        tk.Entry(pdh_row, textvariable=self.pdh_value_var,
                 width=10, bg="#1e1e1e", fg="white").pack(side="left", padx=4)
        tk.Label(pdh_row, text="PDL:", bg="#1e1e2e", fg="white", width=5).pack(side="left", padx=(8,0))
        tk.Entry(pdh_row, textvariable=self.pdl_value_var,
                 width=10, bg="#1e1e1e", fg="white").pack(side="left", padx=4)

        self._toggle_spot_detect_ui()   # set initial visibility

        # ── Entry Method ──────────────────────────────────────
        self.entry_frame = tk.Frame(left_frame, bg="#2b2b2b", padx=15, pady=10)
        entry_frame = self.entry_frame
        entry_frame.pack(pady=5, fill="x")
        tk.Label(entry_frame, text="Entry Method",
                 bg="#2b2b2b", fg="#00e676",
                 font=("Segoe UI", 10, "bold")).pack(anchor="w")
        self.entry_mode_combo = ttk.Combobox(
            entry_frame, textvariable=self.entry_mode_var,
            values=["MARKET", "PRICE_BAND", "VWAP_RECLAIM", "RULE_BUILDER"],
            state="readonly", width=18)
        self.entry_mode_combo.pack(anchor="w", pady=5)
        self.entry_mode_combo.bind("<<ComboboxSelected>>", lambda e: self._on_entry_mode_change())

        # ── Candle SL/Target (visible only for PRICE_BAND) ────
        self.candle_sl_outer = tk.Frame(left_frame, bg="#252525", padx=15, pady=10)
        self.candle_sl_outer.pack(pady=2, fill="x")

        tk.Label(self.candle_sl_outer, text="Candle SL / Target",
                 bg="#252525", fg="#ffd740",
                 font=("Segoe UI", 10, "bold")).grid(row=0, column=0, columnspan=3, sticky="w")

        tk.Label(self.candle_sl_outer, text="Mode",
                 bg="#252525", fg="white").grid(row=1, column=0, sticky="w", pady=(4, 2))
        self.candle_sl_mode_combo = ttk.Combobox(
            self.candle_sl_outer, textvariable=self.candle_sl_mode_var,
            values=["points", "prev_ohlc", "pct_entry", "swing_low"],
            state="readonly", width=12)
        self.candle_sl_mode_combo.grid(row=1, column=1, padx=8, sticky="w")
        self.candle_sl_mode_combo.bind("<<ComboboxSelected>>", lambda e: self._on_candle_sl_mode_change())

        tk.Label(self.candle_sl_outer, text="Candle TF",
                 bg="#252525", fg="white").grid(row=2, column=0, sticky="w", pady=2)
        ttk.Combobox(self.candle_sl_outer, textvariable=self.sl_candle_tf_var,
                     values=["1min", "3min", "5min", "15min"],
                     state="readonly", width=8
                     ).grid(row=2, column=1, padx=8, sticky="w")

        # Sub-frame: prev_ohlc
        self.candle_sl_ohlc_frame = tk.Frame(self.candle_sl_outer, bg="#252525")
        self.candle_sl_ohlc_frame.grid(row=3, column=0, columnspan=3, sticky="w", pady=2)
        tk.Label(self.candle_sl_ohlc_frame, text="SL Field",
                 bg="#252525", fg="white", width=9, anchor="w").grid(row=0, column=0)
        ttk.Combobox(self.candle_sl_ohlc_frame, textvariable=self.sl_ohlc_field_var,
                     values=["open", "high", "low", "close"],
                     state="readonly", width=7
                     ).grid(row=0, column=1, padx=6)
        tk.Label(self.candle_sl_ohlc_frame, text="Tgt Field",
                 bg="#252525", fg="white", width=9, anchor="w").grid(row=1, column=0, pady=3)
        ttk.Combobox(self.candle_sl_ohlc_frame, textvariable=self.target_ohlc_field_var,
                     values=["open", "high", "low", "close"],
                     state="readonly", width=7
                     ).grid(row=1, column=1, padx=6)

        # Sub-frame: pct_entry
        self.candle_sl_pct_frame = tk.Frame(self.candle_sl_outer, bg="#252525")
        self.candle_sl_pct_frame.grid(row=3, column=0, columnspan=3, sticky="w", pady=2)
        tk.Label(self.candle_sl_pct_frame, text="SL %",
                 bg="#252525", fg="white", width=9, anchor="w").grid(row=0, column=0)
        tk.Entry(self.candle_sl_pct_frame, textvariable=self.sl_pct_entry_var,
                 width=8, bg="#1e1e1e", fg="white").grid(row=0, column=1, padx=6)
        tk.Label(self.candle_sl_pct_frame, text="of entry price",
                 bg="#252525", fg="#888888", font=("Segoe UI", 8)).grid(row=0, column=2)
        tk.Label(self.candle_sl_pct_frame, text="Target %",
                 bg="#252525", fg="white", width=9, anchor="w").grid(row=1, column=0, pady=3)
        tk.Entry(self.candle_sl_pct_frame, textvariable=self.target_pct_entry_var,
                 width=8, bg="#1e1e1e", fg="white").grid(row=1, column=1, padx=6)
        tk.Label(self.candle_sl_pct_frame, text="of entry price",
                 bg="#252525", fg="#888888", font=("Segoe UI", 8)).grid(row=1, column=2)

        # Sub-frame: swing_low
        self.candle_sl_swing_frame = tk.Frame(self.candle_sl_outer, bg="#252525")
        self.candle_sl_swing_frame.grid(row=3, column=0, columnspan=3, sticky="w", pady=2)
        tk.Label(self.candle_sl_swing_frame, text="Lookback",
                 bg="#252525", fg="white", width=9, anchor="w").grid(row=0, column=0)
        tk.Spinbox(self.candle_sl_swing_frame, textvariable=self.swing_lookback_var,
                   from_=1, to=50, width=6,
                   bg="#1e1e1e", fg="white", buttonbackground="#37474f"
                   ).grid(row=0, column=1, padx=6)
        tk.Label(self.candle_sl_swing_frame, text="candles",
                 bg="#252525", fg="#888888", font=("Segoe UI", 8)).grid(row=0, column=2)

        # ── Rule Builder (visible only for RULE_BUILDER mode) ─
        self.rule_builder_frame = tk.Frame(left_frame, bg="#1e2233", padx=12, pady=10)
        # header
        tk.Label(self.rule_builder_frame, text="Rule Builder Entry",
                 bg="#1e2233", fg="#ffd740",
                 font=("Segoe UI", 10, "bold")).pack(anchor="w")
        # logic selector
        logic_row = tk.Frame(self.rule_builder_frame, bg="#1e2233")
        logic_row.pack(anchor="w", pady=(4, 2))
        tk.Label(logic_row, text="Match:", bg="#1e2233", fg="#aaaaaa",
                 font=("Segoe UI", 8)).pack(side="left", padx=(0, 6))
        tk.Radiobutton(logic_row, text="ALL (AND)", variable=self.rule_logic_var,
                       value="AND", bg="#1e2233", fg="white", selectcolor="#1e2233",
                       activebackground="#1e2233",
                       font=("Segoe UI", 8)).pack(side="left", padx=(0, 8))
        tk.Radiobutton(logic_row, text="ANY (OR)", variable=self.rule_logic_var,
                       value="OR", bg="#1e2233", fg="white", selectcolor="#1e2233",
                       activebackground="#1e2233",
                       font=("Segoe UI", 8)).pack(side="left")
        # conditions container
        self._rule_rows = []   # list of condition dicts
        self.rule_cond_frame = tk.Frame(self.rule_builder_frame, bg="#1e2233")
        self.rule_cond_frame.pack(anchor="w", fill="x", pady=4)
        # Add condition button
        tk.Button(self.rule_builder_frame, text="+ Add Condition",
                  command=self._add_rule_condition_row,
                  bg="#263238", fg="#00e676",
                  font=("Segoe UI", 8, "bold"),
                  relief="flat", padx=6).pack(anchor="w", pady=(4, 0))

        # ── Pinbar Trade Settings (shown when Spot 15m indicators are added) ─
        self.pinbar_settings_frame = tk.Frame(
            self.rule_builder_frame, bg="#1a2a1a", padx=8, pady=6,
            relief="groove", bd=1)
        tk.Label(self.pinbar_settings_frame,
                 text="Pinbar Trade Settings",
                 bg="#1a2a1a", fg="#ffd740",
                 font=("Segoe UI", 8, "bold")).pack(anchor="w")
        tk.Checkbutton(self.pinbar_settings_frame,
                       text="Auto-select ATM from Pinbar High",
                       variable=self.pinbar_auto_atm_var,
                       bg="#1a2a1a", fg="#cccccc", selectcolor="#1a2a1a",
                       font=("Segoe UI", 8),
                       activebackground="#1a2a1a").pack(anchor="w", pady=(2, 0))
        lb_row = tk.Frame(self.pinbar_settings_frame, bg="#1a2a1a")
        lb_row.pack(anchor="w", pady=2)
        tk.Label(lb_row, text="Downtrend lookback:",
                 bg="#1a2a1a", fg="#aaaaaa", font=("Segoe UI", 8)).pack(side="left")
        tk.Spinbox(lb_row, textvariable=self.pinbar_lookback_var,
                   from_=2, to=20, width=4,
                   bg="#1e1e1e", fg="white",
                   buttonbackground="#37474f").pack(side="left", padx=4)
        tk.Label(lb_row, text="candles",
                 bg="#1a2a1a", fg="#666666", font=("Segoe UI", 8)).pack(side="left")
        rr_row = tk.Frame(self.pinbar_settings_frame, bg="#1a2a1a")
        rr_row.pack(anchor="w", pady=2)
        tk.Label(rr_row, text="R:R ratio:",
                 bg="#1a2a1a", fg="#aaaaaa", font=("Segoe UI", 8)).pack(side="left")
        tk.Entry(rr_row, textvariable=self.pinbar_rr_var,
                 width=5, bg="#1e1e1e", fg="white",
                 insertbackground="white").pack(side="left", padx=4)
        tk.Label(rr_row, text="(target = N × SL)",
                 bg="#1a2a1a", fg="#666666", font=("Segoe UI", 8)).pack(side="left")

        self._on_entry_mode_change()   # set initial visibility

        # ── Trade Management ──────────────────────────────────
        tsl_frame = tk.Frame(left_frame, bg="#2b2b2b", padx=15, pady=15)
        tsl_frame.pack(pady=10, fill="x")
        tk.Label(tsl_frame, text="Trade Management",
                 bg="#2b2b2b", fg="#00e676",
                 font=("Segoe UI", 11, "bold")).pack(anchor="w")
        tk.Checkbutton(tsl_frame, text="Enable Trailing Stop Loss",
                       variable=self.enable_tsl_var,
                       bg="#2b2b2b", fg="white",
                       selectcolor="#2b2b2b").pack(anchor="w", pady=5)
        row = tk.Frame(tsl_frame, bg="#2b2b2b")
        row.pack(anchor="w")
        tk.Label(row, text="TSL Step",
                 bg="#2b2b2b", fg="white").pack(side="left")
        tk.Entry(row, textvariable=self.tsl_step_var,
                 width=10, bg="#1e1e1e",
                 fg="white").pack(side="left", padx=10)

        # ── Gamma Expansion Override ──────────────────────────
        tk.Frame(tsl_frame, bg="#555555", height=1).pack(fill="x", pady=8)
        tk.Label(tsl_frame, text="Gamma Expansion Override",
                 bg="#2b2b2b", fg="#ffd740",
                 font=("Segoe UI", 10, "bold")).pack(anchor="w")
        tk.Label(tsl_frame, text="Runs GExp detector independently of quant filter state",
                 bg="#2b2b2b", fg="#888888",
                 font=("Segoe UI", 8)).pack(anchor="w")
        tk.Checkbutton(tsl_frame, text="Enable GExp Override",
                       variable=self.gexp_override_var,
                       bg="#2b2b2b", fg="#ffd740", selectcolor="#2b2b2b",
                       command=self._toggle_gexp_override_ui
                       ).pack(anchor="w", pady=(5, 2))

        method_row = tk.Frame(tsl_frame, bg="#2b2b2b")
        method_row.pack(anchor="w")
        for txt, val in [("Approach 1  (% SL + R:R Target)", "approach1"),
                         ("Approach 2  (TSL — uncapped)",     "approach2")]:
            tk.Radiobutton(method_row, text=txt,
                           variable=self.gexp_method_var, value=val,
                           bg="#2b2b2b", fg="white", selectcolor="#2b2b2b",
                           command=self._toggle_gexp_override_ui
                           ).pack(anchor="w")

        self.gexp_a1_frame = tk.Frame(tsl_frame, bg="#2b2b2b")
        self.gexp_a1_frame.pack(anchor="w", pady=3)
        tk.Label(self.gexp_a1_frame, text="SL %:",
                 bg="#2b2b2b", fg="white", width=10,
                 anchor="w").grid(row=0, column=0)
        tk.Entry(self.gexp_a1_frame, textvariable=self.gexp_sl_pct_var,
                 width=8, bg="#1e1e1e",
                 fg="white").grid(row=0, column=1, padx=5)
        tk.Label(self.gexp_a1_frame, text="of entry price",
                 bg="#2b2b2b", fg="#888888",
                 font=("Segoe UI", 8)).grid(row=0, column=2)
        tk.Label(self.gexp_a1_frame, text="R:R Ratio:",
                 bg="#2b2b2b", fg="white", width=10,
                 anchor="w").grid(row=1, column=0, pady=3)
        tk.Entry(self.gexp_a1_frame, textvariable=self.gexp_rr_var,
                 width=8, bg="#1e1e1e",
                 fg="white").grid(row=1, column=1, padx=5)
        tk.Label(self.gexp_a1_frame, text="reward : risk",
                 bg="#2b2b2b", fg="#888888",
                 font=("Segoe UI", 8)).grid(row=1, column=2)

        self.gexp_a2_frame = tk.Frame(tsl_frame, bg="#2b2b2b")
        self.gexp_a2_frame.pack(anchor="w", pady=3)
        tk.Label(self.gexp_a2_frame, text="GExp TSL Step:",
                 bg="#2b2b2b", fg="white", width=13,
                 anchor="w").grid(row=0, column=0)
        tk.Entry(self.gexp_a2_frame, textvariable=self.gexp_tsl_step_var,
                 width=8, bg="#1e1e1e",
                 fg="white").grid(row=0, column=1, padx=5)
        tk.Label(self.gexp_a2_frame, text="points to trail",
                 bg="#2b2b2b", fg="#888888",
                 font=("Segoe UI", 8)).grid(row=0, column=2)
        self._toggle_gexp_override_ui()

        # ── Strike Selection Mode ─────────────────────────────
        strike_mode_frame = tk.Frame(left_frame, bg="#2b2b2b",
                                     padx=15, pady=15)
        strike_mode_frame.pack(pady=10, fill="x")
        self.strike_panel_container = tk.Frame(left_frame, bg="#1e1e1e")
        self.strike_panel_container.pack(pady=10, fill="x")

        tk.Label(strike_mode_frame, text="Strike Selection Mode",
                 bg="#2b2b2b", fg="#00e676",
                 font=("Segoe UI", 11, "bold")).pack(anchor="w")
        for txt, val in [("Legacy (± Gap)", "LEGACY"),
                         ("ATM Round Only", "ROUND"),
                         ("Relative Offsets (Research)", "RELATIVE"),
                         ("Custom Range", "CUSTOM_RANGE")]:
            tk.Radiobutton(strike_mode_frame, text=txt,
                           variable=self.strike_mode_var, value=val,
                           command=self.update_gap_controls,
                           bg="#2b2b2b", fg="white",
                           selectcolor="#2b2b2b").pack(anchor="w")

        # Directional frame
        self.directional_frame = tk.Frame(self.strike_panel_container,
                                          bg="#2b2b2b", padx=15, pady=15)
        self.directional_frame.pack(pady=10, fill="x")
        tk.Label(self.directional_frame, text="Directional Strike Selection",
                 bg="#2b2b2b", fg="#00e676",
                 font=("Segoe UI", 11, "bold")).pack(anchor="w")
        self.directional_vars = {}
        for level in ["ATM", "+50", "-50", "+100", "-100", "+200", "-200"]:
            row = tk.Frame(self.directional_frame, bg="#2b2b2b")
            row.pack(anchor="w")
            tk.Label(row, text=level, width=6,
                     bg="#2b2b2b", fg="white").pack(side="left")
            ce_var = tk.BooleanVar(value=(level == "ATM"))
            pe_var = tk.BooleanVar(value=(level == "ATM"))
            tk.Checkbutton(row, text="CE", variable=ce_var,
                           bg="#2b2b2b", fg="white",
                           selectcolor="#2b2b2b").pack(side="left")
            tk.Checkbutton(row, text="PE", variable=pe_var,
                           bg="#2b2b2b", fg="white",
                           selectcolor="#2b2b2b").pack(side="left")
            self.directional_vars[level] = {"CE": ce_var, "PE": pe_var}

        # Legacy frame
        self.legacy_frame = tk.Frame(self.strike_panel_container,
                                     bg="#2b2b2b", padx=15, pady=15)
        self.legacy_frame.pack(pady=10, fill="x")
        tk.Label(self.legacy_frame, text="Legacy Strike Gaps",
                 bg="#2b2b2b", fg="#00e676",
                 font=("Segoe UI", 11, "bold")).pack(anchor="w")
        self.legacy_gap_vars = {}
        for g in ["ATM", "+1", "-1", "+2", "-2"]:
            var = tk.BooleanVar(value=True)
            r   = tk.Frame(self.legacy_frame, bg="#2b2b2b")
            r.pack(anchor="w")
            tk.Checkbutton(r, text=g, variable=var,
                           bg="#2b2b2b", fg="white",
                           selectcolor="#2b2b2b").pack(side="left")
            self.legacy_gap_vars[g] = var

        # Custom Range frame
        self.custom_range_frame = tk.Frame(self.strike_panel_container,
                                           bg="#2b2b2b", padx=15, pady=15)
        self.custom_range_frame.pack(pady=10, fill="x")
        tk.Label(self.custom_range_frame, text="Custom ATM Range",
                 bg="#2b2b2b", fg="#00e676",
                 font=("Segoe UI", 11, "bold")).pack(anchor="w")
        tk.Label(self.custom_range_frame,
                 text="Point offsets relative to ATM  (e.g. From = -200, To = +100)",
                 bg="#2b2b2b", fg="#888888",
                 font=("Segoe UI", 8)).pack(anchor="w", pady=(0, 6))

        _cr_row1 = tk.Frame(self.custom_range_frame, bg="#2b2b2b")
        _cr_row1.pack(anchor="w", pady=2)
        tk.Label(_cr_row1, text="From ATM:", width=10, anchor="w",
                 bg="#2b2b2b", fg="white").pack(side="left")
        tk.Entry(_cr_row1, textvariable=self.custom_range_from_var, width=8,
                 bg="#1e1e1e", fg="white", insertbackground="white").pack(side="left", padx=4)

        _cr_row2 = tk.Frame(self.custom_range_frame, bg="#2b2b2b")
        _cr_row2.pack(anchor="w", pady=2)
        tk.Label(_cr_row2, text="To ATM:", width=10, anchor="w",
                 bg="#2b2b2b", fg="white").pack(side="left")
        tk.Entry(_cr_row2, textvariable=self.custom_range_to_var, width=8,
                 bg="#1e1e1e", fg="white", insertbackground="white").pack(side="left", padx=4)

        _cr_row3 = tk.Frame(self.custom_range_frame, bg="#2b2b2b")
        _cr_row3.pack(anchor="w", pady=(6, 0))
        tk.Checkbutton(_cr_row3, text="CE", variable=self.custom_range_ce_var,
                       bg="#2b2b2b", fg="white",
                       selectcolor="#2b2b2b").pack(side="left")
        tk.Checkbutton(_cr_row3, text="PE", variable=self.custom_range_pe_var,
                       bg="#2b2b2b", fg="white",
                       selectcolor="#2b2b2b").pack(side="left")

        # ── Multi-Strategy Builder ────────────────────────────
        strat_outer = tk.Frame(left_frame, bg="#1e1e1e")
        strat_outer.pack(pady=5, fill="x")

        strat_header = tk.Frame(strat_outer, bg="#2b2b2b", padx=15, pady=10)
        strat_header.pack(fill="x")
        tk.Label(strat_header, text="📋  Strategy Builder",
                 bg="#2b2b2b", fg="#00bcd4",
                 font=("Segoe UI", 11, "bold")).pack(side="left")
        tk.Button(strat_header, text="+ Save Current as Strategy",
                  bg="#00695c", fg="white",
                  command=self._save_current_as_strategy).pack(side="right", padx=5)
        tk.Button(strat_header, text="🗑 Clear All",
                  bg="#b71c1c", fg="white",
                  command=self._clear_all_strategies).pack(side="right", padx=5)

        tk.Label(strat_outer,
                 text="Save multiple parameter sets above. "
                      "All saved strategies run simultaneously.",
                 bg="#1e1e1e", fg="#888888",
                 font=("Segoe UI", 8), wraplength=500,
                 justify="left").pack(anchor="w", padx=15, pady=(2, 4))

        self.strat_list_frame = tk.Frame(strat_outer, bg="#1a1a1a",
                                         padx=10, pady=6)
        self.strat_list_frame.pack(fill="x", padx=5)

        # ── Trade Mode ────────────────────────────────────────
        self.mode_frame_ref = tk.Frame(left_frame, bg="#2b2b2b",
                                       padx=15, pady=15)
        mode_frame = self.mode_frame_ref
        mode_frame.pack(pady=10, fill="x")
        tk.Label(mode_frame, text="Trade Mode",
                 bg="#2b2b2b", fg="#00e676",
                 font=("Segoe UI", 12, "bold")).pack(anchor="w")
        for txt, val, fg_c in [("Paper", "Paper", "white"),
                                ("Live",  "Live",  "#ff5252")]:
            tk.Radiobutton(mode_frame, text=txt,
                           variable=self.trade_mode_var, value=val,
                           bg="#2b2b2b", fg=fg_c, selectcolor="#2b2b2b",
                           command=self._on_broker_toggle).pack(anchor="w")

        # (Entry Mode moved to index_frame — alongside Index / Expiry)

        # ── Broker Selection (Live Trading) ──────────────────
        self.broker_frame = tk.Frame(left_frame, bg="#1a1a2e",
                                     padx=15, pady=12,
                                     highlightbackground="#ff9800",
                                     highlightthickness=1)
        # Broker frame starts hidden — shown only when Live mode is selected

        tk.Label(self.broker_frame,
                 text="🏦  Broker Selection  (Live Trading)",
                 bg="#1a1a2e", fg="#ff9800",
                 font=("Segoe UI", 10, "bold")).pack(anchor="w")
        tk.Label(self.broker_frame,
                 text="Login status for each broker. "
                      "Use the Login selector above to authenticate each broker.",
                 bg="#1a1a2e", fg="#666688",
                 font=("Segoe UI", 8)).pack(anchor="w", pady=(0, 6))

        # ── Angel One row ─────────────────────────────────────
        angel_row = tk.Frame(self.broker_frame, bg="#1a1a2e")
        angel_row.pack(anchor="w", fill="x", pady=1)
        tk.Label(angel_row, text="Angel One", bg="#1a1a2e", fg="#00e676",
                 font=("Segoe UI", 9, "bold"), width=9, anchor="w").pack(side="left")
        self.angel_broker_indicator = tk.Label(
            angel_row, text="  ●  Not Logged In",
            bg="#1a1a2e", fg="#555555", font=("Segoe UI", 8), width=16, anchor="w")
        self.angel_broker_indicator.pack(side="left", padx=(2, 6))
        self.angel_enable_chk = tk.Checkbutton(
            angel_row, text="Enable", variable=self.angel_enabled,
            bg="#1a1a2e", fg="#aaaaaa", selectcolor="#1a1a2e",
            font=("Segoe UI", 8), activebackground="#1a1a2e")
        self.angel_logout_btn = tk.Button(
            angel_row, text="Logout", command=self._logout_angel,
            bg="#37474f", fg="#ff5252", font=("Segoe UI", 7, "bold"),
            relief="flat", padx=5, pady=1)

        # ── Kotak Neo row ──────────────────────────────────────
        kotak_row = tk.Frame(self.broker_frame, bg="#1a1a2e")
        kotak_row.pack(anchor="w", fill="x", pady=1)
        tk.Label(kotak_row, text="Kotak Neo", bg="#1a1a2e", fg="#ff9800",
                 font=("Segoe UI", 9, "bold"), width=9, anchor="w").pack(side="left")
        self.kotak_broker_indicator = tk.Label(
            kotak_row, text="  ●  Not Logged In",
            bg="#1a1a2e", fg="#555555", font=("Segoe UI", 8), width=16, anchor="w")
        self.kotak_broker_indicator.pack(side="left", padx=(2, 6))
        self.kotak_enable_chk = tk.Checkbutton(
            kotak_row, text="Enable", variable=self.kotak_enabled,
            bg="#1a1a2e", fg="#aaaaaa", selectcolor="#1a1a2e",
            font=("Segoe UI", 8), activebackground="#1a1a2e")
        self.kotak_logout_btn = tk.Button(
            kotak_row, text="Logout", command=self._logout_kotak,
            bg="#37474f", fg="#ff5252", font=("Segoe UI", 7, "bold"),
            relief="flat", padx=5, pady=1)

        # ── Dhan HQ row ────────────────────────────────────────
        dhan_row = tk.Frame(self.broker_frame, bg="#1a1a2e")
        dhan_row.pack(anchor="w", fill="x", pady=1)
        tk.Label(dhan_row, text="Dhan HQ", bg="#1a1a2e", fg="#29b6f6",
                 font=("Segoe UI", 9, "bold"), width=9, anchor="w").pack(side="left")
        self.dhan_broker_indicator = tk.Label(
            dhan_row, text="  ●  Not Logged In",
            bg="#1a1a2e", fg="#555555", font=("Segoe UI", 8), width=16, anchor="w")
        self.dhan_broker_indicator.pack(side="left", padx=(2, 6))
        self.dhan_enable_chk = tk.Checkbutton(
            dhan_row, text="Enable", variable=self.dhan_enabled,
            bg="#1a1a2e", fg="#aaaaaa", selectcolor="#1a1a2e",
            font=("Segoe UI", 8), activebackground="#1a1a2e")
        self.dhan_logout_btn = tk.Button(
            dhan_row, text="Logout", command=self._logout_dhan,
            bg="#37474f", fg="#ff5252", font=("Segoe UI", 7, "bold"),
            relief="flat", padx=5, pady=1)

        # Add Account button for copy trading
        add_acct_row = tk.Frame(self.broker_frame, bg="#1a1a2e")
        add_acct_row.pack(anchor="w", pady=(4, 0))
        tk.Button(
            add_acct_row, text="+ Add Account",
            command=self.show_add_account_popup,
            bg="#263238", fg="#ffd740",
            font=("Segoe UI", 8, "bold"),
            relief="flat", padx=6).pack(side="left")

        self.sub_acct_label = tk.Label(
            self.broker_frame, text="",
            bg="#1a1a2e", fg="#aaaaaa", font=("Segoe UI", 8, "italic"))
        self.sub_acct_label.pack(anchor="w", pady=(4, 0))

        # (Data Feed selector moved to top bar — WebSocket combo + Connect button)

        # Broker selection warning label (shown when none selected)
        self.broker_warn_label = tk.Label(
            self.broker_frame,
            text="⚠️  Select at least one broker for Live trading.",
            bg="#1a1a2e", fg="#ff5252",
            font=("Segoe UI", 8, "italic"))
        # only shown when needed

        # ── Output Folder ─────────────────────────────────────
        folder_frame = tk.Frame(left_frame, bg="#2b2b2b", padx=15, pady=15)
        folder_frame.pack(pady=10, fill="x")
        tk.Button(folder_frame, text="Select Output Folder",
                  command=self.select_output_folder).pack(anchor="w")
        self.folder_label = tk.Label(folder_frame,
                                     text=self.output_folder.get(),
                                     bg="#2b2b2b", fg="#00bcd4")
        self.folder_label.pack(anchor="w")

        # ── Start / Stop ─────────────────────────────────────
        control_frame = tk.Frame(left_frame, bg="#1e1e1e")
        control_frame.pack(pady=10)
        self.start_btn = tk.Button(control_frame, text="Start Bot",
                                   command=self.start_bot)
        self.start_btn.pack(side="left", padx=10)
        self.start_indicator = tk.Label(control_frame, text="●",
                                        fg="red", bg="#1e1e1e")
        self.start_indicator.pack(side="left")
        self.stop_btn = tk.Button(control_frame, text="Stop Bot",
                                  command=self.stop_bot)
        self.stop_btn.pack(side="left", padx=10)

        # ── Log Box ───────────────────────────────────────────
        log_frame = tk.Frame(left_frame, bg="#1e1e1e")
        log_frame.pack(pady=10, fill="x")
        self.log_box = tk.Text(log_frame, height=8, bg="#121212",
                               fg="#00e676", wrap="word")
        log_scroll = tk.Scrollbar(log_frame, command=self.log_box.yview)
        self.log_box.configure(yscrollcommand=log_scroll.set)
        self.log_box.pack(side="left", fill="both", expand=True)
        log_scroll.pack(side="right", fill="y")

        # ── RIGHT — Market LTP ────────────────────────────────
        self.ltp_font   = ("Segoe UI", 13, "bold")
        market_frame = tk.Frame(right_frame, bg="#2e3b4e",
                                padx=15, pady=15)
        market_frame.pack(pady=10, fill="x")
        tk.Label(market_frame, text="Market LTP", bg="#2e3b4e",
                 fg="#00bcd4",
                 font=("Segoe UI", 14, "bold")).pack(pady=5)
        self.market_ltp_labels = {}
        self.market_change_labels = {}   # sym → (pts_lbl, pct_lbl, arrow_lbl)
        _sym_display = {
            "NIFTY":     ("NIFTY 50",    "INDEX"),
            "BANKNIFTY": ("NIFTY BANK",  "INDEX"),
            "SENSEX":    ("SENSEX",      "INDEX"),
            "CRUDEOIL":  ("CRUDEOIL",    "FUTURES"),
        }
        for sym in ["NIFTY", "BANKNIFTY", "SENSEX", "CRUDEOIL"]:
            disp_name, disp_tag = _sym_display[sym]
            r = tk.Frame(market_frame, bg="#2e3b4e")
            r.pack(fill="x", pady=5)

            # Left — symbol name + tag
            left = tk.Frame(r, bg="#2e3b4e")
            left.pack(side="left")
            tk.Label(left, text=disp_name, bg="#2e3b4e", fg="white",
                     font=("Segoe UI", 11, "bold")).pack(side="left")
            tk.Label(left, text=f" {disp_tag}", bg="#2e3b4e", fg="#888888",
                     font=("Segoe UI", 8)).pack(side="left", padx=(3, 0))

            # Right — points | pct% | arrow | LTP
            right = tk.Frame(r, bg="#2e3b4e")
            right.pack(side="right")

            ltp_lbl = tk.Label(right, text="--", bg="#2e3b4e", fg="#ffffff",
                               font=("Segoe UI", 11, "bold"))
            ltp_lbl.pack(side="right")

            arrow_lbl = tk.Label(right, text="", bg="#2e3b4e", fg="#aaaaaa",
                                 font=("Segoe UI", 10))
            arrow_lbl.pack(side="right", padx=(4, 6))

            pct_lbl = tk.Label(right, text="", bg="#2e3b4e", fg="#aaaaaa",
                               font=("Segoe UI", 9))
            pct_lbl.pack(side="right", padx=(0, 4))

            pts_lbl = tk.Label(right, text="", bg="#2e3b4e", fg="#aaaaaa",
                               font=("Segoe UI", 9))
            pts_lbl.pack(side="right", padx=(0, 4))

            self.market_ltp_labels[sym] = ltp_lbl
            self.market_change_labels[sym] = (pts_lbl, pct_lbl, arrow_lbl)

        # ── RIGHT — Option Chain ──────────────────────────────
        oc_outer = tk.Frame(right_frame, bg="#1a1a2e",
                            padx=10, pady=10,
                            highlightbackground="#ffd740",
                            highlightthickness=1)
        oc_outer.pack(pady=10, fill="x")

        # Header row
        oc_header_row = tk.Frame(oc_outer, bg="#1a1a2e")
        oc_header_row.pack(fill="x", pady=(0, 4))
        tk.Label(oc_header_row, text="📊 Option Chain",
                 bg="#1a1a2e", fg="#ffd740",
                 font=("Segoe UI", 11, "bold")).pack(side="left")
        tk.Button(oc_header_row, text="🔄 Refresh",
                  bg="#37474f", fg="white",
                  font=("Segoe UI", 8),
                  command=self.refresh_option_chain).pack(side="right")

        # OC feed label — shows which broker is driving live data (set by Data Feed dropdown)
        tk.Label(oc_header_row, text="Feed:",
                 bg="#1a1a2e", fg="#888888",
                 font=("Segoe UI", 8)).pack(side="right", padx=(0, 4))
        self.oc_feed_label = tk.Label(
            oc_header_row, textvariable=self.data_feed_broker_var,
            bg="#1a1a2e", fg="#00e676", font=("Segoe UI", 8, "bold"))
        self.oc_feed_label.pack(side="right", padx=(0, 6))

        # Column headers
        oc_col_hdr = tk.Frame(oc_outer, bg="#263238")
        oc_col_hdr.pack(fill="x")
        oc_col_hdr.grid_columnconfigure(0, weight=2)
        oc_col_hdr.grid_columnconfigure(1, weight=3)
        oc_col_hdr.grid_columnconfigure(2, weight=2)
        for col_i, (txt, anchor) in enumerate([
                ("CE LTP", "e"), ("Strike", "center"), ("PE LTP", "w")]):
            tk.Label(oc_col_hdr, text=txt, bg="#263238",
                     fg="#90a4ae", font=("Segoe UI", 8, "bold"),
                     anchor=anchor).grid(row=0, column=col_i,
                                         sticky="ew", padx=4, pady=2)

        # Scrollable chain rows
        oc_canvas_frame = tk.Frame(oc_outer, bg="#1a1a2e")
        oc_canvas_frame.pack(fill="x")
        self.oc_canvas = tk.Canvas(oc_canvas_frame, bg="#1a1a2e",
                                   height=300, highlightthickness=0)
        oc_scroll = tk.Scrollbar(oc_canvas_frame, orient="vertical",
                                 command=self.oc_canvas.yview)
        self.oc_inner = tk.Frame(self.oc_canvas, bg="#1a1a2e")
        _oc_win = self.oc_canvas.create_window((0, 0), window=self.oc_inner, anchor="nw")
        self.oc_inner.bind("<Configure>",
            lambda e: self.oc_canvas.configure(
                scrollregion=self.oc_canvas.bbox("all")))
        # Stretch oc_inner to canvas width so grid columns align with header
        self.oc_canvas.bind("<Configure>",
            lambda e: self.oc_canvas.itemconfig(_oc_win, width=e.width))
        self.oc_canvas.configure(yscrollcommand=oc_scroll.set)
        self.oc_canvas.pack(side="left", fill="both", expand=True)
        oc_scroll.pack(side="right", fill="y")

        # Redirect global mousewheel to OC canvas while hovering
        self._bind_panel_scroll(oc_canvas_frame, self.oc_canvas)

        # Empty state label (shown before Refresh is clicked)
        self.oc_empty_label = tk.Label(
            self.oc_inner,
            text="Load Master then click 🔄 Refresh",
            bg="#1a1a2e", fg="#555577",
            font=("Segoe UI", 8, "italic"))
        self.oc_empty_label.pack(pady=10)

        # ── Action bar (below chain table) ────────────────────
        oc_action_bar = tk.Frame(oc_outer, bg="#1e2a3e",
                                 padx=8, pady=8,
                                 highlightbackground="#37474f",
                                 highlightthickness=1)
        oc_action_bar.pack(fill="x", pady=(6, 0))

        # Selected strike display
        self.oc_sel_label = tk.Label(
            oc_action_bar,
            text="No strike selected",
            bg="#1e2a3e", fg="#888888",
            font=("Segoe UI", 9, "italic"))
        self.oc_sel_label.pack(anchor="w", pady=(0, 6))

        # BUY / SELL radio + Lots + Add button in one row
        oc_ctrl_row = tk.Frame(oc_action_bar, bg="#1e2a3e")
        oc_ctrl_row.pack(fill="x")

        tk.Radiobutton(oc_ctrl_row, text="BUY",
                       variable=self.oc_action_var, value="BUY",
                       bg="#1e2a3e", fg="#00e676",
                       selectcolor="#1e2a3e",
                       font=("Segoe UI", 9, "bold"),
                       activebackground="#1e2a3e").pack(side="left")
        tk.Radiobutton(oc_ctrl_row, text="SELL",
                       variable=self.oc_action_var, value="SELL",
                       bg="#1e2a3e", fg="#ff5252",
                       selectcolor="#1e2a3e",
                       font=("Segoe UI", 9, "bold"),
                       activebackground="#1e2a3e").pack(side="left", padx=(4, 12))

        tk.Label(oc_ctrl_row, text="Lots:",
                 bg="#1e2a3e", fg="white",
                 font=("Segoe UI", 9)).pack(side="left")
        tk.Spinbox(oc_ctrl_row, textvariable=self.oc_lots_var,
                   from_=1, to=50, width=4,
                   bg="#263238", fg="white",
                   buttonbackground="#37474f",
                   font=("Segoe UI", 9)).pack(side="left", padx=4)

        self.oc_add_btn = tk.Button(
            oc_ctrl_row, text="➕ Add to Bot",
            bg="#00695c", fg="white",
            font=("Segoe UI", 9, "bold"),
            command=self.add_oc_strike)
        self.oc_add_btn.pack(side="left", padx=(10, 0))

        # ── Manual Trade Entry Panel ──────────────────────────
        oc_trade_bar = tk.Frame(oc_action_bar, bg="#1e2a3e")
        oc_trade_bar.pack(fill="x", pady=(6, 0))

        tk.Frame(oc_trade_bar, bg="#37474f", height=1).pack(fill="x", pady=(0, 5))

        # Row 1 — Market / Limit selector + price
        oc_order_row = tk.Frame(oc_trade_bar, bg="#1e2a3e")
        oc_order_row.pack(anchor="w")
        tk.Radiobutton(oc_order_row, text="Market",
                       variable=self.manual_order_type_var, value="MARKET",
                       bg="#1e2a3e", fg="white", selectcolor="#1e2a3e",
                       font=("Segoe UI", 9),
                       command=self._toggle_limit_entry,
                       activebackground="#1e2a3e").pack(side="left")
        tk.Radiobutton(oc_order_row, text="Limit",
                       variable=self.manual_order_type_var, value="LIMIT",
                       bg="#1e2a3e", fg="#ffd740", selectcolor="#1e2a3e",
                       font=("Segoe UI", 9),
                       command=self._toggle_limit_entry,
                       activebackground="#1e2a3e").pack(side="left", padx=(4, 8))
        tk.Label(oc_order_row, text="Price:", bg="#1e2a3e", fg="#aaaaaa",
                 font=("Segoe UI", 8)).pack(side="left")
        self.manual_limit_entry = tk.Entry(
            oc_order_row, textvariable=self.manual_limit_price_var,
            width=7, bg="#1e1e1e", fg="white",
            insertbackground="white", state="disabled",
            disabledbackground="#111111", disabledforeground="#555555",
            font=("Segoe UI", 9))
        self.manual_limit_entry.pack(side="left", padx=4)

        # Row 2 — SL Pts + Target Pts
        oc_sltgt_row = tk.Frame(oc_trade_bar, bg="#1e2a3e")
        oc_sltgt_row.pack(anchor="w", pady=(4, 0))
        tk.Label(oc_sltgt_row, text="SL Pts:", bg="#1e2a3e", fg="#ff5252",
                 font=("Segoe UI", 8)).pack(side="left")
        tk.Entry(oc_sltgt_row, textvariable=self.manual_sl_pts_var,
                 width=6, bg="#1e1e1e", fg="#ff5252",
                 insertbackground="white",
                 font=("Segoe UI", 9)).pack(side="left", padx=(2, 10))
        tk.Label(oc_sltgt_row, text="Tgt Pts:", bg="#1e2a3e", fg="#00e676",
                 font=("Segoe UI", 8)).pack(side="left")
        tk.Entry(oc_sltgt_row, textvariable=self.manual_tgt_pts_var,
                 width=6, bg="#1e1e1e", fg="#00e676",
                 insertbackground="white",
                 font=("Segoe UI", 9)).pack(side="left", padx=2)

        # Row 3 — Place Trade button
        tk.Button(oc_trade_bar, text="🚀  Place Trade Now",
                  bg="#1565c0", fg="white",
                  font=("Segoe UI", 9, "bold"),
                  relief="flat", cursor="hand2",
                  command=self.place_manual_trade
                  ).pack(anchor="w", pady=(6, 2))

        # ── RIGHT — Strike LTP ────────────────────────────────
        self.strike_frame = tk.Frame(right_frame, bg="#2e3b4e",
                                     padx=15, pady=10)
        self.strike_frame.pack(pady=(10, 0), fill="x")
        tk.Label(self.strike_frame, text="Strike LTP", bg="#2e3b4e",
                 fg="#00bcd4",
                 font=("Segoe UI", 14, "bold")).pack(pady=(5, 2))
        self.strike_ltp_labels = {}
        tk.Button(self.strike_frame, text="Clear Strike Panel",
                  bg="#ff5252", fg="white",
                  command=self.clear_strike_panel).pack(pady=(0, 5))

        # Scrollable strike rows — height capped based on screen size
        _sh = self.root.winfo_screenheight()
        _strike_panel_h = max(160, min(360, int(_sh * 0.33)))
        self.strike_scroll_outer = tk.Frame(right_frame, bg="#2e3b4e",
                                            height=_strike_panel_h)
        self.strike_scroll_outer.pack(fill="x", pady=(0, 10))
        self.strike_scroll_outer.pack_propagate(False)

        self.strike_canvas = tk.Canvas(self.strike_scroll_outer,
                                       bg="#2e3b4e", highlightthickness=0)
        _strike_vsb = tk.Scrollbar(self.strike_scroll_outer, orient="vertical",
                                   command=self.strike_canvas.yview)
        self.strike_rows_frame = tk.Frame(self.strike_canvas, bg="#2e3b4e")

        _sw = self.strike_canvas.create_window(
            (0, 0), window=self.strike_rows_frame, anchor="nw")
        self.strike_rows_frame.bind(
            "<Configure>",
            lambda e: self.strike_canvas.configure(
                scrollregion=self.strike_canvas.bbox("all")))
        self.strike_canvas.bind(
            "<Configure>",
            lambda e: self.strike_canvas.itemconfig(_sw, width=e.width))
        self.strike_canvas.configure(yscrollcommand=_strike_vsb.set)
        self.strike_canvas.pack(side="left", fill="both", expand=True)
        _strike_vsb.pack(side="right", fill="y")

        # Redirect global mousewheel to strike canvas while hovering
        self._bind_panel_scroll(self.strike_scroll_outer, self.strike_canvas)

        # ── RIGHT — Trade Panel ───────────────────────────────
        self.trade_frame = tk.Frame(right_frame, bg="#2e3b4e",
                                    padx=15, pady=15, height=300)
        self.trade_frame.pack(pady=10, fill="x")
        self.trade_frame.pack_propagate(False)
        tk.Label(self.trade_frame, text="Active Trades",
                 bg="#2e3b4e", fg="#00bcd4",
                 font=("Segoe UI", 14, "bold")).pack(pady=5)
        self.pnl_summary_label = tk.Label(
            self.trade_frame, text="Running P&L: 0.00",
            bg="#2e3b4e", fg="#00e676",
            font=("Segoe UI", 11, "bold"))
        self.pnl_summary_label.pack(pady=5)

        columns = ["Time","Type","Strike","Qty ↵","Entry",
                   "LTP","SL ↵","Target ↵","PnL","Status","Close","Apply"]
        weights = [1, 1, 3, 1, 1, 1, 1, 1, 1, 1, 1, 1]
        header_frame = tk.Frame(self.trade_frame, bg="#2e3b4e")
        header_frame.pack(fill="x", pady=3)
        for i, col in enumerate(columns):
            header_frame.grid_columnconfigure(i, weight=weights[i])
            tk.Label(header_frame, text=col, bg="#2e3b4e", fg="white",
                     font=("Segoe UI", 9, "bold"),
                     anchor="center").grid(row=0, column=i,
                                           sticky="nsew", padx=3)

        trade_container = tk.Frame(self.trade_frame, bg="#2e3b4e")
        trade_container.pack(fill="both", expand=True)
        trade_canvas = tk.Canvas(trade_container, bg="#2e3b4e",
                                 highlightthickness=0)
        trade_scroll = tk.Scrollbar(trade_container,
                                    command=trade_canvas.yview)
        self.trade_inner = tk.Frame(trade_canvas, bg="#2e3b4e")
        cw = trade_canvas.create_window((0, 0), window=self.trade_inner,
                                        anchor="nw")
        self.trade_inner.bind(
            "<Configure>",
            lambda e: trade_canvas.configure(
                scrollregion=trade_canvas.bbox("all")))
        trade_canvas.bind(
            "<Configure>",
            lambda e: trade_canvas.itemconfig(cw, width=e.width))
        trade_canvas.configure(yscrollcommand=trade_scroll.set)
        trade_canvas.pack(side="left", fill="both", expand=True)
        trade_scroll.pack(side="right", fill="y")

        # Redirect global mousewheel to trade canvas while hovering
        self._bind_panel_scroll(self.trade_frame, trade_canvas)

        self.trade_rows = {}

        self.update_gap_controls()
        self._on_broker_toggle()          # set initial broker indicator colours

    # ==========================================================
    # GUI HELPERS
    # ==========================================================
    def _on_broker_toggle(self, *_):
        """
        Called when trade mode changes.
        Shows/hides broker panel, warns when no broker is logged in for Live mode,
        and refreshes indicator colours.
        """
        mode = self.trade_mode_var.get()
        if mode == "Live":
            self.broker_frame.pack(pady=6, fill="x")
        else:
            self.broker_frame.pack_forget()

        if (mode == "Live"
                and not self.angel_logged_in
                and not self.kotak_logged_in
                and not self.dhan_logged_in):
            self.broker_warn_label.pack(anchor="w", pady=(2, 0))
        else:
            self.broker_warn_label.pack_forget()

        self._refresh_broker_indicators()

    def _refresh_broker_indicators(self):
        """Refresh the coloured login-status labels in the broker panel."""
        if self.angel_logged_in:
            self.angel_broker_indicator.config(
                text="  ●  Logged In ✓", fg="#00e676")
            self.angel_enable_chk.pack(side="left", padx=(0, 4))
            self.angel_logout_btn.pack(side="left", padx=(0, 4))
        else:
            self.angel_broker_indicator.config(
                text="  ●  Not Logged In", fg="#555555")
            self.angel_enable_chk.pack_forget()
            self.angel_logout_btn.pack_forget()
        if self.kotak_logged_in:
            self.kotak_broker_indicator.config(
                text="  ●  Logged In ✓", fg="#ff9800")
            self.kotak_enable_chk.pack(side="left", padx=(0, 4))
            self.kotak_logout_btn.pack(side="left", padx=(0, 4))
        else:
            self.kotak_broker_indicator.config(
                text="  ●  Not Logged In", fg="#555555")
            self.kotak_enable_chk.pack_forget()
            self.kotak_logout_btn.pack_forget()
        if self.dhan_logged_in:
            self.dhan_broker_indicator.config(
                text="  ●  Logged In ✓", fg="#29b6f6")
            self.dhan_enable_chk.pack(side="left", padx=(0, 4))
            self.dhan_logout_btn.pack(side="left", padx=(0, 4))
        else:
            self.dhan_broker_indicator.config(
                text="  ●  Not Logged In", fg="#555555")
            self.dhan_enable_chk.pack_forget()
            self.dhan_logout_btn.pack_forget()

        # Update top-bar WebSocket combo — only show logged-in brokers
        available = [b for b, ok in [("Angel", self.angel_logged_in),
                                      ("Kotak", self.kotak_logged_in),
                                      ("Dhan",  self.dhan_logged_in)] if ok]
        if hasattr(self, "feed_combo"):
            self.feed_combo["values"] = available if available else ["Angel", "Kotak", "Dhan"]
            # If current selection is no longer available, pick the first available
            if available and self.data_feed_broker_var.get() not in available:
                self.data_feed_broker_var.set(available[0])
        # Colour the OC feed label to match the selected broker
        feed_colours = {"Angel": "#00e676", "Kotak": "#ff9800", "Dhan": "#29b6f6"}
        if hasattr(self, "oc_feed_label"):
            colour = feed_colours.get(self.data_feed_broker_var.get(), "#00e676")
            self.oc_feed_label.config(fg=colour)

        # Sub-account count summary
        if hasattr(self, "sub_acct_label"):
            n_a = len(getattr(self, "_angel_sub_sessions", []))
            n_k = len(getattr(self, "_kotak_sub_sessions", []))
            n_d = len(getattr(self, "_dhan_sub_sessions",  []))
            parts = ([f"Angel ×{n_a + 1}"] if n_a else []) + \
                    ([f"Kotak ×{n_k + 1}"] if n_k else []) + \
                    ([f"Dhan ×{n_d + 1}"]  if n_d else [])
            self.sub_acct_label.config(
                text=f"Sub-accounts active: {', '.join(parts)}" if parts else "")

    def _on_login_btn(self):
        """Called by the Login button — reads the broker combo and opens the login popup."""
        broker_display = self.login_broker_var.get()   # "Angelone" | "Kotak" | "Dhan"
        key_map = {"Angelone": "angel", "Kotak": "kotak", "Dhan": "dhan"}
        broker_key = key_map.get(broker_display, "angel")
        self.show_login_popup(broker_key)

    def _update_lot_info_label(self):
        ls = self.get_lot_size()
        try:
            self.lot_size_info_label.config(text=f"(1 lot = {ls} qty)")
        except Exception:
            pass

    def _update_clock(self):
        now = dt.datetime.now().strftime("%d %b %Y   %H:%M:%S")
        self.datetime_label.config(text=now)
        self.root.after(1000, self._update_clock)

    def _toggle_spot_detect_ui(self, *_):
        """Show/hide EMA-cross and PDH/PDL sub-panels based on selected mode."""
        mode = self.spot_detect_mode_var.get()
        self.ema_cross_frame.pack_forget()
        self.pdh_pdl_frame.pack_forget()
        if mode == "EMA_CROSS":
            self.ema_cross_frame.pack(anchor="w", fill="x", pady=4)
        elif mode == "PDH_PDL":
            self.pdh_pdl_frame.pack(anchor="w", fill="x", pady=4)

    # ----------------------------------------------------------
    # Strategy builder helpers
    # ----------------------------------------------------------
    def _snapshot_current_params(self, label=None):
        """Capture all current GUI parameters into a dict."""
        idx = len(self.strategies) + 1
        return {
            "label":              label or f"Strategy {idx}",
            "spot_detect_mode":   self.spot_detect_mode_var.get(),
            "spot_time":          self.spot_entry.get_value(),
            "candle_interval":    self.live_interval_var.get(),
            "ema_fast":           self.ema_fast_var.get(),
            "ema_slow":           self.ema_slow_var.get(),
            "spot_candle_tf":     self.spot_candle_tf_var.get(),
            "pdh_pdl_target":     self.pdh_pdl_target_var.get(),
            "pdh_value":          self.pdh_value_var.get(),
            "pdl_value":          self.pdl_value_var.get(),
            "entry_mode":         self.entry_mode_var.get(),
            "entry_price":        self.numeric_entries["Entry Price"].get_value(),
            "tolerance":          self.numeric_entries["Tolerance"].get_value(),
            "sl_points":          self.numeric_entries["SL Points"].get_value(),
            "target_points":      self.numeric_entries["Target Points"].get_value(),
            "strike_mode":        self.strike_mode_var.get(),
            "enable_tsl":         self.enable_tsl_var.get(),
            "tsl_step":           self.tsl_step_var.get(),
            "gexp_override":      self.gexp_override_var.get(),
            "gexp_method":        self.gexp_method_var.get(),
            "gexp_sl_pct":        self.gexp_sl_pct_var.get(),
            "gexp_rr":            self.gexp_rr_var.get(),
            "gexp_tsl_step":      self.gexp_tsl_step_var.get(),
        }

    def _save_current_as_strategy(self):
        """Snapshot current params and add to strategy list."""
        snap = self._snapshot_current_params()
        self.strategies.append(snap)
        self._refresh_strategy_list()
        self.log(f"Strategy saved: {snap['label']} "
                 f"(mode={snap['spot_detect_mode']} "
                 f"entry={snap['entry_mode']})")

    def _clear_all_strategies(self):
        self.strategies.clear()
        self._refresh_strategy_list()

    def _refresh_strategy_list(self):
        for w in self.strat_list_frame.winfo_children():
            w.destroy()
        if not self.strategies:
            tk.Label(self.strat_list_frame,
                     text="No strategies saved yet.",
                     bg="#1a1a1a", fg="#555555",
                     font=("Segoe UI", 8)).pack(anchor="w")
            return
        for i, strat in enumerate(self.strategies):
            row = tk.Frame(self.strat_list_frame, bg="#252525",
                           pady=3, padx=6)
            row.pack(fill="x", pady=2)
            summary = (f"#{i+1}  {strat['label']}   "
                       f"| Spot:{strat['spot_detect_mode']}  "
                       f"| Entry:{strat['entry_mode']}  "
                       f"| Interval:{strat['candle_interval']}  "
                       f"| SL:{strat.get('sl_points','—')}  "
                       f"| Tgt:{strat.get('target_points','—')}")
            tk.Label(row, text=summary, bg="#252525",
                     fg="#00e676", font=("Segoe UI", 8),
                     anchor="w").pack(side="left", fill="x", expand=True)
            tk.Button(row, text="❌", bg="#252525", fg="red", bd=0,
                      command=lambda idx=i: self._delete_strategy(idx)
                      ).pack(side="right")

    def _delete_strategy(self, idx):
        if 0 <= idx < len(self.strategies):
            del self.strategies[idx]
        self._refresh_strategy_list()

    def _on_entry_mode_change(self, *_):
        """Show/hide entry sub-panels based on selected entry mode."""
        mode = self.entry_mode_var.get()
        if mode == "PRICE_BAND":
            self.candle_sl_outer.pack(pady=2, fill="x", after=self.entry_frame)
            self._on_candle_sl_mode_change()
        else:
            self.candle_sl_outer.pack_forget()
        if mode == "RULE_BUILDER":
            self.rule_builder_frame.pack(pady=4, fill="x", after=self.entry_frame)
        else:
            self.rule_builder_frame.pack_forget()

    def _on_candle_sl_mode_change(self, *_):
        """Show the relevant sub-frame for the chosen candle SL mode."""
        self.candle_sl_ohlc_frame.grid_remove()
        self.candle_sl_pct_frame.grid_remove()
        self.candle_sl_swing_frame.grid_remove()
        mode = self.candle_sl_mode_var.get()
        if mode == "prev_ohlc":
            self.candle_sl_ohlc_frame.grid()
        elif mode == "pct_entry":
            self.candle_sl_pct_frame.grid()
        elif mode == "swing_low":
            self.candle_sl_swing_frame.grid()

    # ── Rule Builder helpers ───────────────────────────────────────────────────

    _RULE_INDICATORS = [
        "RSI", "EMA Cross", "Price vs EMA", "ADX", "DI Cross",
        "Supertrend", "Price vs VWAP", "Price vs VWAP Upper1",
        "Price vs VWAP Lower1", "Candle Direction",
        # ── Spot 15-min Pinbar Retest ──────────────────────────
        "Spot 15m: Pinbar Detected",
        "Spot 15m: Candle B Confirmed",
        "Spot 15m: At Pinbar High",
    ]
    _RULE_OPERATORS = {
        "RSI":                ["greater than (>)", "less than (<)"],
        "EMA Cross":          ["price crosses above EMA", "price crosses below EMA"],
        "Price vs EMA":       ["price > EMA", "price < EMA"],
        "ADX":                ["greater than (>)"],
        "DI Cross":           ["DI+ > DI-", "DI- > DI+"],
        "Supertrend":         ["is Bullish", "is Bearish"],
        "Price vs VWAP":      ["price > VWAP", "price < VWAP"],
        "Price vs VWAP Upper1": ["price > Upper1", "price < Upper1"],
        "Price vs VWAP Lower1": ["price > Lower1", "price < Lower1"],
        "Candle Direction":   ["is Bullish (close > open)", "is Bearish (close < open)"],
        # Spot pinbar operators
        "Spot 15m: Pinbar Detected":    ["body ≤ N pts in downtrend"],
        "Spot 15m: Candle B Confirmed": ["closed above Pinbar High"],
        "Spot 15m: At Pinbar High":     ["within N pts of Pinbar High"],
    }
    _RULE_NEEDS_VALUE = {"RSI", "ADX", "Spot 15m: Pinbar Detected", "Spot 15m: At Pinbar High"}

    def _add_rule_condition_row(self):
        row_frame = tk.Frame(self.rule_cond_frame, bg="#1e2233")
        row_frame.pack(anchor="w", fill="x", pady=2)

        ind_var = tk.StringVar(value=self._RULE_INDICATORS[0])
        op_var  = tk.StringVar(value=self._RULE_OPERATORS[self._RULE_INDICATORS[0]][0])
        val_var = tk.StringVar(value="60")

        ind_cb = ttk.Combobox(row_frame, textvariable=ind_var,
                              values=self._RULE_INDICATORS,
                              state="readonly", width=16)
        ind_cb.pack(side="left", padx=(0, 4))

        op_cb = ttk.Combobox(row_frame, textvariable=op_var,
                             values=self._RULE_OPERATORS[ind_var.get()],
                             state="readonly", width=22)
        op_cb.pack(side="left", padx=(0, 4))

        val_entry = tk.Entry(row_frame, textvariable=val_var,
                             width=7, bg="#263238", fg="white",
                             insertbackground="white")
        if ind_var.get() in self._RULE_NEEDS_VALUE:
            val_entry.pack(side="left", padx=(0, 4))

        row_info = {"frame": row_frame, "ind": ind_var, "op": op_var,
                    "val": val_var, "val_entry": val_entry, "op_cb": op_cb}
        self._rule_rows.append(row_info)

        def _on_indicator_change(*_, ri=row_info):
            ind = ri["ind"].get()
            ops = self._RULE_OPERATORS.get(ind, [""])
            ri["op_cb"]["values"] = ops
            ri["op"].set(ops[0])
            if ind in self._RULE_NEEDS_VALUE:
                ri["val_entry"].pack(side="left", padx=(0, 4))
            else:
                ri["val_entry"].pack_forget()
            self._toggle_pinbar_settings_panel()

        ind_var.trace_add("write", _on_indicator_change)

        def _remove(ri=row_info):
            ri["frame"].destroy()
            if ri in self._rule_rows:
                self._rule_rows.remove(ri)
            self._toggle_pinbar_settings_panel()

        tk.Button(row_frame, text="✕", command=_remove,
                  bg="#1e2233", fg="#ff5252",
                  font=("Segoe UI", 8, "bold"),
                  relief="flat", padx=4).pack(side="left")

    def _toggle_pinbar_settings_panel(self):
        """Show the Pinbar Trade Settings sub-panel when any Spot 15m indicator is active."""
        has_pinbar = any(
            ri["ind"].get().startswith("Spot 15m:") for ri in self._rule_rows
        )
        if has_pinbar:
            self.pinbar_settings_frame.pack(anchor="w", fill="x", pady=(6, 0))
        else:
            self.pinbar_settings_frame.pack_forget()

    def _get_rule_conditions(self):
        """Return the current rule conditions as a list of dicts."""
        result = []
        for ri in self._rule_rows:
            result.append({
                "indicator": ri["ind"].get(),
                "operator":  ri["op"].get(),
                "value":     ri["val"].get(),
            })
        return result

    def _toggle_gexp_override_ui(self, *_):
        enabled = self.gexp_override_var.get()
        method  = self.gexp_method_var.get()
        self.gexp_a1_frame.pack_forget()
        self.gexp_a2_frame.pack_forget()
        if not enabled:
            return
        if method == "approach1":
            self.gexp_a1_frame.pack(anchor="w", pady=3)
        else:
            self.gexp_a2_frame.pack(anchor="w", pady=3)

    def _toggle_limit_entry(self):
        """Enable/disable limit price entry based on order type radio selection."""
        state = "normal" if self.manual_order_type_var.get() == "LIMIT" else "disabled"
        self.manual_limit_entry.config(state=state)

    def clear_strike_panel(self):
        with self.lock:
            self.strike_state.clear()
        for w in self.strike_rows_frame.winfo_children():
            w.destroy()
        self.strike_ltp_labels.clear()
        self.status_var.set("Strike Panel Cleared ✅")

    def remove_strike(self, token, row_widget):
        # Remove from shared state first so the background tick thread
        # stops referencing this token before we destroy its widget.
        with self.lock:
            self.strike_state.pop(token, None)
        self.strike_ltp_labels.pop(token, None)
        if self.ce:
            self.ce.remove_token(token)   # stop candle engine BEFORE widget destroy
        row_widget.destroy()
        self.status_var.set(f"{token} removed")

    def select_output_folder(self):
        folder = filedialog.askdirectory()
        if folder:
            self.output_folder.set(folder)
            self.folder_label.config(text=folder)

    def update_gap_controls(self):
        mode = self.strike_mode_var.get()
        self.directional_frame.pack_forget()
        self.legacy_frame.pack_forget()
        self.custom_range_frame.pack_forget()
        if mode == "RELATIVE":
            self.directional_frame.pack(fill="x")
        elif mode == "LEGACY":
            self.legacy_frame.pack(fill="x")
        elif mode == "CUSTOM_RANGE":
            self.custom_range_frame.pack(fill="x")

    def log(self, msg):
        # Buffer the message — flushed to log_box by the 150 ms _ui_flush loop.
        # Falls back to direct insert if called before build_gui initialises the buffer.
        buf = getattr(self, "_log_pending", None)
        if buf is not None:
            buf.append(f"{msg}\n")
        else:
            try:
                self.log_box.insert("end", f"{msg}\n")
                self.log_box.see("end")
            except Exception:
                pass

    def process_tick_entry(self, token, ltp):
        """Real-time entry check (no candle wait)"""
        try:
            st = self.strike_state.get(token)
            if not st:
                return

            # Block duplicate trades
            if st["trade_open"] or st["entry_taken_today"] or st["order_in_progress"]:
                return

            # ENTRY MODE LOGIC (REAL-TIME)
            entry_mode = self.entry_mode_var.get()
            entry_signal = False

            if entry_mode == "MARKET":
                entry_signal = True

            elif entry_mode == "PRICE_BAND":
                if self.entry_band_hit(ltp):
                    entry_signal = True

            elif entry_mode == "VWAP_RECLAIM":
                df = self.ce.get_candles(token)
                if df is not None:
                    ep = self.vwap_reclaim_entry(df)
                    if ep and ltp >= ep:
                        entry_signal = True

            elif entry_mode == "RULE_BUILDER":
                df = self.ce.get_candles(token)
                if df is not None:
                    entry_signal = self.eval_rule_builder(df, ltp)

            # FINAL TRIGGER
            if entry_signal:
                print(f"🚀 REAL-TIME ENTRY TRIGGERED: {token} @ {ltp}")
                self.open_trade(token, ltp)

        except Exception as e:
            print("process_tick_entry error:", e)

