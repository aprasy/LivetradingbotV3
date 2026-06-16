import threading
import datetime as dt


class TradeExecutionEngine:
    """
    Receives signal from QuantFilterEngine.
    Manages open trades: SL, Target, TSL.
    Paper / Live order placement via Angel REST API.
    Updates GUI.
    """

    def __init__(self, app_ref):
        self.app  = app_ref
        self.lock = threading.Lock()

    # ----------------------------------------------------------
    def on_signal(self, token, ltp, df):
        """Called by QuantFilterEngine when entry conditions met."""
        self.app.open_trade(token, ltp)

    # ----------------------------------------------------------
    def on_tick(self, token, ltp):
        """
        Called every tick for tokens with open positions.
        Manages TSL, SL, Target checks.
        """
        try:
            app = self.app
            st  = app.strike_state.get(token)
            if not st or not st["trade_open"]:
                return

            # Determine trade direction (BUY = long, SELL = short)
            pos_info   = app.running_positions.get(token, {})
            trade_side = pos_info.get("side", "BUY").upper()

            # ── UI update (web mode: broadcast pnl_update; tkinter: buffer labels) ──
            if token in app.trade_rows:
                row = app.trade_rows[token]
                if row["status"] == "CLOSED":
                    return
                if row["status"] == "RUNNING":
                    labels = row.get("labels")  # None in web mode
                    entry  = row["entry_price"]
                    pnl    = (round((entry - ltp) * st["lot_size"], 2)
                              if trade_side == "SELL"
                              else round((ltp - entry) * st["lot_size"], 2))
                    fg_pnl = "#00e676" if pnl >= 0 else "#ff5252"
                    if labels is not None:
                        # Tkinter mode: buffer into _pnl_pending, flushed every 150 ms
                        _pbuf = getattr(app, "_pnl_pending", None)
                        if _pbuf is not None:
                            _pbuf[token] = (labels, ltp, pnl, fg_pnl)
                        else:
                            app.root.after(0, lambda ls=labels, v=ltp, p=pnl, fg=fg_pnl: (
                                ls[5].config(text=str(v)),
                                ls[8].config(text=f"{p:.2f}", fg=fg),
                            ))
                    else:
                        # Web mode: broadcast live P&L to frontend
                        # Also persist into trade_rows so reconnecting clients see latest values
                        row["pnl"] = pnl
                        row["ltp"] = ltp
                        if hasattr(app, "ws"):
                            app.ws.broadcast_sync({
                                "type": "pnl_update",
                                "token": token,
                                "ltp":  ltp,
                                "pnl":  pnl,
                            })

            # ── GExp Approach 2 TSL ──────────────────────────────
            if (st.get("gexp_override")
                    and st.get("gexp_method") == "approach2"):
                gexp_step = st.get("gexp_tsl_step",
                                   app.gexp_tsl_step_var.get())
                if trade_side == "SELL":
                    if ltp < st.get("lowest_price", ltp):
                        st["lowest_price"] = ltp
                        new_sl = round(ltp + gexp_step, 2)
                        if new_sl < st["sl"]:
                            st["sl"] = new_sl
                            self._update_sl_label(token, st["sl"])
                else:
                    if ltp > st["highest_price"]:
                        st["highest_price"] = ltp
                        new_sl = round(ltp - gexp_step, 2)
                        if new_sl > st["sl"]:
                            st["sl"] = new_sl
                            self._update_sl_label(token, st["sl"])

            # ── Normal TSL ───────────────────────────────────────
            elif app.enable_tsl_var.get():
                if trade_side == "SELL":
                    if ltp < st.get("lowest_price", ltp):
                        st["lowest_price"] = ltp
                        new_sl = st["lowest_price"] + app.tsl_step_var.get()
                        if new_sl < st["sl"]:
                            st["sl"] = new_sl
                            self._update_sl_label(token, st["sl"])
                else:
                    if ltp > st["highest_price"]:
                        st["highest_price"] = ltp
                        new_sl = st["highest_price"] - app.tsl_step_var.get()
                        if new_sl > st["sl"]:
                            st["sl"] = new_sl
                            self._update_sl_label(token, st["sl"])

            # ── SL Hit ───────────────────────────────────────────
            # SELL position: SL is above entry — hit when price rises
            # BUY  position: SL is below entry — hit when price falls
            sl_hit = (ltp >= st["sl"]) if trade_side == "SELL" else (ltp <= st["sl"])
            if sl_hit:
                self._exit_trade(token, ltp, "SL_HIT")
                return

            # ── Target Hit ───────────────────────────────────────
            # SELL position: target is below entry — hit when price drops
            # BUY  position: target is above entry — hit when price rises
            for tgt in st["targets"]:
                tgt_hit = (ltp <= tgt) if trade_side == "SELL" else (ltp >= tgt)
                if tgt_hit and tgt not in st["targets_hit"]:
                    st["targets_hit"].append(tgt)
                    self._exit_trade(token, ltp, "TARGET_HIT")
                    return

            # ── Running P&L summary ──────────────────────────────
            self._update_running_pnl()

        except Exception as e:
            print("TradeExecutionEngine.on_tick error:", e)

    # ----------------------------------------------------------
    def _update_sl_label(self, token, sl_val):
        app = self.app
        if token in app.trade_rows:
            row = app.trade_rows[token]
            # labels[6] is now a tk.Entry — update via its StringVar
            sl_var = row.get("sl_var")
            if sl_var:
                app.root.after(0, lambda v=sl_val: sl_var.set(str(round(v, 2))))

    # ----------------------------------------------------------
    def _exit_trade(self, token, ltp, reason):
        app = self.app

        # Determine the closing transaction based on the opening side:
        # BUY position closes with SELL; SELL position closes with BUY.
        pos_for_side  = app.running_positions.get(token, {})
        row_for_side  = app.trade_rows.get(token, {})
        open_side     = (pos_for_side.get("side") or row_for_side.get("side") or "BUY").upper()
        exit_tx      = "BUY" if open_side == "SELL" else "SELL"
        app.place_order(token, exit_tx)

        with self.lock:
            st = app.strike_state.get(token)
            if st:
                st["trade_open"] = False

        exit_time = dt.datetime.now()

        if token in app.running_positions:
            pos = app.running_positions[token]
            # P&L direction depends on trade side
            if open_side == "SELL":
                pnl = round((pos["EntryPrice"] - ltp) * pos["Qty"], 2)
            else:
                pnl = round((ltp - pos["EntryPrice"]) * pos["Qty"], 2)
            app.cumulative_pnl += pnl

            if reason == "SL_HIT" and open_side == "BUY" and ltp > pos["EntryPrice"]:
                reason = "TSL_EXIT"

            # Slippage: difference between intended signal price and actual fill
            intended_px = pos.get("IntendedEntryPrice", pos["EntryPrice"])
            slippage    = round(abs(pos["EntryPrice"] - intended_px), 2)

            record = {
                "Date"         : pos["Date"],
                "Token"        : pos["Token"],
                "Symbol"       : pos["Symbol"],
                "SL_Points"    : pos["SL_Points"],
                "Target"       : pos["Target_Points"],
                "EntryTime"    : pos["EntryTime"],
                "EntryPrice"   : pos["EntryPrice"],
                "Qty"          : pos["Qty"],
                "StopNumeric"  : pos["EntryPrice"] - pos["SL_Points"],
                "TargetPrice"  : pos["EntryPrice"] + pos["Target_Points"],
                "ExitTime"     : exit_time,
                "ExitPrice"    : ltp,
                "P&L"          : pnl,
                "Slippage"     : slippage,
                "EMA"          : pos["EMA"],
                "RSI"          : pos["RSI"],
                "VWAP"         : pos["VWAP"],
                "VWAP_SD1_UP"  : pos["VWAP_SD1_UP"],
                "VWAP_SD1_DOWN": pos["VWAP_SD1_DOWN"],
                "EntryVolume"  : pos["EntryVolume"],
                "Reason"       : reason,
                "Cumulative P&L": app.cumulative_pnl,
            }
            app.completed_trades.append(record)
            del app.running_positions[token]

        # Update GUI row
        if token in app.trade_rows:
            row_data = app.trade_rows[token]
            labels   = row_data.get("labels")   # None in web mode (no tkinter widgets)
            entry    = row_data["entry_price"]
            st       = app.strike_state.get(token)
            lot_size = st["lot_size"] if st else 1
            safe_pnl = (round((entry - ltp) * lot_size, 2)
                        if open_side == "SELL"
                        else round((ltp - entry) * lot_size, 2))

            fg   = "#00e676" if reason == "TARGET_HIT" else "#ff5252"
            bg   = "#1f3a1f" if reason == "TARGET_HIT" else "#3a1f1f"
            text = "TARGET"  if reason == "TARGET_HIT" else reason

            if labels is not None:
                # Tkinter mode only
                apply_btn = row_data.get("apply_btn")

                def _upd(ls=labels, p=safe_pnl, f=fg, b=bg, t=text,
                         ab=apply_btn):
                    ls[5].config(text=str(ltp))
                    ls[8].config(text=str(p), fg=f)
                    ls[9].config(text=t)
                    # Apply bg to all widgets (Label and Entry both support bg)
                    for l in ls:
                        try:
                            l.config(bg=b)
                        except Exception:
                            pass
                    # Freeze editable Qty/SL/Target entries on close
                    for idx in (3, 6, 7):
                        if len(ls) > idx:
                            try:
                                ls[idx].config(state="disabled",
                                               disabledbackground=b,
                                               disabledforeground="#888888")
                            except Exception:
                                pass
                    # Disable Apply button on close
                    if ab:
                        try:
                            ab.config(state="disabled")
                        except Exception:
                            pass

                app.root.after(0, _upd)

            row_data["status"] = "CLOSED"
            # Broadcast to web clients
            if hasattr(app, 'ws'):
                app.ws.broadcast_sync({
                    "type":           "trade_closed",
                    "token":          token,
                    "reason":         reason,
                    "pnl":            round(safe_pnl, 2),
                    "exit_price":     ltp,
                    "cumulative_pnl": app.cumulative_pnl,
                })

        app.root.after(0, lambda: app.status_var.set(f"{token} {reason} @ {ltp}"))

    # ----------------------------------------------------------
    def _update_running_pnl(self):
        app = self.app
        if not hasattr(app, "pnl_summary_label"):
            return  # Web mode — no tkinter P&L label to update
        total = 0
        for tkn, row in app.trade_rows.items():
            if row["status"] == "RUNNING":
                try:
                    total += float(row["labels"][8].cget("text"))
                except Exception:
                    pass
        color = "#00e676" if total >= 0 else "#ff5252"
        app.root.after(0, lambda: app.pnl_summary_label.config(
            text=f"Running P&L: {round(total, 2)}", fg=color))
