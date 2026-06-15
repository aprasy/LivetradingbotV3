import threading
import time
import datetime as dt
import os
import re

import pandas as pd
import requests

import config

from engines import (
    OptionChainEngine,
    CandleEngine,
    TradeExecutionEngine,
)


class BotLifecycleMixin:
    """Bot startup, engine wiring, watchdog, stop, and trade save."""

    def start_bot(self):
        if not self.is_logged_in:
            self.log("❌ Login first before starting the bot.")
            return
        if self.trade_mode_var.get() == "Live":
            if not self.angel_logged_in and not self.kotak_logged_in and not self.dhan_logged_in:
                self.log("❌ No broker is logged in. Login to at least one broker before Live trading.")
                return
        is_manual   = self.trade_exec_mode_var.get() == "Manual"
        is_market   = self.entry_mode_var.get() == "MARKET"
        gexp_on     = self.gexp_override_var.get()
        skip_fields = set()
        if is_manual:
            skip_fields |= {"Entry Price", "Tolerance", "SL Points", "Target Points"}
        else:
            if is_market:
                skip_fields |= {"Entry Price", "Tolerance"}
            if gexp_on:
                skip_fields |= {"SL Points", "Target Points"}
        for name, entry in self.numeric_entries.items():
            if name in skip_fields:
                continue
            if not entry.get_value():
                self.log(f"❌ Input Error: {name} is required.")
                return
        if not self.spot_entry.get_value() and not is_manual:
            self.log("❌ Input Error: Spot Time is required.")
            return
        self.is_running = True
        threading.Thread(target=self._run_all_engines,
                         daemon=True).start()
        if self.entry_mode_var.get() == "RULE_BUILDER":
            threading.Thread(target=self._spot_15min_refresh_loop,
                             daemon=True, name="pinbar-spot-refresh").start()
        self.state.status = "Bot Running..."
        self.ws.broadcast_sync({"type": "status", "value": self.state.status})
        self.ws.broadcast_sync({"type": "bot_running", "value": True})

    def _run_all_engines(self):
        """
        Orchestrates the 4-engine startup sequence.
        Runs in a background thread.
        """
        try:
            is_manual_mode = self.trade_exec_mode_var.get() == "Manual"

            spot_text = self.spot_entry.get_value()
            spot_detect_mode = self.spot_detect_mode_var.get()

            spot = None

            if spot_text:
                try:
                    spot_time = dt.datetime.strptime(spot_text, "%H:%M").time()
                except ValueError:
                    spot_time = None
                else:
                    if spot_detect_mode == "TIME":
                        while self.is_running:
                            if dt.datetime.now().time() >= spot_time:
                                break
                            time.sleep(1)
                        spot = self.get_spot_price_at_time(spot_time)

                    elif spot_detect_mode == "EMA_CROSS":
                        self.log("⏳ Waiting for EMA cross signal...")
                        spot = self._wait_for_ema_cross_spot(spot_time)

                    elif spot_detect_mode == "PDH_PDL":
                        self.log("⏳ Waiting for PDH/PDL touch signal...")
                        spot = self._wait_for_pdh_pdl_spot(spot_time)
            elif is_manual_mode:
                self.log("⚡ Manual mode — skipping spot time detection")
            if not spot:
                if is_manual_mode:
                    self.log("⚠️  Could not get spot — starting WS for OC data only")
                    spot = 0
                else:
                    self.state.status = "Spot fetch failed ❌"
                    self.ws.broadcast_sync({"type": "status", "value": self.state.status})
                    return

            # Expiry-day guard
            expiry_str = self.expiry_var.get()
            if expiry_str:
                today = dt.date.today()
                for _fmt in ("%d%b%Y", "%Y-%m-%d"):
                    try:
                        _exp_date = dt.datetime.strptime(expiry_str, _fmt).date()
                        if _exp_date == today:
                            msg = (
                                f"⚠️  Selected expiry '{expiry_str}' is TODAY (expiry day).\n\n"
                                "Options expiring today may stop trading before 3:30 PM and "
                                "Angel's WebSocket often drops for expiry-day tokens.\n\n"
                                "Switch to the NEXT weekly or monthly expiry and restart."
                            )
                            self.log(msg)
                            print(f"[ExpiryGuard] Expiry {expiry_str} == today — WebSocket may fail")
                        break
                    except ValueError:
                        pass

            if spot:
                atm, step = self.calculate_atm(spot)
                strikes   = self.generate_strikes(atm, step)
                print("INDEX:", self.index_var.get())
                print("SPOT:", spot, "| ATM:", atm)
                print("Generated Strikes:", strikes)
                selected = self.map_strikes_to_tokens(strikes)
                print("Selected Tokens:", selected)
            else:
                atm = step = 0
                selected = []

            if not selected and not is_manual_mode:
                mode = self.strike_mode_var.get()
                if not strikes:
                    if mode == "RELATIVE":
                        msg = ("No strikes generated — in RELATIVE mode you must tick "
                               "at least one CE or PE checkbox in the "
                               "'Directional Strike Selection' panel.")
                    elif mode == "ROUND":
                        msg = (f"No strikes generated — ATM {atm} is not a multiple of 500 "
                               f"(ROUND mode requires institutional round numbers). "
                               f"Switch to LEGACY or RELATIVE mode.")
                    else:
                        msg = f"No strikes generated for mode={mode}, ATM={atm}."
                    self.log(f"❌ {msg}")
                else:
                    self.log(
                        f"❌ No tokens mapped for strikes {strikes} — "
                        f"check expiry '{self.expiry_var.get()}' is correct.")
                self.state.status = "No tokens found ❌"
                self.ws.broadcast_sync({"type": "status", "value": self.state.status})
                self.is_running = False
                return

            lot_size = self.get_lot_size() * max(1, self.lots_var.get())
            index    = self.index_var.get().upper()
            exch_map = {"NIFTY": "NFO", "BANKNIFTY": "NFO",
                        "SENSEX": "BFO", "CRUDEOIL": "MCX"}
            exch     = exch_map.get(index, "NFO")

            if selected:
                self.clear_strike_panel()
                with self.lock:
                    for strike, opt_type, token, tradingsymbol in selected:
                        self.strike_state[token] = {
                            "exchange":            exch,
                            "tradingsymbol":       tradingsymbol,
                            "lot_size":            lot_size,
                            "strike":              strike,
                            "type":                opt_type,
                            "trade_open":          False,
                            "entry_taken_today":   False,
                            "order_in_progress":   False,
                            "entry_price":         None,
                            "highest_price":       0,
                            "sl":                  None,
                            "targets":             [],
                            "targets_hit":         [],
                            "entry_band_triggered": False,
                            "gexp_override":       False,
                            "gexp_method":         "none",
                            "gexp_tsl_step":       0,
                            "ltp":                 None,
                        }

                for token, data in self.strike_state.items():
                    self._add_strike_ltp_row(
                        token, data["strike"], data["type"], data["lot_size"])

                self.state.status = "Loading historical candle data..."
                self.ws.broadcast_sync({"type": "status", "value": self.state.status})
                seed_data = self._seed_historical_candles(selected, exch, lot_size)
            else:
                seed_data = {}

            trade_tokens = [t for _, _, t, _ in selected]
            oc_tokens = [row[k] for row in self.oc_data
                         for k in ("ce_token", "pe_token")
                         if row.get(k) and row[k] not in trade_tokens]
            self._start_broker_pipelines(selected, exch, lot_size,
                                         seed_data, oc_tokens)

            exec_mode = self.trade_exec_mode_var.get()
            if spot:
                lines = [f"Spot: {spot}\n", f"ATM: {atm}\n",
                         f"Entry Mode: {exec_mode}\n",
                         "Selected Strikes:\n"]
                for data in self.strike_state.values():
                    lines.append(f" - {data['strike']} {data['type']}\n")
                status_txt = f"Spot: {spot} | ATM: {atm} | {exec_mode} | Engines Running ✅"
            else:
                lines = [f"Entry Mode: {exec_mode}\n",
                         "⚡ MANUAL MODE — WS started for OC data\n",
                         "Select a strike from the Option Chain and click 'Place Trade Now'\n"]
                status_txt = f"Manual Mode | WS Running ✅ | Select strike from OC"
            if exec_mode == "Manual":
                lines.append("⚡ MANUAL MODE — use 'Place Trade Now' to enter\n")

            self.state.status = status_txt
            self.ws.broadcast_sync({"type": "status", "value": status_txt})
            for line in lines:
                self.log(line.rstrip())

            threading.Thread(target=self._watchdog,
                             daemon=True).start()

        except Exception as e:
            import traceback
            print("Engine startup error:", e)
            traceback.print_exc()
            self.state.status = f"Startup error: {e}"
            self.ws.broadcast_sync({"type": "status", "value": self.state.status})

    # ==========================================================
    # SPOT DETECTION WAITERS  (live mode)
    # ==========================================================
    def _fetch_index_candles_now(self, n_bars=100):
        """Fetch recent index candles from REST for EMA/PDH-PDL detection."""
        token, exch = self.get_spot_token()
        if not token:
            return None
        interval_map = {"1min": "ONE_MINUTE", "3min": "THREE_MINUTE",
                        "5min": "FIVE_MINUTE", "15min": "FIFTEEN_MINUTE",
                        "1M": "ONE_MINUTE", "3M": "THREE_MINUTE",
                        "5M": "FIVE_MINUTE", "15M": "FIFTEEN_MINUTE",
                        "30M": "THIRTY_MINUTE"}
        tf           = self.spot_candle_tf_var.get()
        api_interval = interval_map.get(tf, "ONE_MINUTE")
        tf_mins      = int(tf.replace("min", "").replace("M", ""))
        now          = dt.datetime.now()
        fetch_from   = now - dt.timedelta(minutes=tf_mins * (n_bars + 5))
        try:
            params = {
                "exchange":    exch,
                "symboltoken": token,
                "interval":    api_interval,
                "fromdate":    fetch_from.strftime("%Y-%m-%d %H:%M"),
                "todate":      now.strftime("%Y-%m-%d %H:%M"),
            }
            resp = self.smart.getCandleData(params)
            if not (resp and resp.get("status")):
                return None
            data = resp.get("data", [])
            if not data:
                return None
            df = pd.DataFrame(data,
                              columns=["time","open","high","low","close","volume"])
            df["time"] = pd.to_datetime(df["time"])
            if df["time"].dt.tz is not None:
                df["time"] = (df["time"].dt.tz_convert("Asia/Kolkata")
                              .dt.tz_localize(None))
            else:
                df["time"] += pd.Timedelta(hours=5, minutes=30)
            for col in ["open","high","low","close","volume"]:
                df[col] = pd.to_numeric(df[col], errors="coerce")
            return df.dropna(subset=["close"]).sort_values("time").reset_index(drop=True)
        except Exception as e:
            print("_fetch_index_candles_now error:", e)
            return None

    def _spot_15min_refresh_loop(self):
        """Background thread: fetch 15-min spot candles every 60 s."""
        saved_tf = self.spot_candle_tf_var.get()
        self.spot_candle_tf_var.set("15M")
        self._pinbar_candle_a    = None
        self._pinbar_b_confirmed = False
        try:
            while self.is_running and self.entry_mode_var.get() == "RULE_BUILDER":
                try:
                    df = self._fetch_index_candles_now(n_bars=40)
                    if df is not None and len(df) >= 3:
                        self._spot_15min_df = df
                        self._update_pinbar_state(df)
                except Exception as e:
                    print("pinbar refresh error:", e)
                time.sleep(60)
        finally:
            self.spot_candle_tf_var.set(saved_tf)

    def _update_pinbar_state(self, df):
        """Check 15-min spot candles for pinbar pattern state machine."""
        lookback = getattr(self, "pinbar_lookback_var",
                           type("_", (), {"get": lambda s: 5})()).get()

        if self._pinbar_candle_a is None:
            if len(df) < lookback + 2:
                return
            c = df.iloc[-1]
            body = abs(float(c["close"]) - float(c["open"]))
            rng  = float(c["high"]) - float(c["low"])
            is_pinbar = rng > 2 and body < rng * 0.5
            window    = df.iloc[-(lookback + 1):-1]["close"].values
            is_down   = len(window) >= 2 and float(window[0]) > float(window[-1])
            if is_pinbar and is_down:
                self._pinbar_candle_a = {
                    "open":  float(c["open"]),
                    "high":  float(c["high"]),
                    "low":   float(c["low"]),
                    "close": float(c["close"]),
                    "time":  c["time"],
                    "bar_count": len(df),
                }
                self._pinbar_b_confirmed = False
                self.log(f"📌 Pinbar Candle A detected @ {c['high']:.0f}"
                         f" (body={body:.1f} pts) at {c['time']}")
        elif not self._pinbar_b_confirmed:
            if len(df) <= self._pinbar_candle_a["bar_count"]:
                return
            latest = df.iloc[-1]
            if float(latest["close"]) > self._pinbar_candle_a["high"]:
                self._pinbar_b_confirmed = True
                self.log(f"✅ Pinbar Candle B confirmed: close={latest['close']:.0f}"
                         f" > A.high={self._pinbar_candle_a['high']:.0f}"
                         f" — watching for retest…")

    def _wait_for_ema_cross_spot(self, earliest_time):
        """Poll index candles until EMA cross is detected."""
        tf_str   = self.spot_candle_tf_var.get()
        tf_mins  = int(tf_str.replace("min", "").replace("M", ""))
        poll_sec = tf_mins * 60

        while self.is_running:
            now = dt.datetime.now()
            if now.time() < earliest_time:
                time.sleep(10)
                continue
            if now.time() >= dt.time(15, 30):
                self.log("Market closed — EMA cross not detected today")
                return None
            df = self._fetch_index_candles_now(n_bars=max(
                self.ema_slow_var.get() + 10, 60))
            if df is not None and self.check_ema_cross_signal(df):
                spot = float(df.iloc[-1]["close"])
                self.log(f"✅ EMA Cross detected @ {now.strftime('%H:%M:%S')} "
                         f"| Spot = {spot}")
                return spot
            time.sleep(poll_sec)
        return None

    def _wait_for_pdh_pdl_spot(self, earliest_time):
        """Poll index candles until a PDH/PDL touch is detected."""
        tf_str   = self.spot_candle_tf_var.get()
        tf_mins  = int(tf_str.replace("min", "").replace("M", ""))
        poll_sec = tf_mins * 60

        pdh, pdl = self.compute_pdh_pdl(dt.datetime.now().date())
        if pdh is None and pdl is None:
            self.log("⚠️  No PDH/PDL available — falling back to spot time")
            spot_time = dt.datetime.strptime(
                self.spot_entry.get_value(), "%H:%M").time()
            while self.is_running:
                if dt.datetime.now().time() >= spot_time:
                    break
                time.sleep(1)
            return self.get_spot_price_at_time(spot_time)

        self.log(f"📊 PDH={pdh}  PDL={pdl}  | waiting for touch...")

        while self.is_running:
            now = dt.datetime.now()
            if now.time() < earliest_time:
                time.sleep(10)
                continue
            if now.time() >= dt.time(15, 30):
                self.log("Market closed — PDH/PDL not touched today")
                return None
            df = self._fetch_index_candles_now(n_bars=30)
            if df is not None and self.check_pdh_pdl_touch(df, pdh, pdl):
                spot = float(df.iloc[-1]["close"])
                self.log(f"✅ PDH/PDL Touch detected @ {now.strftime('%H:%M:%S')} "
                         f"| Spot = {spot}")
                return spot
            time.sleep(poll_sec)
        return None

    # ==========================================================
    # HISTORICAL CANDLE SEED
    # ==========================================================
    def _seed_historical_candles(self, selected, exch, lot_size):
        """Fetch historical candles for each token at startup."""
        result = {}
        interval_map = {
            "1min": "ONE_MINUTE", "1M": "ONE_MINUTE",
            "3min": "THREE_MINUTE", "3M": "THREE_MINUTE",
            "5min": "FIVE_MINUTE", "5M": "FIVE_MINUTE",
            "15M": "FIFTEEN_MINUTE", "30M": "THIRTY_MINUTE",
        }
        api_interval = interval_map.get(self.live_interval_var.get(),
                                        "THREE_MINUTE")
        now          = dt.datetime.now()
        market_open  = now.replace(hour=9, minute=15, second=0, microsecond=0)
        if now < market_open:
            market_open -= dt.timedelta(days=1)
        ema_seed_from = market_open - dt.timedelta(days=10)

        for i, (strike, opt_type, token, tradingsymbol) in enumerate(selected):
            if i > 0:
                time.sleep(0.5)

            try:
                params = {
                    "exchange":    exch,
                    "symboltoken": token,
                    "interval":    api_interval,
                    "fromdate":    ema_seed_from.strftime("%Y-%m-%d %H:%M"),
                    "todate":      now.strftime("%Y-%m-%d %H:%M"),
                }
                resp = None
                for attempt in range(3):
                    try:
                        resp = self.smart.getCandleData(params)
                        if resp and resp.get("status"):
                            break
                    except Exception as e:
                        print(f"Candle fetch retry ({token}):", e)
                    time.sleep(2)

                if not resp or not resp.get("status"):
                    print(f"[Seed] Skipped {token} — candle fetch failed")
                    continue

                data = resp.get("data", [])
                if not data:
                    continue

                df = pd.DataFrame(data, columns=[
                    "time", "open", "high", "low", "close", "volume"])
                df["time"] = pd.to_datetime(df["time"])
                if df["time"].dt.tz is not None:
                    df["time"] = (df["time"]
                                  .dt.tz_convert("Asia/Kolkata")
                                  .dt.tz_localize(None))
                else:
                    df["time"] += pd.Timedelta(hours=5, minutes=30)

                df = df.sort_values("time")
                for col in ["open", "high", "low", "close", "volume"]:
                    df[col] = df[col].astype(float)

                df["ema"] = df["close"].ewm(
                    span=self.ema_period_var.get(), adjust=False).mean()

                df = df[df["time"].dt.date == now.date()].copy()
                df = df.sort_values("time").reset_index(drop=True)

                if df.empty:
                    continue

                df["typical_price"] = (df["high"]+df["low"]+df["close"])/3
                df["pv"]            = df["typical_price"] * df["volume"]
                df["cum_pv"]        = df["pv"].cumsum()
                df["cum_vol"]       = df["volume"].cumsum()
                df["vwap"]          = df["cum_pv"] / df["cum_vol"]
                roll_std            = (df["typical_price"]-df["vwap"]).rolling(
                    30, min_periods=1).std()
                df["std"]           = roll_std
                df["vwap_upper1"]   = df["vwap"] + roll_std
                df["vwap_lower1"]   = df["vwap"] - roll_std
                df["vwap_upper2"]   = df["vwap"] + 2*roll_std
                df["vwap_lower2"]   = df["vwap"] - 2*roll_std
                df.bfill(inplace=True)

                last_candle_dict     = None
                last_candle_minute   = None
                if len(df) > 1:
                    last_row = df.iloc[-1]
                    t = last_row["time"]
                    if not isinstance(t, dt.datetime):
                        t = pd.Timestamp(t).to_pydatetime()
                    if t.tzinfo is not None:
                        t = t.replace(tzinfo=None)
                    t = t.replace(second=0, microsecond=0)
                    last_candle_dict = {
                        "time":          t,
                        "open":          float(last_row["open"]),
                        "high":          float(last_row["high"]),
                        "low":           float(last_row["low"]),
                        "close":         float(last_row["close"]),
                        "volume":        int(last_row["volume"]),
                        "ema":           float(last_row.get("ema", 0)),
                        "rsi":           float(last_row.get("rsi", 50)),
                        "typical_price": float(last_row.get("typical_price", 0)),
                        "pv":            float(last_row.get("pv", 0)),
                        "cum_pv":        float(last_row.get("cum_pv", 0)),
                        "cum_vol":       float(last_row.get("cum_vol", 0)),
                        "vwap":          float(last_row.get("vwap", 0)),
                        "std":           float(last_row.get("std", 0)),
                        "vwap_upper1":   float(last_row.get("vwap_upper1", 0)),
                        "vwap_lower1":   float(last_row.get("vwap_lower1", 0)),
                        "vwap_upper2":   float(last_row.get("vwap_upper2", 0)),
                        "vwap_lower2":   float(last_row.get("vwap_lower2", 0)),
                    }
                    last_candle_minute = t
                    df = df.iloc[:-1]

                df = df.tail(600)

                total_lots  = int(df["volume"].sum())
                if last_candle_dict:
                    total_lots += last_candle_dict["volume"]
                last_cum_vol = total_lots * lot_size

                result[token] = {
                    "df":                  df,
                    "last_cum_vol":        last_cum_vol,
                    "current_candle":      last_candle_dict,
                    "last_candle_minute":  last_candle_minute,
                }

            except Exception as e:
                print(f"[Seed] Error for {token}: {e}")

        return result

    # ==========================================================
    # WATCHDOG
    # ==========================================================
    def _watchdog(self):
        FREEZE_TIMEOUT = 15
        while self.is_running:
            try:
                if self.oce:
                    delta = time.time() - self.oce.last_tick_time
                    print(f"Heartbeat OK | Last tick: {int(delta)} sec")
                    if self.is_market_open() and delta > FREEZE_TIMEOUT:
                        print("⚠️ Tick freeze detected — reconnecting OCE")
                        self.oce._connect()
            except Exception as e:
                print("Watchdog error:", e)
            time.sleep(5)

    # ==========================================================
    # STOP BOT
    # ==========================================================
    def stop_bot(self):
        if not self.is_running:
            return
        self.is_running = False
        self.state.status = "Bot Stopping..."
        self.ws.broadcast_sync({"type": "status", "value": self.state.status})
        self.ws.broadcast_sync({"type": "bot_running", "value": False})

        for token in list(self.running_positions.keys()):
            state = self.strike_state.get(token)
            ltp   = state.get("ltp") if state else None
            if ltp:
                self.place_order(token, "SELL")
                pos = self.running_positions[token]
                pnl = round((ltp - pos["EntryPrice"]) * pos["Qty"], 2)
                self.cumulative_pnl += pnl
                exit_time = dt.datetime.now()
                record = {
                    "Date":          pos["Date"],
                    "Token":         pos["Token"],
                    "Symbol":        pos["Symbol"],
                    "SL_Points":     pos["SL_Points"],
                    "Target":        pos["Target_Points"],
                    "EntryTime":     pos["EntryTime"],
                    "EntryPrice":    pos["EntryPrice"],
                    "Qty":           pos["Qty"],
                    "StopNumeric":   pos["EntryPrice"] - pos["SL_Points"],
                    "TargetPrice":   pos["EntryPrice"] + pos["Target_Points"],
                    "ExitTime":      exit_time,
                    "ExitPrice":     ltp,
                    "P&L":           pnl,
                    "EMA":           pos["EMA"],
                    "RSI":           pos["RSI"],
                    "VWAP":          pos["VWAP"],
                    "VWAP_SD1_UP":   pos["VWAP_SD1_UP"],
                    "VWAP_SD1_DOWN": pos["VWAP_SD1_DOWN"],
                    "EntryVolume":   pos["EntryVolume"],
                    "Reason":        "MANUAL_STOP",
                    "Cumulative P&L": self.cumulative_pnl,
                }
                self.completed_trades.append(record)
                del self.running_positions[token]

        if self.oce:
            self.oce.stop()
        if self._oc_engine and self._oc_engine is not self.oce:
            try:
                self._oc_engine.stop()
            except Exception:
                pass
            self._oc_engine = None

        if self.completed_trades:
            self._save_live_trades()
        else:
            self.state.status = "No Trades to Save."
            self.ws.broadcast_sync({"type": "status", "value": self.state.status})

    # ==========================================================
    # BROKER PIPELINE HELPERS
    # ==========================================================
    def _init_strike_state(self, token, strike, opt_type, tradingsymbol, exch, lot_size):
        """Return a fresh strike_state dict for one token."""
        return {
            "exchange":             exch,
            "tradingsymbol":        tradingsymbol,
            "lot_size":             lot_size,
            "strike":               strike,
            "type":                 opt_type,
            "trade_open":           False,
            "entry_taken_today":    False,
            "order_in_progress":    False,
            "entry_price":          None,
            "highest_price":        0,
            "sl":                   None,
            "targets":              [],
            "targets_hit":          [],
            "entry_band_triggered": False,
            "gexp_override":        False,
            "gexp_method":          "none",
            "gexp_tsl_step":        0,
            "ltp":                  None,
            "oc_action":            "BUY",
        }

    def _build_kotak_token_map(self, selected, oc_tokens=None):
        """Map Angel scrip tokens to Kotak scrip tokens."""
        mapping = {}
        if not self.kotak_logged_in:
            return mapping
        index    = self.index_var.get().upper()
        exch_seg = {"SENSEX": "bse_fo", "CRUDEOIL": "mcx_fo"}.get(index, "nse_fo")
        cache    = getattr(self, "_kotak_scrip_cache", {}).get(exch_seg, {})

        trade_set = {at for _, _, at, _ in selected}
        items = [(at, sym) for _, _, at, sym in selected]
        if oc_tokens:
            for row in self.oc_data:
                for tok_key, sym_key in [("ce_token", "ce_sym"), ("pe_token", "pe_sym")]:
                    at  = row.get(tok_key, "")
                    sym = row.get(sym_key, "")
                    if at and sym and at in oc_tokens and at not in trade_set:
                        items.append((at, sym))

        total          = len(items)
        _sample_logged = False
        print(f"[Kotak] token map: exch={exch_seg}, cache_size={len(cache)}, items={total}")
        for angel_token, tradingsymbol in items:
            kotak_sym = self._angel_to_kotak_symbol(tradingsymbol)
            if not kotak_sym:
                continue
            is_trade = angel_token in trade_set
            print(f"[Kotak] {'TRADE' if is_trade else 'OC   '} {tradingsymbol!r:30s} → {kotak_sym!r}")

            if cache:
                if kotak_sym in cache:
                    print(f"[Kotak]   cache HIT  → sym={kotak_sym}")
                    mapping[kotak_sym] = angel_token
                    continue
                print(f"[Kotak]   cache MISS")
                if angel_token not in trade_set:
                    continue

            if angel_token not in trade_set:
                continue
            try:
                results = self.kotak.search_scrip(
                    exchange_segment=exch_seg, symbol=kotak_sym)
                matched = False
                if isinstance(results, list):
                    if not _sample_logged and results:
                        avail = [r.get("pTrdSymbol") or r.get("symbol") or ""
                                 for r in results[:3]]
                        print(f"[Kotak] sample results for '{kotak_sym}': {avail}")
                        _sample_logged = True
                    elif not _sample_logged and not results:
                        print(f"[Kotak] search_scrip('{exch_seg}', '{kotak_sym}') → empty")
                        _sample_logged = True
                    for r in results:
                        trd_sym = str(r.get("pTrdSymbol") or r.get("symbol") or r.get("sym", ""))
                        if trd_sym == kotak_sym and trd_sym:
                            mapping[trd_sym] = angel_token
                            matched = True
                            break
                        elif not matched and trd_sym and kotak_sym[-4:] in trd_sym:
                            mapping[trd_sym] = angel_token
                            matched = True
                elif isinstance(results, dict):
                    for r in (results.get("data") or []):
                        trd_sym = str(r.get("pTrdSymbol") or r.get("symbol") or "")
                        if trd_sym and (trd_sym == kotak_sym or kotak_sym[-4:] in trd_sym):
                            mapping[trd_sym] = angel_token
                            break
            except Exception as e:
                self.log(f"⚠️  Kotak token lookup failed for {tradingsymbol}: {e}")

        trade_mapped = sum(1 for t in mapping.values() if t in trade_set)
        oc_mapped    = len(mapping) - trade_mapped
        self.log(f"📡 Kotak token map: {trade_mapped} trade + {oc_mapped} OC = "
                 f"{len(mapping)}/{total} tokens mapped "
                 f"({'cache' if cache else 'search_scrip'})")
        if trade_mapped == 0 and len(trade_set) > 0:
            self.log(f"⚠️  Kotak trade tokens not mapped — check exchange: {exch_seg}, "
                     f"index: {index}")
        return mapping

    def _build_dhan_token_map(self, selected, oc_tokens=None):
        """Build Dhan security_id → angel_token mapping."""
        mapping = {}
        if not self.dhan_logged_in:
            return mapping

        if not getattr(self, "_dhan_scrip_loaded", False):
            try:
                import csv as _csv
                csv_path = getattr(self, "_dhan_scrip_master_path", None)
                if csv_path and os.path.exists(csv_path):
                    self.log("🔄 Dhan: loading scrip master from cache...")
                    open_fn = lambda: open(csv_path, encoding="utf-8")
                else:
                    import requests as _req, io as _io
                    self.log("🔄 Dhan: downloading scrip master...")
                    r = _req.get(
                        "https://images.dhan.co/api-data/api-scrip-master.csv",
                        timeout=20)
                    r.raise_for_status()
                    _text = r.text
                    open_fn = lambda: _io.StringIO(_text)
                if not hasattr(self, "_dhan_scrip_cache"):
                    self._dhan_scrip_cache = {}
                count = 0
                with open_fn() as _f:
                    for row in _csv.DictReader(_f):
                        if (row.get("SEM_SEGMENT") not in ("D", "B")
                                or row.get("SEM_INSTRUMENT_NAME") not in ("OPTIDX", "OPTFUT", "OPTSTK")):
                            continue
                        sid    = row.get("SEM_SMST_SECURITY_ID", "").strip()
                        sym    = row.get("SEM_TRADING_SYMBOL", "").strip()
                        expiry = row.get("SEM_EXPIRY_DATE", "").strip()
                        strike = row.get("SEM_STRIKE_PRICE", "").strip()
                        opt_t  = row.get("SEM_OPTION_TYPE", "").strip()
                        if not (sid and sym and expiry and strike and opt_t):
                            continue
                        root = sym.split("-")[0]
                        date_str = expiry[:10]
                        try:
                            strike_int = int(float(strike))
                        except ValueError:
                            continue
                        self._dhan_scrip_cache[(root, date_str, strike_int, opt_t)] = sid
                        count += 1
                self._dhan_scrip_loaded = True
                self.log(f"📡 Dhan scrip master loaded: {count} F&O option entries")
            except Exception as e:
                self.log(f"⚠️  Dhan token map error: {e}")
                return mapping

        from app.order_manager import OrderManagerMixin as _OM

        items = [(angel_token, tradingsymbol)
                 for _, _, angel_token, tradingsymbol in selected]

        if oc_tokens:
            trade_angel_tokens = {t for _, _, t, _ in selected}
            for row in self.oc_data:
                for tok_key, sym_key in [("ce_token", "ce_sym"), ("pe_token", "pe_sym")]:
                    at  = row.get(tok_key, "")
                    sym = row.get(sym_key, "")
                    if at and sym and at in oc_tokens and at not in trade_angel_tokens:
                        items.append((at, sym))

        total = len(items)
        for angel_token, tradingsymbol in items:
            key = _OM._parse_angel_option_symbol(tradingsymbol)
            if key is None:
                self.log(f"⚠️  Dhan: cannot parse '{tradingsymbol}'")
                continue
            did = self._dhan_scrip_cache.get(key)
            if did:
                mapping[did] = angel_token
                self._dhan_token_cache[angel_token] = did
            else:
                self.log(f"⚠️  Dhan: no match for {tradingsymbol} (key={key})")

        self.log(f"📡 Dhan token map: {len(mapping)}/{total} tokens mapped")
        return mapping

    # ==========================================================
    # PRE-CONNECT DATA FEED
    # ==========================================================
    def connect_data_feed(self):
        """Connect the selected WebSocket data feed."""
        feed = self.data_feed_broker_var.get()
        self.log(f"🔄 Connecting {feed} data feed WebSocket...")
        self.state.feed_status = "orange"
        self.ws.broadcast_sync({"type": "feed_status", "color": "orange"})

        if feed == "Angel":
            self.selected_feed = "Angel"
            self.state.feed_status = "green"
            self.ws.broadcast_sync({"type": "feed_status", "color": "green"})
            self.log("✅ Angel data feed selected (connects on OC refresh / Start Bot)")

        elif feed == "Dhan":
            if not getattr(self, "dhan_logged_in", False):
                self.log("❌ Dhan not logged in — login first")
                self.state.feed_status = "red"
                self.ws.broadcast_sync({"type": "feed_status", "color": "red"})
                return
            threading.Thread(target=self._connect_dhan_feed,
                             daemon=True, name="dhan-preconnect").start()

        elif feed == "Kotak":
            if not getattr(self, "kotak_logged_in", False):
                self.log("❌ Kotak not logged in — login first")
                self.state.feed_status = "red"
                self.ws.broadcast_sync({"type": "feed_status", "color": "red"})
                return
            self.log("ℹ️  Kotak pre-connect not yet implemented — will connect on Start Bot")
            self.selected_feed = "Kotak"
            self.state.feed_status = "green"
            self.ws.broadcast_sync({"type": "feed_status", "color": "green"})

    def _connect_dhan_feed(self):
        """Background thread: build Dhan token map from OC data and start WebSocket."""
        try:
            prev = getattr(self, "active_feed_engine", None)
            if prev is not None:
                try:
                    prev.stop()
                except Exception:
                    pass
                self.active_feed_engine = None

            oc_tokens = [row[k] for row in self.oc_data
                         for k in ("ce_token", "pe_token") if row.get(k)]
            dhan_map = self._build_dhan_token_map([], oc_tokens)

            from engines.dhan_data_engine import DhanDataEngine
            index = self.index_var.get().upper()
            dhan_exch_const = (DhanDataEngine.BSE_FNO
                               if index in ("SENSEX", "BANKEX")
                               else DhanDataEngine.NSE_FNO)
            exch_map = {did: dhan_exch_const for did in dhan_map}

            dde = DhanDataEngine(self.dhan_context, dhan_map)
            dde._app_ref = self

            def _on_tick(token, ltp, cum_vol, now):
                self.update_oc_ltp(token, ltp)
                if token in self.state.strike_rows:
                    self.ws.broadcast_sync(
                        self._strike_ltp_msg(token, ltp))
                with self.lock:
                    st = self.strike_state.get(token)
                    if st:
                        st["ltp"] = ltp
                # Drive SL/target and P&L for any open trade on this token
                st_t = self.strike_state.get(token)
                if st_t and st_t.get("trade_open") and self.tee:
                    self.tee.on_tick(token, ltp)

            dde.on_tick_cb = _on_tick
            if dhan_map:
                dde.subscribe(list(dhan_map.keys()), exch_map=exch_map)
            else:
                self.log("⚠️  Dhan: no OC tokens mapped — refresh OC then reconnect")

            self.active_feed_engine = dde
            self.selected_feed = "Dhan"
            self.state.feed_status = "green"
            self.ws.broadcast_sync({"type": "feed_status", "color": "green"})
            self.log(f"✅ Dhan data feed connected ({len(dhan_map)} OC tokens)")
        except Exception as e:
            self.log(f"❌ Dhan pre-connect failed: {e}")
            self.state.feed_status = "red"
            self.ws.broadcast_sync({"type": "feed_status", "color": "red"})

    def _start_broker_pipelines(self, selected, exch, lot_size, seed_data, oc_tokens):
        """
        Start ONE data pipeline based on the Data Feed dropdown selection.
        """
        feed = self.data_feed_broker_var.get()
        self.oc_feed_var.set(feed)
        self._broker_pipelines = {}

        trade_tokens = [t for _, _, t, _ in selected]
        broker_ss    = {t: self._init_strike_state(t, s, o, sym, exch, lot_size)
                        for s, o, t, sym in selected}

        with self.lock:
            for token, bss in broker_ss.items():
                existing = self.strike_state.get(token)
                if existing and existing.get("ltp"):
                    bss["ltp"] = existing["ltp"]
            self.strike_state = broker_ss

        def _register_tokens(ce):
            for token, data in self.strike_state.items():
                sd = seed_data.get(token, {})
                ce.register_token(
                    token,
                    lot_size=data["lot_size"],
                    seed_df=sd.get("df"),
                    seed_last_cum_vol=sd.get("last_cum_vol", 0),
                    seed_current_candle=sd.get("current_candle"),
                    seed_last_candle_minute=sd.get("last_candle_minute"),
                )

        def _make_on_tick(ce, tee):
            def _on_tick(token, ltp, cum_vol, now):
                ce._on_tick(token, ltp, cum_vol, now)
                self.update_oc_ltp(token, ltp)
                if token in self.state.strike_rows:
                    self.ws.broadcast_sync(
                        self._strike_ltp_msg(token, ltp))
                with self.lock:
                    st = self.strike_state.get(token)
                    if st:
                        st["ltp"] = ltp
                        if (not st["trade_open"]
                                and not st["entry_taken_today"]
                                and not st["order_in_progress"]):
                            if self.entry_band_hit(ltp):
                                st["entry_band_triggered"] = True
                st_shared = self.strike_state.get(token)
                if st_shared and st_shared["trade_open"]:
                    tee.on_tick(token, ltp)
            return _on_tick

        # ── Angel pipeline ────────────────────────────────────
        if feed == "Angel":
            if not self.angel_logged_in:
                self.log("❌ Data Feed set to Angel but Angel not logged in")
                return
            oce_exch_map  = {"NFO": 2, "BFO": 4, "MCX": 5}
            token_list_ws = [{"exchangeType": oce_exch_map.get(exch, 2),
                               "tokens": trade_tokens + oc_tokens}]

            oce_a = OptionChainEngine(
                self.jwt_token, config.API_KEY,
                self.client_code, self.feed_token)
            oce_a.subscribe(token_list_ws)
            oce_a.app_ref = self

            ce_a  = CandleEngine(oce_a,
                                 interval=self.live_interval_var.get(),
                                 ema_period=self.ema_period_var.get())
            _register_tokens(ce_a)

            tee_a = TradeExecutionEngine(self)

            def _on_candle_a(token, df, _tee=tee_a, _oce=oce_a):
                ltp = _oce.get_ltp(token) or (self.strike_state.get(token) or {}).get("ltp")
                st  = self.strike_state.get(token)
                if ltp and st and st["trade_open"]:
                    _tee.on_tick(token, ltp)
                if ltp and self._check_entry_signal(token, ltp, df):
                    self._on_signal_broker(token, ltp, df, broker="angel")

            ce_a.on_candle_close = _on_candle_a
            oce_a.on_tick_cb = _make_on_tick(ce_a, tee_a)
            self._broker_pipelines["angel"] = {
                "oce": oce_a, "ce": ce_a, "tee": tee_a,
                "strike_state": broker_ss,
            }
            self.log("🟢 Angel pipeline started (data feed)")

        # ── Kotak pipeline ────────────────────────────────────
        elif feed == "Kotak":
            if not self.kotak_logged_in:
                self.log("❌ Data Feed set to Kotak but Kotak not logged in")
                return
            from engines.kotak_data_engine import KotakDataEngine
            kotak_map = self._build_kotak_token_map(selected, oc_tokens)
            _k_exch_seg = {"SENSEX": "bse_fo", "CRUDEOIL": "mcx_fo"}.get(
                self.index_var.get().upper(), "nse_fo")
            kde_k = KotakDataEngine(self.kotak, kotak_map,
                                    exchange_segment=_k_exch_seg)

            ce_k  = CandleEngine(kde_k,
                                  interval=self.live_interval_var.get(),
                                  ema_period=self.ema_period_var.get())
            _register_tokens(ce_k)

            tee_k = TradeExecutionEngine(self)

            def _on_candle_k(token, df, _tee=tee_k, _kde=kde_k):
                ltp = _kde.get_ltp(token) or (self.strike_state.get(token) or {}).get("ltp")
                st  = self.strike_state.get(token)
                if ltp and st and st["trade_open"]:
                    _tee.on_tick(token, ltp)
                if ltp and self._check_entry_signal(token, ltp, df):
                    self._on_signal_broker(token, ltp, df, broker="kotak")

            ce_k.on_candle_close = _on_candle_k
            kde_k.on_tick_cb = _make_on_tick(ce_k, tee_k)

            if kotak_map:
                kde_k.subscribe(list(kotak_map.keys()))
            else:
                print("KotakDataEngine: kotak_map EMPTY — subscribe() skipped")
                self.log("⚠️  Kotak: no tokens mapped — WS subscription skipped (Manual mode OK)")

            self._broker_pipelines["kotak"] = {
                "kde": kde_k, "ce": ce_k, "tee": tee_k,
                "strike_state": broker_ss,
            }
            self.log("🟢 Kotak pipeline started (data feed)")

        # ── Dhan pipeline ─────────────────────────────────────
        elif feed == "Dhan":
            if not self.dhan_logged_in:
                self.log("❌ Data Feed set to Dhan but Dhan not logged in")
                return
            from engines.dhan_data_engine import DhanDataEngine

            dhan_map = self._build_dhan_token_map(selected, oc_tokens)
            index          = self.index_var.get().upper()
            dhan_exch_const = DhanDataEngine.BSE_FNO if index in ("SENSEX", "BANKEX") else DhanDataEngine.NSE_FNO
            dhan_exch_map  = {did: dhan_exch_const for did in dhan_map}

            prev = getattr(self, "active_feed_engine", None)
            if prev is not None:
                try:
                    prev.stop()
                except Exception:
                    pass
                self.active_feed_engine = None
            dde_d = DhanDataEngine(self.dhan_context, dhan_map)
            dde_d._app_ref = self

            ce_d  = CandleEngine(dde_d,
                                  interval=self.live_interval_var.get(),
                                  ema_period=self.ema_period_var.get())

            def _register_tokens_dhan(ce):
                for token, data in self.strike_state.items():
                    sd = seed_data.get(token, {})
                    ce.register_token(
                        token,
                        lot_size=data["lot_size"],
                        seed_df=sd.get("df"),
                        seed_last_cum_vol=0,
                        seed_current_candle=sd.get("current_candle"),
                        seed_last_candle_minute=sd.get("last_candle_minute"),
                    )
            _register_tokens_dhan(ce_d)

            tee_d = TradeExecutionEngine(self)

            def _on_candle_d(token, df, _tee=tee_d, _dde=dde_d):
                ltp = _dde.get_ltp(token) or (self.strike_state.get(token) or {}).get("ltp")
                st  = self.strike_state.get(token)
                if ltp and st and st["trade_open"]:
                    _tee.on_tick(token, ltp)
                if ltp and self._check_entry_signal(token, ltp, df):
                    self._on_signal_broker(token, ltp, df, broker="dhan")

            ce_d.on_candle_close = _on_candle_d
            dde_d.on_tick_cb = _make_on_tick(ce_d, tee_d)

            if dhan_map:
                dde_d.subscribe(list(dhan_map.keys()), exch_map=dhan_exch_map)
            else:
                self.log("⚠️  Dhan: no tokens mapped — WS subscription skipped (Manual mode OK)")

            self._broker_pipelines["dhan"] = {
                "dde": dde_d, "ce": ce_d, "tee": tee_d,
                "strike_state": broker_ss,
            }
            self.log("🟢 Dhan pipeline started (data feed)")

        else:
            self.log(f"❌ Unknown data feed broker '{feed}' — check Data Feed dropdown")
            return

        # Supplemental Angel OC WebSocket (Kotak fallback only)
        kotak_oc_covered = (feed == "Kotak"
                            and bool(getattr(self, "_kotak_scrip_cache", {}).get(
                                {"SENSEX": "bse_fo", "CRUDEOIL": "mcx_fo"}.get(
                                    self.index_var.get().upper(), "nse_fo"))))
        if (feed == "Kotak" and not kotak_oc_covered
                and self.angel_logged_in and oc_tokens):
            oce_exch_map = {"NFO": 2, "BFO": 4, "MCX": 5}
            oc_token_list = [{"exchangeType": oce_exch_map.get(exch, 2),
                              "tokens": oc_tokens}]
            oce_oc = OptionChainEngine(
                self.jwt_token, config.API_KEY,
                self.client_code, self.feed_token)
            oce_oc.subscribe(oc_token_list)

            def _on_tick_oc(token, ltp, cum_vol, now):
                self.update_oc_ltp(token, ltp)
                if token in self.state.strike_rows:
                    self.ws.broadcast_sync(
                        self._strike_ltp_msg(token, ltp))
                with self.lock:
                    st = self.strike_state.get(token)
                    if st:
                        st["ltp"] = ltp
                if (token in self.strike_state
                        and self.ce is not None
                        and getattr(self, 'oce', None) is not None
                        and self.oce.get_ltp(token) is None):
                    self.ce._on_tick(token, ltp, cum_vol, now)
                # Drive SL/target checks and P&L for open trades on OC tokens
                st_oc = self.strike_state.get(token)
                if st_oc and st_oc.get("trade_open") and self.tee:
                    self.tee.on_tick(token, ltp)

            oce_oc.on_tick_cb = _on_tick_oc
            self._oc_engine = oce_oc
            self.log("📡 Angel OC WebSocket started for live OC display")

        # Backward-compat references
        first     = next(iter(self._broker_pipelines.values()))
        self.oce  = first.get("oce") or first.get("kde") or first.get("dde")
        self.ce   = first.get("ce")
        self.tee  = first.get("tee")
        self.log(f"📡 Data feed: {feed} | Orders → all checked brokers")

    def _check_entry_signal(self, token, ltp, df):
        """Return True when entry conditions are met for the given token/ltp/df."""
        if self.trade_exec_mode_var.get() == "Manual":
            return False
        st = self.strike_state.get(token)
        if not st or st["trade_open"] or st["entry_taken_today"] or st["order_in_progress"]:
            return False
        if df is None or len(df) < 5:
            return False
        mode = self.entry_mode_var.get()
        if mode == "MARKET":
            return True
        elif mode == "PRICE_BAND":
            if not st["entry_band_triggered"]:
                if self.entry_band_hit(ltp):
                    st["entry_band_triggered"] = True
            return st["entry_band_triggered"]
        elif mode == "VWAP_RECLAIM":
            ep = self.vwap_reclaim_entry(df)
            return ep is not None and ltp >= ep
        elif mode == "RULE_BUILDER":
            return self.eval_rule_builder(df, ltp)
        return False

    def _update_ltp_ui(self, token, ltp):
        """Thread-safe update of Strike LTP and OC LTP."""
        if token in self.state.strike_rows:
            self.ws.broadcast_sync(self._strike_ltp_msg(token, ltp))
        self.update_oc_ltp(token, ltp)

    def _on_signal_broker(self, token, ltp, df, broker):
        """Called by a broker-specific QFE when entry conditions are met."""
        if self.trade_exec_mode_var.get() == "Manual":
            return
        if (self.entry_mode_var.get() == "RULE_BUILDER"
                and getattr(self, "pinbar_auto_atm_var", None)
                and self.pinbar_auto_atm_var.get()
                and getattr(self, "_pinbar_candle_a", None)
                and getattr(self, "_pinbar_b_confirmed", False)):
            self._execute_pinbar_atm_trade(ltp, broker)
            return
        st = self.strike_state.get(token)
        if not st or st["trade_open"] or st["entry_taken_today"]:
            return
        self.open_trade(token, ltp, broker=broker)

    def _execute_pinbar_atm_trade(self, ltp, broker):
        """Fire a trade using dynamic ATM derived from the Pinbar Candle A high."""
        ca = getattr(self, "_pinbar_candle_a", None)
        if ca is None:
            return
        try:
            pinbar_high = float(ca["high"])
            pinbar_low  = float(ca["low"])
        except (KeyError, TypeError, ValueError):
            self.log("⚠️  Pinbar ATM trade: invalid candle A data")
            return

        atm, step = self.calculate_atm(pinbar_high)
        mapped = self.map_strikes_to_tokens([(atm, "CE")])
        if not mapped:
            self.log(f"⚠️  Pinbar ATM trade: no CE token found for strike {atm}")
            return

        strike, opt_type, p_token, tradingsymbol = mapped[0]

        if p_token not in self.strike_state:
            index = self.index_var.get().upper()
            exch  = {"NIFTY": "NFO", "BANKNIFTY": "NFO",
                     "SENSEX": "BFO"}.get(index, "NFO")
            lot_size = 1
            for s in self.instrument_master:
                if s.get("token") == p_token:
                    try:
                        lot_size = int(s.get("lotsize", 1))
                    except (TypeError, ValueError):
                        lot_size = 1
                    break
            with self.lock:
                self.strike_state[p_token] = {
                    "exchange":             exch,
                    "tradingsymbol":        tradingsymbol,
                    "lot_size":             lot_size,
                    "strike":               strike,
                    "type":                 opt_type,
                    "trade_open":           False,
                    "entry_taken_today":    False,
                    "order_in_progress":    False,
                    "entry_price":          None,
                    "highest_price":        0,
                    "sl":                   None,
                    "targets":              [],
                    "targets_hit":          [],
                    "entry_band_triggered": False,
                    "gexp_override":        False,
                    "gexp_method":          "none",
                    "gexp_tsl_step":        0,
                    "ltp":                  None,
                }
            self._add_strike_ltp_row(p_token, strike, opt_type, lot_size)

        st = self.strike_state.get(p_token)
        if not st or st["trade_open"] or st["entry_taken_today"]:
            return

        sl_pts = pinbar_high - pinbar_low
        rr     = float(self.pinbar_rr_var.get()) if hasattr(self, "pinbar_rr_var") else 2.0
        self._manual_sl_override  = sl_pts
        self._manual_tgt_override = sl_pts * rr

        self.log(
            f"📌 Pinbar ATM trade: strike={atm} CE  SL={sl_pts:.0f}pts  "
            f"Tgt={sl_pts * rr:.0f}pts  (Candle A high={pinbar_high})"
        )

        self.open_trade(p_token, ltp, broker=broker)

        self._pinbar_candle_a    = None
        self._pinbar_b_confirmed = False

    def _save_live_trades(self):
        file_name = f"Strategy2_Trades_{dt.datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
        folder    = self.output_folder.get()
        file_path = os.path.join(folder, file_name)
        try:
            os.makedirs(folder, exist_ok=True)
            with pd.ExcelWriter(file_path, engine="xlsxwriter") as writer:
                wb      = writer.book
                hdr_fmt = wb.add_format({"bold": True, "bg_color": "#1e3a5f",
                                          "font_color": "white", "border": 1})
                key_fmt = wb.add_format({"bold": True, "bg_color": "#2b2b2b",
                                          "font_color": "#00e676", "border": 1})
                val_fmt = wb.add_format({"bg_color": "#1e1e1e",
                                          "font_color": "white", "border": 1})
                ws = wb.add_worksheet("Summary")
                writer.sheets["Summary"] = ws
                ws.set_column(0, 0, 28)
                ws.set_column(1, 1, 30)
                gexp_on     = self.gexp_override_var.get()
                gexp_method = self.gexp_method_var.get()
                params = [
                    ("Trade Date",    dt.datetime.now().strftime("%d %b %Y")),
                    ("Trade Mode",    self.trade_mode_var.get()),
                    ("Index",         self.index_var.get()),
                    ("Spot Time",     self.spot_entry.get_value()),
                    ("Candle Interval", self.live_interval_var.get()),
                    ("Entry Method",  self.entry_mode_var.get()),
                    ("Entry Price",   self.numeric_entries["Entry Price"].get_value() or "—"),
                    ("Tolerance",     self.numeric_entries["Tolerance"].get_value() or "—"),
                    ("SL Points",     self.numeric_entries["SL Points"].get_value() or "—"),
                    ("Target Points", self.numeric_entries["Target Points"].get_value() or "—"),
                    ("--- TSL ---",   ""),
                    ("TSL Enabled",   self.enable_tsl_var.get()),
                    ("TSL Step",      self.tsl_step_var.get()),
                    ("--- GExp ---",  ""),
                    ("GExp Override", gexp_on),
                    ("GExp Method",   "Approach 1" if gexp_method == "approach1"
                                      else "Approach 2" if gexp_on else "—"),
                    ("GExp SL %",     f"{self.gexp_sl_pct_var.get()}%" if gexp_on else "—"),
                    ("GExp R:R",      self.gexp_rr_var.get() if (gexp_on and gexp_method == "approach1") else "—"),
                    ("GExp TSL Step", self.gexp_tsl_step_var.get() if (gexp_on and gexp_method == "approach2") else "—"),
                    ("--- Stats ---", ""),
                    ("Total Trades",  len(self.completed_trades)),
                    ("Total P&L",     round(sum(t.get("P&L", 0) for t in self.completed_trades), 2)),
                ]
                ws.write(0, 0, "Parameter", hdr_fmt)
                ws.write(0, 1, "Value",     hdr_fmt)
                for r, (k, v) in enumerate(params, start=1):
                    if str(k).startswith("---"):
                        ws.write(r, 0, k, hdr_fmt)
                        ws.write(r, 1, "", hdr_fmt)
                    else:
                        ws.write(r, 0, k, key_fmt)
                        ws.write(r, 1, str(v), val_fmt)

                df_trades = pd.DataFrame(self.completed_trades)
                df_trades.to_excel(writer, sheet_name="Trades", index=False)

                if self.ce:
                    for token, st in self.strike_state.items():
                        df = self.ce.get_candles(token)
                        if df is None or df.empty:
                            continue
                        symbol = f"{st['strike']}{st['type']}"
                        out    = df.copy()
                        out["time"] = pd.to_datetime(out["time"])
                        if out["time"].dt.tz is not None:
                            out["time"] = out["time"].dt.tz_localize(None)
                        sheet = f"{symbol}_{token}"[:31]
                        out.to_excel(writer, sheet_name=sheet, index=False)

            print("Trades saved:", file_path)
            self.state.status = f"Trades Saved: {file_name}"
            self.ws.broadcast_sync({"type": "status", "value": self.state.status})
            self.log(f"✅ Trades saved: {file_path}")
        except Exception as e:
            print("Save error:", e)
            self.state.status = f"Save error: {e}"
            self.ws.broadcast_sync({"type": "status", "value": self.state.status})
            self.log(f"❌ Save error: {e}")

