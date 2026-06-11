import threading
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import time
import re
import requests

import pandas as pd

import config


class OptionChainMixin:
    """Instrument helpers, option chain panel, token mapping, LTP polling."""

    def get_lot_size(self):
        idx = self.index_var.get().upper()
        return {"NIFTY": 65, "BANKNIFTY": 30, "SENSEX": 20}.get(idx, 1)

    def is_market_open(self):
        now = dt.datetime.now().time()
        return dt.time(9, 15) <= now <= dt.time(15, 30)

    def update_expiry_list(self):
        if not self.instrument_master:
            return
        index = self.index_var.get().upper()
        expiries_raw = set()
        for x in self.instrument_master:
            name = x.get("name", "").upper()
            inst = x.get("instrumenttype", "")
            exch = x.get("exch_seg", "")
            if index == "CRUDEOIL":
                if name == "CRUDEOIL" and exch == "MCX" and "OPT" in inst:
                    expiries_raw.add(x.get("expiry"))
            else:
                if name == index and "OPT" in inst:
                    expiries_raw.add(x.get("expiry"))

        def parse_expiry(e):
            for fmt in ("%d%b%Y", "%Y-%m-%d"):
                try:
                    return dt.datetime.strptime(e, fmt)
                except Exception:
                    pass
            return dt.datetime.max

        expiries = sorted(expiries_raw, key=parse_expiry)
        self.state.expiry_list = expiries
        if expiries:
            self.expiry_var.set(expiries[0])
            self.ws.broadcast_sync({
                "type":    "expiry_list",
                "expiries": expiries,
                "selected": expiries[0],
            })
            # Rebuild option chain with the new default expiry
            threading.Thread(target=self.refresh_option_chain,
                             daemon=True, name="oc-expiry-init").start()

    def get_market_tokens(self):
        tokens = {}
        crude_contracts = []
        for s in self.instrument_master:
            name = s.get("name", "").upper()
            exch = s.get("exch_seg", "")
            inst = s.get("instrumenttype", "")
            expiry = s.get("expiry")
            if name in ["NIFTY", "BANKNIFTY"] and exch == "NSE" and not expiry:
                tokens[name] = {"token": s.get("token"), "exchange": exch}
            if name == "SENSEX" and exch == "BSE" and not expiry:
                tokens["SENSEX"] = {"token": s.get("token"), "exchange": "BSE"}
            if name == "CRUDEOIL" and exch == "MCX" and inst == "FUTCOM":
                crude_contracts.append(s)
        nearest = self.get_nearest_crude_token()
        if nearest:
            tokens["CRUDEOIL"] = {"token": nearest["token"], "exchange": "MCX"}
        print("Market Tokens:", tokens)
        return tokens

    def get_nearest_crude_token(self):
        crude = [s for s in self.instrument_master
                 if s.get("name", "").upper() == "CRUDEOIL"
                 and s.get("exch_seg") == "MCX"
                 and s.get("instrumenttype", "") == "FUTCOM"
                 and "CRUDEOILM" not in s.get("symbol", "")]
        if not crude:
            return None
        crude.sort(key=lambda x: dt.datetime.strptime(x["expiry"], "%d%b%Y"))
        return crude[0]

    def get_spot_token(self):
        index = self.index_var.get().upper()
        for s in self.instrument_master:
            name   = s.get("name", "").upper()
            exch   = s.get("exch_seg", "")
            expiry = s.get("expiry")
            if index in ["NIFTY", "BANKNIFTY"]:
                if name == index and exch == "NSE" and not expiry:
                    return s.get("token"), "NSE"
            if index == "SENSEX":
                if name == "SENSEX" and exch == "BSE" and not expiry:
                    return s.get("token"), "BSE"
            if index == "CRUDEOIL":
                nearest = self.get_nearest_crude_token()
                if nearest:
                    return nearest["token"], "MCX"
        return None, None

    def _align_spot_to_candle_close(self, spot_time, interval_str):
        """
        Aligns a user-specified spot time to the CLOSE of the candle
        that contains that time for the given interval.
        """
        total_minutes = spot_time.hour * 60 + spot_time.minute
        norm = interval_str.replace("min", "").replace("M", "")
        try:
            mins = int(norm)
        except ValueError:
            mins = 1
        candle_open_minutes = (total_minutes // mins) * mins if mins > 1 else total_minutes

        aligned_hour   = candle_open_minutes // 60
        aligned_minute = candle_open_minutes % 60
        return dt.time(aligned_hour, aligned_minute)

    def get_spot_price_at_time(self, spot_time):
        """
        Fetch the CLOSE price of the candle whose open == aligned_candle_time.
        """
        token, exch = self.get_spot_token()
        if not token:
            return None
        try:
            interval_str    = self.live_interval_var.get()
            aligned_time    = self._align_spot_to_candle_close(spot_time, interval_str)

            interval_map    = {"1min": "ONE_MINUTE", "1M": "ONE_MINUTE",
                               "3min": "THREE_MINUTE", "3M": "THREE_MINUTE",
                               "5min": "FIVE_MINUTE", "5M": "FIVE_MINUTE",
                               "15M": "FIFTEEN_MINUTE", "30M": "THIRTY_MINUTE"}
            api_interval    = interval_map.get(interval_str, "ONE_MINUTE")

            now             = dt.datetime.now()
            candle_open_dt  = now.replace(hour=aligned_time.hour,
                                          minute=aligned_time.minute,
                                          second=0, microsecond=0)
            fetch_from = candle_open_dt - dt.timedelta(minutes=5)
            fetch_to   = candle_open_dt + dt.timedelta(minutes=10)

            params = {
                "exchange":    exch,
                "symboltoken": token,
                "interval":    api_interval,
                "fromdate":    fetch_from.strftime("%Y-%m-%d %H:%M"),
                "todate":      fetch_to.strftime("%Y-%m-%d %H:%M"),
            }
            resp = self.smart.getCandleData(params)
            if resp and resp.get("status"):
                data = resp.get("data", [])
                if data:
                    for row in reversed(data):
                        try:
                            row_dt = pd.to_datetime(row[0])
                            if row_dt.tzinfo is not None:
                                row_dt = row_dt.tz_convert("Asia/Kolkata").tz_localize(None)
                            else:
                                row_dt += pd.Timedelta(hours=5, minutes=30)
                            row_dt_naive = row_dt.replace(second=0, microsecond=0)
                            if row_dt_naive == candle_open_dt:
                                close_price = float(row[4])
                                print(f"[SpotAlign] interval={interval_str} "
                                      f"user_spot={spot_time} → "
                                      f"candle_open={aligned_time} → close={close_price}")
                                return close_price
                        except Exception:
                            pass
                    return float(data[-1][4])
        except Exception as e:
            print("Spot fetch error:", e)
        return None

    def calculate_atm(self, spot):
        index = self.index_var.get().upper()
        step  = {"SENSEX": 100, "NIFTY": 50,
                 "BANKNIFTY": 100, "CRUDEOIL": 50}.get(index, 50)
        atm   = round(spot / step) * step
        return int(atm), step

    def is_institutional_round(self, atm):
        index = self.index_var.get().upper()
        mod   = {"SENSEX": 500, "NIFTY": 100, "BANKNIFTY": 500}.get(index, 1)
        return atm % mod == 0

    def generate_strikes(self, atm, step):
        mode    = self.strike_mode_var.get()
        index   = self.index_var.get().upper()
        strikes = []
        if mode == "ROUND":
            if self.is_institutional_round(atm):
                strikes += [(atm, "CE"), (atm, "PE")]
            return strikes
        if mode == "LEGACY":
            lmap = {"NIFTY":     {"ATM":0,"+1":50, "-1":-50,"+2":100,"-2":-100},
                    "BANKNIFTY": {"ATM":0,"+1":100,"-1":-100,"+2":200,"-2":-200},
                    "SENSEX":    {"ATM":0,"+1":100,"-1":-100,"+2":200,"-2":-200}}
            step_levels = lmap.get(index, {"ATM": 0})
            for level, gap in step_levels.items():
                if not self.state.legacy_gap_vars.get(level, False):
                    continue
                sp = atm + gap
                if sp % step == 0:
                    strikes += [(sp, "CE"), (sp, "PE")]
            return strikes
        if mode == "RELATIVE":
            for level, types in self.state.directional_vars.items():
                for opt_type, enabled in types.items():
                    if not enabled:
                        continue
                    if level == "ATM":
                        sp = atm
                    else:
                        direction  = 1 if level.startswith("+") else -1
                        multiplier = int(level.replace("+", "").replace("-", ""))
                        # Each unit = one index step (50 for NIFTY, 100 for others)
                        gap = multiplier * step
                        sp  = atm + direction * gap
                    if sp % step == 0:
                        strikes.append((sp, opt_type))
            return strikes
        if mode == "CUSTOM_RANGE":
            from_offset = self.custom_range_from_var.get()
            to_offset   = self.custom_range_to_var.get()
            include_ce  = self.custom_range_ce_var.get()
            include_pe  = self.custom_range_pe_var.get()
            lo = min(from_offset, to_offset)
            hi = max(from_offset, to_offset)
            # offsets are strike-level steps (e.g. -2 = ATM-2 strikes, 0 = ATM)
            for level in range(lo, hi + 1):
                sp = atm + level * step
                if include_ce:
                    strikes.append((sp, "CE"))
                if include_pe:
                    strikes.append((sp, "PE"))
            return strikes
        return strikes

    def map_strikes_to_tokens(self, strikes):
        expiry = self.expiry_var.get()
        index  = self.index_var.get().upper()
        selected = []
        for strike, opt_type in strikes:
            for s in self.instrument_master:
                exch = s.get("exch_seg", "")
                if (s.get("name", "").upper() == index
                        and s.get("expiry") == expiry
                        and "OPT" in s.get("instrumenttype", "")):
                    if index in ["NIFTY", "BANKNIFTY"] and exch != "NFO":
                        continue
                    if index == "SENSEX" and exch != "BFO":
                        continue
                    raw_strike     = float(s.get("strike", 0))
                    display_strike = raw_strike / 100
                    if int(display_strike) == int(strike):
                        sym = s.get("symbol", "")
                        if opt_type == "CE" and sym.endswith("CE"):
                            selected.append((strike, opt_type,
                                             s.get("token"), sym))
                        if opt_type == "PE" and sym.endswith("PE"):
                            selected.append((strike, opt_type,
                                             s.get("token"), sym))
        return selected

    # ==========================================================
    # OPTION CHAIN PANEL  — build / refresh / select / add
    # ==========================================================

    def refresh_option_chain(self):
        """
        Build or rebuild the option chain data from instrument_master
        and broadcast to web clients.
        """
        if not self.instrument_master:
            self.log("⚠️  Load instrument master first (click 'Load Master')")
            return

        index  = self.index_var.get().upper()
        expiry = self.expiry_var.get()
        if not expiry:
            self.log("⚠️  Select an expiry first")
            return

        exch_filter = {"NIFTY": "NFO", "BANKNIFTY": "NFO",
                       "SENSEX": "BFO", "CRUDEOIL": "MCX"}.get(index, "NFO")

        ce_map = {}
        pe_map = {}
        for s in self.instrument_master:
            if (s.get("name", "").upper() != index):
                continue
            if s.get("expiry") != expiry:
                continue
            if "OPT" not in s.get("instrumenttype", ""):
                continue
            if s.get("exch_seg", "") != exch_filter:
                continue
            raw_strike = float(s.get("strike", 0))
            disp_strike = int(raw_strike / 100)
            sym = s.get("symbol", "")
            tok = s.get("token", "")
            if sym.endswith("CE"):
                ce_map[disp_strike] = {"token": tok, "symbol": sym}
            elif sym.endswith("PE"):
                pe_map[disp_strike] = {"token": tok, "symbol": sym}

        all_strikes = sorted(set(list(ce_map.keys()) + list(pe_map.keys())))
        if not all_strikes:
            self.log(f"⚠️  No options found for {index} expiry {expiry}")
            return

        # Try to find ATM from market LTP label or last known spot
        atm = None
        try:
            ltp_info = self.state.market_ltps.get(index)
            if ltp_info:
                ltp_txt = str(ltp_info.get("ltp", "--"))
            else:
                lbl = self.market_ltp_labels.get(index)
                ltp_txt = lbl.cget("text") if lbl else "--"
            if ltp_txt not in ("--", ""):
                spot = float(ltp_txt)
                atm, _ = self.calculate_atm(spot)
        except Exception:
            pass

        if atm:
            _, step = self.calculate_atm(atm)
            wanted = {atm + (i * step) for i in range(-4, 5)}
            display_strikes = sorted(s for s in all_strikes if s in wanted)
            if not display_strikes:
                close_strikes = sorted(all_strikes, key=lambda x: abs(x - atm))
                display_strikes = sorted(close_strikes[:9])
        else:
            # No spot price yet — show the middle 9 strikes so OC is visible
            mid = len(all_strikes) // 2
            display_strikes = all_strikes[max(0, mid - 4): mid + 5]

        self.oc_data = []
        for sp in display_strikes:
            ce_info = ce_map.get(sp, {})
            pe_info = pe_map.get(sp, {})
            self.oc_data.append({
                "strike"  : sp,
                "ce_token": ce_info.get("token", ""),
                "ce_sym"  : ce_info.get("symbol", ""),
                "pe_token": pe_info.get("token", ""),
                "pe_sym"  : pe_info.get("symbol", ""),
            })

        # Broadcast OC data to web clients
        self._render_oc_rows(atm)
        self.log(f"📊 Option chain loaded: {index} {expiry} "
                 f"({len(display_strikes)} strikes)")

        # Instant paint from tick_store
        for _eng in [self.oce, getattr(self, "_oc_engine", None)]:
            if not _eng:
                continue
            for row in self.oc_data:
                for token in (row["ce_token"], row["pe_token"]):
                    if token:
                        cached = _eng.tick_store.get(token)
                        if cached and cached.get("ltp", 0) > 0:
                            self.update_oc_ltp(token, cached["ltp"])

        # Subscribe OC tokens to live WebSocket if bot is running
        if self.is_running:
            exch_type_map = {"NFO": 2, "BFO": 4, "MCX": 5}
            oc_tokens = [row[k] for row in self.oc_data
                         for k in ("ce_token", "pe_token") if row.get(k)]
            if self.oce and hasattr(self.oce, 'sws') and self.oce.sws:
                _tlist = getattr(self.oce, '_token_list', None)
                known = set(_tlist[0]["tokens"]) if _tlist else set()
                new_tokens = [t for t in oc_tokens if t not in known]
                if new_tokens:
                    new_sub = [{"exchangeType": exch_type_map.get(exch_filter, 2),
                                 "tokens": new_tokens}]
                    try:
                        self.oce.sws.subscribe("optionchain_oc", 3, new_sub)
                        if _tlist:
                            _tlist[0]["tokens"].extend(new_tokens)
                        self.log(f"📡 OC subscribed live: {len(new_tokens)} new tokens")
                    except Exception as e:
                        self.log(f"⚠️  OC live subscription error: {e}")
            oc_eng = getattr(self, "_oc_engine", None)
            if oc_eng and hasattr(oc_eng, 'sws') and oc_eng.sws:
                _tlist2 = getattr(oc_eng, '_token_list', None)
                known2 = set(_tlist2[0]["tokens"]) if _tlist2 else set()
                new_tokens2 = [t for t in oc_tokens if t not in known2]
                if new_tokens2:
                    new_sub2 = [{"exchangeType": exch_type_map.get(exch_filter, 2),
                                  "tokens": new_tokens2}]
                    try:
                        oc_eng.sws.subscribe("optionchain_oc_refresh", 3, new_sub2)
                        if _tlist2:
                            _tlist2[0]["tokens"].extend(new_tokens2)
                        self.log(f"📡 OC supplemental WS subscribed: {len(new_tokens2)} new tokens")
                    except Exception as e:
                        self.log(f"⚠️  OC supplemental subscription error: {e}")

        if self.is_logged_in and not self.is_running:
            self._ensure_prerun_oc_engine()
            threading.Thread(target=self.fetch_oc_ltps_rest,
                             daemon=True, name="oc-ltp-init").start()

    def _render_oc_rows(self, atm=None):
        """Broadcast option chain data to web clients."""
        # Store ATM strike for reference
        self._oc_atm_strike = atm
        # Broadcast OC data with ATM info
        self.ws.broadcast_sync({
            "type": "oc_data",
            "atm":  atm,
            "rows": self.oc_data,
            "ltps": self.oc_ltps,
        })

    def _oc_select(self, strike, opt_type, token, symbol):
        """Update selection state and broadcast to clients."""
        self.oc_selected_token  = token
        self.oc_selected_type   = opt_type
        self.oc_selected_strike = strike
        self.ws.broadcast_sync({
            "type":    "oc_select",
            "strike":  strike,
            "opt_type": opt_type,
            "token":   token,
            "symbol":  symbol,
        })

    def add_oc_strike(self):
        """
        Add the currently selected Option Chain strike to the bot.
        Works both BEFORE and DURING a live/paper session.
        """
        if not self.oc_selected_token:
            self.log("⚠️  Click a CE or PE cell first to select a strike.")
            return

        token      = self.oc_selected_token
        opt_type   = self.oc_selected_type
        strike     = self.oc_selected_strike
        lots       = max(1, self.oc_lots_var.get())
        action     = self.oc_action_var.get()

        sym = ""
        for row in self.oc_data:
            if opt_type == "CE" and row["ce_token"] == token:
                sym = row["ce_sym"]
                break
            if opt_type == "PE" and row["pe_token"] == token:
                sym = row["pe_sym"]
                break

        if not sym:
            self.log(f"❌ Could not find symbol for token {token}.")
            return

        index    = self.index_var.get().upper()
        exch_map = {"NIFTY": "NFO", "BANKNIFTY": "NFO",
                    "SENSEX": "BFO", "CRUDEOIL": "MCX"}
        exchange = exch_map.get(index, "NFO")
        lot_size = self.get_lot_size() * lots

        if token in self.strike_state:
            self.log(f"ℹ️  {strike} {opt_type} is already in the strike panel.")
            return

        with self.lock:
            self.strike_state[token] = {
                "exchange"          : exchange,
                "tradingsymbol"     : sym,
                "lot_size"          : lot_size,
                "strike"            : strike,
                "type"              : opt_type,
                "trade_open"        : False,
                "entry_taken_today" : False,
                "order_in_progress" : False,
                "entry_price"       : None,
                "highest_price"     : 0,
                "sl"                : None,
                "targets"           : [],
                "targets_hit"       : [],
                "entry_band_triggered": False,
                "gexp_override"     : False,
                "gexp_method"       : "none",
                "gexp_tsl_step"     : 0,
                "ltp"               : None,
                "oc_action"         : action,
            }

        self._add_strike_ltp_row(token, strike, opt_type, lot_size)

        if self.is_running and self.oce and self.ce:
            self.ce.register_token(token, lot_size=lot_size)

            if hasattr(self.oce, 'sws') and self.oce.sws:
                exch_type_map = {"NFO": 2, "BFO": 4, "MCX": 5}
                new_sub = [{"exchangeType": exch_type_map.get(exchange, 2),
                            "tokens": [token]}]
                try:
                    self.oce.sws.subscribe("optionchain_add", 3, new_sub)
                    self.log(f"📡 Subscribed live: {strike} {opt_type} ({token})")
                except Exception as e:
                    self.log(f"⚠️  Live subscription error for {token}: {e}")

            elif hasattr(self.oce, 'kotak_to_angel'):
                try:
                    kotak_sym = self._angel_to_kotak_symbol(sym)
                    if kotak_sym and kotak_sym not in self.oce.kotak_to_angel:
                        self.oce.kotak_to_angel[kotak_sym] = token
                        exch_seg = getattr(self.oce, 'exchange_segment', 'nse_fo')
                        instruments = [{"instrument_token": kotak_sym,
                                        "exchange_segment": exch_seg}]
                        self.oce.client.subscribe(
                            instrument_tokens=instruments,
                            isIndex=False, isDepth=False)
                        self.log(f"📡 Kotak subscribed live: {strike} {opt_type}")
                    elif kotak_sym:
                        self.log(f"📡 Kotak already subscribed: {strike} {opt_type}")
                except Exception as e:
                    self.log(f"⚠️  Kotak live sub error: {e}")

            oc_eng = getattr(self, '_oc_engine', None)
            if oc_eng and hasattr(oc_eng, 'sws') and oc_eng.sws:
                exch_type_map = {"NFO": 2, "BFO": 4, "MCX": 5}
                new_sub = [{"exchangeType": exch_type_map.get(exchange, 2),
                            "tokens": [token]}]
                try:
                    oc_eng.sws.subscribe("strike_add_oc", 3, new_sub)
                    self.log(f"📡 OC engine subscribed: {strike} {opt_type} ({token})")
                except Exception as e:
                    self.log(f"⚠️  OC engine sub error for {token}: {e}")

        # Seed LTP immediately from best available cache
        seed_ltp = None
        oc_eng = getattr(self, '_oc_engine', None)
        if oc_eng and hasattr(oc_eng, 'tick_store'):
            cached = oc_eng.tick_store.get(token)
            if cached and cached.get("ltp", 0) > 0:
                seed_ltp = cached["ltp"]
        if not seed_ltp and self.oce:
            seed_ltp = self.oce.get_ltp(token)
        # Also check oc_ltps already fetched for the visible OC rows
        if not seed_ltp:
            seed_ltp = self.oc_ltps.get(token)
        # REST fallback via Angel API when no cached tick is available
        if (not seed_ltp or seed_ltp <= 0) and getattr(self, "smart", None):
            try:
                exch_map = {"NIFTY": "NFO", "BANKNIFTY": "NFO",
                            "SENSEX": "BFO", "CRUDEOIL": "MCX"}
                exch = exch_map.get(index, "NFO")
                resp = self.smart.getMarketData("LTP", {exch: [token]})
                if resp and resp.get("status"):
                    items = resp.get("data", {}).get("fetched", [])
                    if items:
                        rest_ltp = float(items[0].get("ltp", 0) or 0)
                        if rest_ltp > 0:
                            seed_ltp = rest_ltp
                            self.log(f"📡 REST LTP seeded for {token}: {rest_ltp:.2f}")
            except Exception as _e:
                self.log(f"⚠️  REST LTP seed failed for {token}: {_e}")
        if seed_ltp and seed_ltp > 0:
            with self.lock:
                self.strike_state[token]["ltp"] = seed_ltp
            self.ws.broadcast_sync({
                "type":   "strike_ltp_update",
                "token":  token,
                "ltp":    round(seed_ltp, 2),
            })

        self.log(f"✅ Added from chain: {strike} {opt_type}  "
                 f"sym={sym}  lots={lots}  action={action}")
        self.state.status = f"Added {strike} {opt_type} ({action}) to bot ✅"
        self.ws.broadcast_sync({"type": "status", "value": self.state.status})

    def _add_strike_ltp_row(self, token, strike, opt_type, lot_size):
        """Add strike row to state and broadcast to web clients."""
        index       = self.index_var.get().upper()
        strike_name = f"{index}{strike}{opt_type}"
        unit_size   = self.get_lot_size()

        # Per-row lots tracking
        self.strike_row_lots[token] = 1

        self.state.strike_rows[token] = {
            "strike":      strike,
            "strike_name": strike_name,
            "type":        opt_type,
            "lot_size":    lot_size,
            "unit_size":   unit_size,
            "lots":        1,
            "ltp":         "--",
            "pnl":         0.0,
        }

        self.ws.broadcast_sync({
            "type":        "strike_row_add",
            "token":       token,
            "strike":      strike,
            "strike_name": strike_name,
            "opt_type":    opt_type,
            "lot_size":    lot_size,
            "unit_size":   unit_size,
        })

    def update_oc_ltp(self, token, ltp):
        """
        Called from the tick callback to update a single LTP in the option chain.
        Updates state and broadcasts to web clients.
        """
        self.oc_ltps[token] = ltp
        self.ws.broadcast_sync({
            "type":  "oc_ltp",
            "token": token,
            "ltp":   round(ltp, 2),
        })

    def fetch_oc_ltps_rest(self):
        """
        Fetch LTPs for all visible OC tokens via REST.
        Updates state and broadcasts to web clients.
        Self-schedules every 4 s while logged-in and bot not running.
        """
        # Prevent concurrent invocations stacking up (each REST call can take
        # up to 30 s to timeout; without this guard we'd fire a new call every
        # 4 s even while the previous one is still waiting).
        if getattr(self, '_oc_rest_poll_running', False):
            return
        self._oc_rest_poll_running = True
        try:
            self._fetch_oc_ltps_rest_inner()
        finally:
            self._oc_rest_poll_running = False
            if self.is_logged_in and not self.is_running:
                t = threading.Timer(4.0, self.fetch_oc_ltps_rest)
                t.daemon = True
                t.start()

    def _fetch_oc_ltps_rest_inner(self):
        """Inner implementation — called only from fetch_oc_ltps_rest()."""
        if not self.is_logged_in or not self.oc_data:
            return
        if self.is_running:
            oc_eng = getattr(self, "_oc_engine", None) or getattr(self, "oce", None)
            last_tick = getattr(oc_eng, "last_tick_time", None)
            if last_tick is None or (time.time() - last_tick) < 30:
                return
        else:
            prerun = getattr(self, '_prerun_oc_engine', None)
            if prerun and hasattr(prerun, 'last_tick_time'):
                if (time.time() - prerun.last_tick_time) < 30:
                    return

        index    = self.index_var.get().upper()
        exch_map = {"NIFTY": "NFO", "BANKNIFTY": "NFO",
                    "SENSEX": "BFO", "CRUDEOIL": "MCX"}
        exchange = exch_map.get(index, "NFO")

        token_sym  = {}
        all_tokens = []

        for row in self.oc_data:
            for token, sym in [(row["ce_token"], row["ce_sym"]),
                               (row["pe_token"], row["pe_sym"])]:
                if token and sym:
                    token_sym[token]  = sym
                    all_tokens.append(token)

        if not all_tokens:
            return

        ltp_map = {}

        # Step 0: Check tick_store from any available engine
        for _eng_attr in ('oce', '_oc_engine', '_prerun_oc_engine'):
            _eng = getattr(self, _eng_attr, None)
            if not _eng or not hasattr(_eng, 'tick_store'):
                continue
            for token in all_tokens:
                if token in ltp_map:
                    continue
                cached = _eng.tick_store.get(token)
                if cached and cached.get("ltp", 0) > 0:
                    ltp_map[token] = cached["ltp"]
                    self.update_oc_ltp(token, cached["ltp"])

        rest_tokens = [t for t in all_tokens if t not in ltp_map]
        if not rest_tokens:
            return

        # Step 1: Batch getMarketData
        chunk_size = 50
        for i in range(0, len(rest_tokens), chunk_size):
            chunk = rest_tokens[i: i + chunk_size]
            try:
                resp = self.smart.getMarketData("LTP", {exchange: chunk})
                if resp and resp.get("status"):
                    for item in resp.get("data", {}).get("fetched", []):
                        tok = str(item.get("symbolToken", ""))
                        ltp = float(item.get("ltp", 0) or 0)
                        if tok:
                            ltp_map[tok] = ltp
            except Exception as e:
                print(f"getMarketData error (chunk {i}): {e}")
            time.sleep(0.02)

        for token in rest_tokens:
            ltp_val = ltp_map.get(token, 0)
            if ltp_val > 0:
                self.update_oc_ltp(token, ltp_val)

        # Step 2: Candle fallback for tokens still at ltp == 0
        zero_tokens = [t for t in rest_tokens if ltp_map.get(t, 0) == 0]

        if zero_tokens:
            now     = dt.datetime.now()
            from_dt = now - dt.timedelta(days=7)
            from_str = from_dt.strftime("%Y-%m-%d %H:%M")
            to_str   = now.strftime("%Y-%m-%d %H:%M")

            def _candle_fetch(token):
                sym = token_sym.get(token, "")
                if not sym:
                    return token, 0.0
                try:
                    params = {
                        "exchange"   : exchange,
                        "symboltoken": token,
                        "interval"   : "ONE_DAY",
                        "fromdate"   : from_str,
                        "todate"     : to_str,
                    }
                    resp = self.smart.getCandleData(params)
                    if resp and resp.get("status"):
                        candles = resp.get("data", [])
                        if candles:
                            last_close = float(candles[-1][4])
                            if last_close > 0:
                                return token, last_close
                except Exception as e:
                    print(f"Candle fallback error ({token}): {e}")
                    time.sleep(0.5)
                return token, 0.0

            with ThreadPoolExecutor(max_workers=2) as pool:
                for token, price in pool.map(_candle_fetch, zero_tokens):
                    if price > 0:
                        ltp_map[token] = price
                        self.update_oc_ltp(token, price)

    def _get_last_close_single(self, exchange, token):
        """
        Convenience helper — returns last available close for a single token.
        """
        try:
            now     = dt.datetime.now()
            from_dt = now - dt.timedelta(days=7)
            params  = {
                "exchange"   : exchange,
                "symboltoken": token,
                "interval"   : "ONE_DAY",
                "fromdate"   : from_dt.strftime("%Y-%m-%d %H:%M"),
                "todate"     : now.strftime("%Y-%m-%d %H:%M"),
            }
            resp = self.smart.getCandleData(params)
            if resp and resp.get("status"):
                candles = resp.get("data", [])
                if candles:
                    return float(candles[-1][4])
        except Exception:
            pass
        return None

    def _ensure_prerun_oc_engine(self):
        """Start an Angel OC WebSocket for per-tick LTP display when bot is not running."""
        if not getattr(self, 'angel_logged_in', False):
            return
        if not self.oc_data:
            return
        jwt  = getattr(self, 'jwt_token',   None)
        cc   = getattr(self, 'client_code', None)
        ft   = getattr(self, 'feed_token',  None)
        if not (jwt and cc and ft):
            return
        try:
            from engines.option_chain_engine import OptionChainEngine
            exch_map     = {"NIFTY": "NFO", "BANKNIFTY": "NFO",
                            "SENSEX": "BFO", "CRUDEOIL": "MCX"}
            oce_type_map = {"NFO": 2, "BFO": 4, "MCX": 5}
            index     = self.index_var.get().upper()
            exch_type = oce_type_map.get(exch_map.get(index, "NFO"), 2)
            oc_tokens = [row[k] for row in self.oc_data
                         for k in ("ce_token", "pe_token") if row.get(k)]
            if not oc_tokens:
                return
            token_list = [{"exchangeType": exch_type, "tokens": oc_tokens}]

            prev = getattr(self, '_prerun_oc_engine', None)
            if prev is not None and getattr(prev, 'connected', False):
                try:
                    prev.sws.subscribe("oc_prerun", 3, token_list)
                    prev._token_list = token_list
                    return
                except Exception:
                    pass

            if prev is not None:
                try:
                    prev.stop()
                except Exception:
                    pass

            eng = OptionChainEngine(jwt, config.API_KEY, cc, ft)

            def _on_tick(token, ltp, cum_vol, now):
                if not self.is_running:
                    self.update_oc_ltp(token, ltp)
                    if token in self.state.strike_rows:
                        self.ws.broadcast_sync({
                            "type": "strike_ltp_update",
                            "token": token,
                            "ltp":   round(ltp, 2),
                        })

            eng.on_tick_cb = _on_tick
            eng.subscribe(token_list)
            self._prerun_oc_engine = eng
            self.log("📡 Live OC feed active (per-tick display)")
        except Exception as e:
            self.log(f"⚠️ Could not start live OC feed: {e}")

    def start_oc_ltp_poll(self):
        """
        Start a periodic background thread that refreshes OC LTPs via REST.
        """
        def _loop():
            while self.is_logged_in:
                if self.oc_data:
                    break
                if self.is_running:
                    break
                time.sleep(2)

            self.fetch_oc_ltps_rest()

            while self.is_logged_in:
                time.sleep(10)
                self.fetch_oc_ltps_rest()

        threading.Thread(target=_loop, daemon=True,
                         name="oc-ltp-poll").start()

    # ==========================================================
    # MANUAL TRADE FROM OPTION CHAIN PANEL
    # ==========================================================

    def _resolve_entry_price(self, token, order_type, limit_price, hint_ltp):
        """
        Resolve entry price for a manual trade. Returns (price, error_msg).
        price=0 indicates failure; error_msg explains why.

        Priority:
          1. LIMIT order with explicit limit_price > 0
          2. hint_ltp — the LTP the frontend was displaying (most reliable,
             avoids redundant re-fetch that can time out)
          3. Internal tick caches (WS engine → _oc_engine → strike_state)
          4. REST API last resort (may be slow or unavailable)
        """
        # 1. LIMIT with explicit price
        if order_type == "LIMIT" and limit_price and limit_price > 0:
            return float(limit_price), None

        # 2. Frontend-observed LTP — primary source for MARKET orders
        if hint_ltp and hint_ltp > 0:
            return float(hint_ltp), None

        # 3. Internal caches
        price = None
        if self.oce:
            price = self.oce.get_ltp(token)
        if not price:
            oc_eng = getattr(self, '_oc_engine', None)
            if oc_eng:
                cached = oc_eng.tick_store.get(token)
                if cached:
                    price = cached.get("ltp")
        if not price:
            st = self.strike_state.get(token)
            price = st.get("ltp") if st else None

        if price and price > 0:
            return float(price), None

        # 4. REST API (last resort — may time out if Angel API is down)
        if self.smart:
            try:
                index = self.index_var.get().upper()
                exch  = {"NIFTY": "NFO", "BANKNIFTY": "NFO",
                         "SENSEX": "BFO", "CRUDEOIL": "MCX"}.get(index, "NFO")
                resp = self.smart.getMarketData("LTP", {exch: [token]})
                if resp and resp.get("status"):
                    items = resp.get("data", {}).get("fetched", [])
                    if items:
                        price = float(items[0].get("ltp", 0) or 0)
                        if price > 0:
                            st = self.strike_state.get(token)
                            if st:
                                st["ltp"] = price
                            self.log(f"📡 REST LTP for {token}: {price:.2f}")
                            return price, None
            except Exception as e:
                return 0.0, f"REST LTP fetch failed: {e}"

        return 0.0, f"No LTP available for {token} — cannot place trade"

    def place_manual_trade(self):
        """
        Place a manual trade from the Strike LTP Panel.

        Self-contained: reads all parameters directly from self.state (set by
        the API handler), resolves LTP via _resolve_entry_price(), validates
        SL/Target direction, and surfaces all errors to the log. No silent
        exception swallowing.
        """
        token = getattr(self, "oc_selected_token", None)
        if not token:
            self.log("⚠️  No strike selected in option chain")
            return

        # Ensure strike_state entry exists
        st = self.strike_state.get(token)
        if not st:
            self.add_oc_strike()
            st = self.strike_state.get(token)
            if not st:
                self.log("⚠️  Could not initialise strike state for manual trade")
                return

        # Guard: one trade per token (unless Manual exec mode)
        is_manual_exec = (self.state.trade_exec_mode == "Manual")
        if st.get("trade_open"):
            self.log(f"⚠️  Trade already open for {token}")
            return
        if st.get("entry_taken_today") and not is_manual_exec:
            self.log(f"⚠️  Entry already taken today for {token} (use Manual mode to re-enter)")
            return

        # Read all trade parameters directly from state (populated by the API handler)
        order_type  = self.state.manual_order_type  or "MARKET"
        limit_price = float(self.state.manual_limit_price  or 0)
        sl_pts      = float(self.state.manual_sl_pts       or 50)
        tgt_pts     = float(self.state.manual_tgt_pts      or 100)
        hint_ltp    = float(self.state.manual_current_ltp  or 0)
        side        = (self.state.oc_action or "BUY").upper()
        lots        = max(1, self.state.oc_lots or 1)

        # ── Step 1: Resolve entry price ─────────────────────────────────────
        entry_price, err = self._resolve_entry_price(
            token, order_type, limit_price, hint_ltp)
        if err or entry_price <= 0:
            self.log(f"⚠️  {err or 'LTP is 0 — cannot place trade'}")
            return

        # ── Step 2: Compute SL and Target prices from entry + points ────────
        if side == "BUY":
            raw_sl  = round(max(0.05, entry_price - sl_pts), 2)
            raw_tgt = round(entry_price + tgt_pts, 2)
        else:  # SELL
            raw_sl  = round(entry_price + sl_pts, 2)
            raw_tgt = round(max(0.05, entry_price - tgt_pts), 2)

        # ── Step 3: Validate SL/Target direction — explicit errors, not silent ─
        if side == "BUY":
            if raw_sl >= entry_price:
                self.log(f"❌ BUY: SL ({raw_sl}) must be less than entry ({entry_price:.2f})")
                return
            if raw_tgt <= entry_price:
                self.log(f"❌ BUY: Target ({raw_tgt}) must be greater than entry ({entry_price:.2f})")
                return
        else:
            if raw_sl <= entry_price:
                self.log(f"❌ SELL: SL ({raw_sl}) must be greater than entry ({entry_price:.2f})")
                return
            if raw_tgt >= entry_price:
                self.log(f"❌ SELL: Target ({raw_tgt}) must be less than entry ({entry_price:.2f})")
                return

        # ── Step 4: Pre-set SL/Target in strike_state so the trade row renders
        #    correct values the moment it appears, before open_trade() updates it.
        unit = self.get_lot_size()
        with self.lock:
            st["lots"]     = lots
            st["lot_size"] = lots * unit
            st["sl"]       = raw_sl
            st["targets"]  = [raw_tgt]

        # ── Step 5: Set order-type/limit-price overrides for place_order() ────
        # sl/tgt overrides removed — they are now passed directly to open_trade()
        # eliminating the 0.5s race condition that caused trades to disappear.
        self._manual_order_type  = order_type
        self._manual_limit_price = limit_price

        self.log(
            f"🚀 Manual trade: {st.get('tradingsymbol', token)} [{side}] "
            f"@ {entry_price:.2f}  SL={raw_sl:.2f}  Tgt={raw_tgt:.2f}  [{order_type}]"
        )

        # Pass sl_points and tgt_points explicitly so open_trade() never needs to
        # read them from instance attributes (eliminates the race condition).
        threading.Thread(
            target=lambda: self.open_trade(
                token, entry_price, side=side,
                sl_points=sl_pts, tgt_points=tgt_pts,
            ),
            daemon=True, name="manual-oc-trade"
        ).start()

    # ==========================================================
    # STRATEGY EXECUTION
    # ==========================================================

    def run_iron_fly(self, lots: int, sl_pts: float, tgt_pts: float):
        """
        Execute Iron Fly: sell ATM±200 CE/PE, buy ATM±500 CE/PE hedge.
        Each leg placed as a separate manual trade with the given lots.
        """
        atm = getattr(self, '_oc_atm_strike', None)
        if not atm:
            self.log("❌ Iron Fly: ATM strike unknown — refresh OC first")
            return
        if not self.instrument_master:
            self.log("❌ Iron Fly: Instrument master not loaded")
            return

        index    = self.index_var.get().upper()
        exch_map = {"NIFTY": "NFO", "BANKNIFTY": "NFO",
                    "SENSEX": "BFO", "CRUDEOIL": "MCX"}
        exchange = exch_map.get(index, "NFO")
        unit     = self.get_lot_size()
        lot_size = unit * lots

        # (strike_offset, opt_type, side)
        legs = [
            (atm + 200, "CE", "SELL"),
            (atm - 200, "PE", "SELL"),
            (atm + 500, "CE", "BUY"),
            (atm - 500, "PE", "BUY"),
        ]

        placed = 0
        for strike, opt_type, side in legs:
            matches = self.map_strikes_to_tokens([(strike, opt_type)])
            if not matches:
                self.log(f"⚠️ Iron Fly: no token for {strike} {opt_type} — skipped")
                continue
            _, _, token, sym = matches[0]

            # Resolve best available LTP
            ltp = self.oc_ltps.get(token, 0)
            if not ltp:
                for _attr in ('oce', '_oc_engine', '_prerun_oc_engine'):
                    _eng = getattr(self, _attr, None)
                    if _eng and hasattr(_eng, 'tick_store'):
                        _c = _eng.tick_store.get(token)
                        if _c and _c.get('ltp'):
                            ltp = _c['ltp']
                            break

            # Pre-create strike_state so place_manual_trade bypasses the
            # oc_data symbol lookup (needed for out-of-window strikes like ATM+500)
            if token not in self.strike_state:
                with self.lock:
                    self.strike_state[token] = {
                        "exchange"            : exchange,
                        "tradingsymbol"       : sym,
                        "lot_size"            : lot_size,
                        "strike"              : strike,
                        "type"                : opt_type,
                        "trade_open"          : False,
                        "entry_taken_today"   : False,
                        "order_in_progress"   : False,
                        "entry_price"         : None,
                        "highest_price"       : 0,
                        "sl"                  : None,
                        "targets"             : [],
                        "targets_hit"         : [],
                        "entry_band_triggered": False,
                        "gexp_override"       : False,
                        "gexp_method"         : "none",
                        "gexp_tsl_step"       : 0,
                        "ltp"                 : ltp or None,
                        "oc_action"           : side,
                    }
                self._add_strike_ltp_row(token, strike, opt_type, lot_size)

            # Set state fields read by place_manual_trade
            self.state.oc_selected_token  = token
            self.state.oc_selected_type   = opt_type
            self.state.oc_selected_strike = strike
            self.state.oc_action          = side
            self.state.oc_lots            = lots
            self.state.manual_order_type  = "MARKET"
            self.state.manual_limit_price = 0
            self.state.manual_sl_pts      = sl_pts
            self.state.manual_tgt_pts     = tgt_pts
            self.state.manual_current_ltp = ltp

            self.place_manual_trade()
            placed += 1

        if placed:
            self.log(f"✅ Iron Fly initiated — ATM {atm}, {placed} legs, {lots} lot(s)")
        else:
            self.log("❌ Iron Fly: no legs could be resolved — check index/expiry/master")
