import threading
import datetime as dt
import re
import time as _time_mod

import pandas as pd

import config


def _resample_candles(df, target_tf):
    """Resample a closed-candle DataFrame to a larger timeframe."""
    minutes = {"1min": 1, "3min": 3, "5min": 5, "15min": 15}.get(target_tf, 5)
    if minutes == 1 or "time" not in df.columns:
        return df
    df2 = (
        df.set_index("time")
        .resample(f"{minutes}min")
        .agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            volume=("volume", "sum"),
        )
        .dropna(subset=["open"])
        .reset_index()
    )
    return df2 if len(df2) >= 2 else None


class OrderManagerMixin:
    """Order placement (Angel One + Kotak Neo + Dhan), trade opening, trade row management."""

    @staticmethod
    def _first_text_value(data, keys):
        """Return the first non-empty string value for any of the given keys."""
        if not isinstance(data, dict):
            return ""
        for key in keys:
            val = data.get(key)
            if val is not None and str(val).strip():
                return str(val).strip()
        return ""

    @staticmethod
    def _kotak_report_rows(report):
        """Normalise different Kotak order-report response shapes into rows."""
        if isinstance(report, list):
            return report
        if not isinstance(report, dict):
            return []

        data = report.get("data")
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for key in ("orders", "orderBook", "order_book", "OrderBook", "result"):
                rows = data.get(key)
                if isinstance(rows, list):
                    return rows

        for key in ("orders", "orderBook", "order_book", "OrderBook", "result"):
            rows = report.get(key)
            if isinstance(rows, list):
                return rows
        return []

    @staticmethod
    def _with_retry(fn, attempts=3, delay=0.5, log_fn=None):
        """Call fn() up to `attempts` times on network errors; re-raise after last attempt."""
        last_err = None
        for attempt in range(attempts):
            try:
                return fn()
            except Exception as exc:
                last_err = exc
                err_s    = str(exc).lower()
                is_net   = any(k in err_s for k in
                               ("timeout", "connection", "timed out", "connectionpool",
                                "read timed", "remotedisconnected"))
                if is_net and attempt < attempts - 1:
                    if log_fn:
                        log_fn(f"⚠️  Network error (attempt {attempt + 1}/{attempts}) — retrying...")
                    _time_mod.sleep(delay)
                else:
                    break
        raise last_err

    def poll_order_status(self, token, order_id, broker_name):
        """
        Poll broker order status after placement.
        Sets order_registry[token]["status"] to "FILLED", "REJECTED", or "PENDING".
        Runs in a background thread — does not block the caller.
        """
        def _poll():
            for _ in range(5):
                _time_mod.sleep(2)
                try:
                    status = "PENDING"
                    if broker_name == "angel" and self.angel_logged_in:
                        resp = self.smart.individual_order_details(order_id)
                        if isinstance(resp, dict):
                            os_ = (resp.get("data") or resp).get("orderstatus", "")
                            if os_ in ("complete", "COMPLETE"):
                                status = "FILLED"
                            elif os_ in ("rejected", "REJECTED", "cancelled", "CANCELLED"):
                                status = "REJECTED"
                    elif broker_name == "kotak" and self.kotak_logged_in:
                        report = self.kotak.order_report()
                        for o in self._kotak_report_rows(report):
                            oid = (o.get("nOrdNo") or o.get("orderId") or
                                   o.get("order_id") or o.get("NOrdNo"))
                            if str(oid) == str(order_id):
                                os_raw = self._first_text_value(
                                    o,
                                    ("ordSt", "ordStatus", "orderStatus", "status", "stat")
                                )
                                os_ = os_raw.lower()
                                reason = self._first_text_value(
                                    o,
                                    ("rejRsn", "rejReason", "rejectionReason", "reason",
                                     "errMsg", "err_msg", "message", "text")
                                )
                                if os_ in ("complete", "completed", "traded", "filled"):
                                    status = "FILLED"
                                elif "reject" in os_ or "cancel" in os_:
                                    status = "REJECTED"
                                    reg = getattr(self, "order_registry", {}).get(token)
                                    if reg and reg.get("order_id") == order_id:
                                        reg["broker_status"] = os_raw
                                        if reason:
                                            reg["reject_reason"] = reason
                                break
                    elif broker_name == "dhan" and self.dhan_logged_in:
                        resp = self.dhan.get_order_by_id(order_id)
                        if isinstance(resp, dict):
                            os_ = str((resp.get("data") or resp).get("orderStatus", "")).upper()
                            if os_ == "TRADED":
                                status = "FILLED"
                            elif os_ in ("REJECTED", "CANCELLED"):
                                status = "REJECTED"

                    reg = getattr(self, "order_registry", {}).get(token)
                    if reg and reg.get("order_id") == order_id:
                        reg["status"] = status
                        if status == "FILLED":
                            self.log(f"✅ Order confirmed FILLED: {broker_name.upper()} {order_id}")
                            return
                        elif status == "REJECTED":
                            reason = reg.get("reject_reason")
                            if reason:
                                self.log(f"❌ Order REJECTED: {broker_name.upper()} {order_id} — {reason}")
                            else:
                                self.log(f"❌ Order REJECTED: {broker_name.upper()} {order_id}")
                            return
                except Exception as e:
                    print(f"poll_order_status error ({broker_name}):", e)

        threading.Thread(target=_poll, daemon=True, name=f"ord-poll-{token}").start()

    def place_order(self, token, transaction_type, broker=None, qty_override=None):
        """
        broker:       None  = honour both broker checkboxes (default)
                      "angel" = Angel One only
                      "kotak" = Kotak Neo only
        qty_override: if set, send this quantity instead of state["lot_size"]
        """
        if self.trade_mode_var.get() == "Paper":
            print("Paper Trade Executed")
            return {"status": True}

        state = self.strike_state.get(token)
        if not state:
            return None

        order_type_override = getattr(self, "_manual_order_type", None) or "MARKET"
        limit_px_override   = getattr(self, "_manual_limit_price", 0) or 0

        eff_qty = qty_override if qty_override is not None else state["lot_size"]

        use_angel = (broker in (None, "angel")) and self.angel_logged_in and self.angel_enabled.get()
        use_kotak = (broker in (None, "kotak")) and self.kotak_logged_in and self.kotak_enabled.get()
        use_dhan  = (broker in (None, "dhan"))  and self.dhan_logged_in  and self.dhan_enabled.get()
        if broker in (None, "angel") and self.angel_logged_in and not self.angel_enabled.get():
            self.log("⏸ Angel One disabled — skipping order")
        if broker in (None, "kotak") and self.kotak_logged_in and not self.kotak_enabled.get():
            self.log("⏸ Kotak Neo disabled — skipping order")
        if broker in (None, "dhan") and self.dhan_logged_in and not self.dhan_enabled.get():
            self.log("⏸ Dhan HQ disabled — skipping order")

        angel_resp      = None
        kotak_resp      = None
        angel_order_ok  = False
        kotak_order_ok  = False
        dhan_order_ok   = False

        # ── Angel One Order ──────────────────────────────────────
        if use_angel and self.angel_logged_in:
            import time as _time
            last_err = None
            for _attempt in range(3):
                try:
                    orderparams = {
                        "variety":         "NORMAL",
                        "tradingsymbol":   state["tradingsymbol"],
                        "symboltoken":     token,
                        "transactiontype": transaction_type,
                        "exchange":        state["exchange"],
                        "ordertype":       order_type_override,
                        "producttype":     "INTRADAY",
                        "duration":        "DAY",
                        "quantity":        eff_qty,
                        "price":           str(limit_px_override) if order_type_override == "LIMIT" else "0",
                    }
                    print("Angel Order:", orderparams)
                    angel_resp = self.smart.placeOrder(orderparams)
                    print("Angel Response:", angel_resp)
                    self.log(f"✅ Angel Order {transaction_type} → {state['tradingsymbol']}")
                    angel_order_id = None
                    if isinstance(angel_resp, dict):
                        angel_order_id = angel_resp.get("data") or angel_resp.get("orderid")
                    elif isinstance(angel_resp, str):
                        angel_order_id = angel_resp
                    if angel_order_id and hasattr(self, "order_registry"):
                        self.order_registry[token] = {
                            "order_id": str(angel_order_id),
                            "broker":   "angel",
                            "side":     transaction_type,
                            "qty":      eff_qty,
                            "status":   "PENDING",
                        }
                        self.poll_order_status(token, str(angel_order_id), "angel")
                    angel_order_ok = True
                    last_err = None
                    break
                except Exception as e:
                    last_err = e
                    err_s = str(e).lower()
                    is_network = any(k in err_s for k in
                                     ("timeout", "connection", "timed out", "connectionpool"))
                    if is_network and _attempt < 2:
                        self.log(f"⚠️  Angel order timeout (attempt {_attempt + 1}/3) — retrying...")
                        _time.sleep(2)
                    else:
                        break
            if last_err is not None:
                print("Angel Order Error:", last_err)
                self.log(f"❌ Angel Order Error: {last_err}")
        elif use_angel and not self.angel_logged_in:
            self.log("⚠️  Angel One selected but not logged in — order skipped")

        # ── Angel sub-account fan-out ────────────────────────────
        if use_angel and self.angel_logged_in:
            _angel_params = {
                "variety": "NORMAL", "tradingsymbol": state["tradingsymbol"],
                "symboltoken": token, "transactiontype": transaction_type,
                "exchange": state["exchange"], "ordertype": order_type_override,
                "producttype": "INTRADAY", "duration": "DAY", "quantity": eff_qty,
                "price": str(limit_px_override) if order_type_override == "LIMIT" else "0",
            }
            for _sc in getattr(self, "_angel_sub_sessions", []):
                def _angel_sub(sc=_sc, params=dict(_angel_params)):
                    try:
                        r = sc.placeOrder(params)
                        self.log(f"✅ Angel sub {transaction_type} → "
                                 f"{state['tradingsymbol']} | {r}")
                    except Exception as _e:
                        self.log(f"❌ Angel sub order error: {_e}")
                threading.Thread(target=_angel_sub, daemon=True).start()

        # ── Kotak Neo Order ──────────────────────────────────────
        if use_kotak and self.kotak_logged_in:
            try:
                kotak_sym        = self._angel_to_kotak_symbol(state["tradingsymbol"])
                self.log(f"   Kotak symbol: {kotak_sym}")
                kotak_order_type = "LMT" if order_type_override == "LIMIT" else "MKT"
                kotak_price      = str(limit_px_override) if order_type_override == "LIMIT" else "0"
                kotak_exch       = self._kotak_exchange(state["exchange"])
                kotak_product    = getattr(config, "KOTAK_PRODUCT_TYPE", "MIS")
                kotak_token      = (
                    getattr(self, "_kotak_scrip_cache", {})
                    .get(kotak_exch, {})
                    .get(kotak_sym)
                )
                if kotak_token:
                    self.log(f"   Kotak token: {kotak_token}")

                def _kotak_place():
                    return self.kotak.place_order(
                        exchange_segment = kotak_exch,
                        product          = kotak_product,
                        order_type       = kotak_order_type,
                        trading_symbol   = kotak_sym,
                        transaction_type = "B" if transaction_type == "BUY" else "S",
                        quantity         = str(eff_qty),
                        validity         = "DAY",
                        price            = kotak_price,
                        amo              = "NO",
                        scrip_token      = str(kotak_token) if kotak_token else None,
                    )

                kotak_resp = self._with_retry(_kotak_place, attempts=3, delay=0.5,
                                              log_fn=self.log)
                self.log(f"   Kotak raw response: {kotak_resp}")
                kotak_order_ok = False
                kotak_order_id = None
                if isinstance(kotak_resp, dict):
                    err  = kotak_resp.get("error") or kotak_resp.get("Error") or kotak_resp.get("fault")
                    data = kotak_resp.get("data") or {}
                    kotak_order_id = (data.get("nOrdNo") or data.get("orderId")
                                      or kotak_resp.get("nOrdNo") or kotak_resp.get("orderId"))
                    if not err and kotak_order_id:
                        kotak_order_ok = True
                    elif not err and str(kotak_resp.get("status", "")).lower() in ("ok", "success", "200"):
                        kotak_order_ok = True
                if kotak_order_ok:
                    self.log(f"✅ Kotak Order {transaction_type} → {state['tradingsymbol']}")
                    if kotak_order_id and hasattr(self, "order_registry"):
                        self.order_registry[token] = {
                            "order_id": str(kotak_order_id),
                            "broker":   "kotak",
                            "side":     transaction_type,
                            "qty":      eff_qty,
                            "status":   "PENDING",
                        }
                        self.poll_order_status(token, str(kotak_order_id), "kotak")
                else:
                    self.log(f"❌ Kotak Order rejected: {kotak_resp}")
            except Exception as e:
                self.log(f"❌ Kotak Order Error: {e}")
        elif use_kotak and not self.kotak_logged_in:
            self.log("⚠️  Kotak Neo selected but not logged in — order skipped")

        # ── Kotak sub-account fan-out ────────────────────────────
        if use_kotak and self.kotak_logged_in:
            _kotak_sym   = self._angel_to_kotak_symbol(state["tradingsymbol"])
            _kotak_otype = "LMT" if order_type_override == "LIMIT" else "MKT"
            _kotak_price = str(limit_px_override) if order_type_override == "LIMIT" else "0"
            _kotak_exch  = self._kotak_exchange(state["exchange"])
            _kotak_side  = "B" if transaction_type == "BUY" else "S"
            _kotak_qty   = str(eff_qty)
            _kotak_product = getattr(config, "KOTAK_PRODUCT_TYPE", "MIS")
            _kotak_token = (
                getattr(self, "_kotak_scrip_cache", {})
                .get(_kotak_exch, {})
                .get(_kotak_sym)
            )
            for _neo in getattr(self, "_kotak_sub_sessions", []):
                def _kotak_sub(neo=_neo):
                    try:
                        def _place():
                            return neo.place_order(
                                exchange_segment=_kotak_exch, product=_kotak_product,
                                order_type=_kotak_otype, trading_symbol=_kotak_sym,
                                transaction_type=_kotak_side, quantity=_kotak_qty,
                                validity="DAY", price=_kotak_price, amo="NO",
                                scrip_token=str(_kotak_token) if _kotak_token else None)
                        r = self._with_retry(_place, attempts=3, delay=0.5,
                                             log_fn=self.log)
                        self.log(f"✅ Kotak sub {transaction_type} → "
                                 f"{state['tradingsymbol']} | {r}")
                    except Exception as _e:
                        self.log(f"❌ Kotak sub order error: {_e}")
                threading.Thread(target=_kotak_sub, daemon=True).start()

        # ── Dhan Order ───────────────────────────────────────────
        dhan_resp = None
        if use_dhan and self.dhan_logged_in:
            try:
                dhan_tok = self._dhan_token_cache.get(token)
                if not dhan_tok:
                    dhan_tok = self._lookup_dhan_token(state["tradingsymbol"],
                                                       state["exchange"])
                    if dhan_tok:
                        self._dhan_token_cache[token] = dhan_tok

                if not dhan_tok:
                    self.log(f"⚠️  Dhan: no security_id for {state['tradingsymbol']} — order skipped")
                else:
                    print(f"Dhan order: sym={state['tradingsymbol']} security_id={dhan_tok}")
                    dhan_exch  = self._dhan_exchange(state["exchange"])
                    dhan_otype = self.dhan.LIMIT if order_type_override == "LIMIT" else self.dhan.MARKET
                    dhan_price = float(limit_px_override) if order_type_override == "LIMIT" else 0

                    def _dhan_place():
                        return self.dhan.place_order(
                            security_id      = str(dhan_tok),
                            exchange_segment = dhan_exch,
                            transaction_type = self.dhan.BUY if transaction_type == "BUY" else self.dhan.SELL,
                            quantity         = eff_qty,
                            order_type       = dhan_otype,
                            product_type     = self.dhan.INTRA,
                            price            = dhan_price,
                        )

                    dhan_resp = self._with_retry(_dhan_place, attempts=3, delay=0.5,
                                                 log_fn=self.log)
                    print("Dhan Order response:", dhan_resp)
                    if isinstance(dhan_resp, dict) and dhan_resp.get("status") == "failure":
                        self.log(f"❌ Dhan Order rejected: {dhan_resp}")
                    else:
                        dhan_order_ok = True
                        self.log(f"✅ Dhan Order {transaction_type} → {state['tradingsymbol']}")
                        dhan_order_id = None
                        if isinstance(dhan_resp, dict):
                            dhan_order_id = ((dhan_resp.get("data") or dhan_resp).get("orderId")
                                             or dhan_resp.get("orderId"))
                        if dhan_order_id and hasattr(self, "order_registry"):
                            self.order_registry[token] = {
                                "order_id": str(dhan_order_id),
                                "broker":   "dhan",
                                "side":     transaction_type,
                                "qty":      eff_qty,
                                "status":   "PENDING",
                            }
                            self.poll_order_status(token, str(dhan_order_id), "dhan")
            except Exception as e:
                print("Dhan Order Error:", e)
                self.log(f"❌ Dhan Order Error: {e}")
        elif use_dhan and not self.dhan_logged_in:
            self.log("⚠️  Dhan HQ selected but not logged in — order skipped")

        # ── Dhan sub-account fan-out ─────────────────────────────
        if use_dhan and self.dhan_logged_in:
            _dhan_tok = self._dhan_token_cache.get(token)
            if _dhan_tok:
                _dhan_exch  = self._dhan_exchange(state["exchange"])
                _dhan_otype = self.dhan.LIMIT if order_type_override == "LIMIT" else self.dhan.MARKET
                _dhan_price = float(limit_px_override) if order_type_override == "LIMIT" else 0
                _dhan_side  = self.dhan.BUY if transaction_type == "BUY" else self.dhan.SELL
                _dhan_intra = self.dhan.INTRA
                _dhan_qty   = eff_qty
                for _dc in getattr(self, "_dhan_sub_sessions", []):
                    def _dhan_sub(dc=_dc):
                        try:
                            def _place():
                                return dc.place_order(
                                    security_id=str(_dhan_tok),
                                    exchange_segment=_dhan_exch,
                                    transaction_type=_dhan_side,
                                    quantity=_dhan_qty,
                                    order_type=_dhan_otype,
                                    product_type=_dhan_intra,
                                    price=_dhan_price)
                            r = self._with_retry(_place, attempts=3, delay=0.5,
                                                 log_fn=self.log)
                            self.log(f"✅ Dhan sub {transaction_type} → "
                                     f"{state['tradingsymbol']} | {r}")
                        except Exception as _e:
                            self.log(f"❌ Dhan sub order error: {_e}")
                    threading.Thread(target=_dhan_sub, daemon=True).start()

        # If at least one broker was targeted but none succeeded, return None so
        # open_trade() knows the order was not placed and won't add a ghost trade row.
        any_attempted = use_angel or use_kotak or use_dhan
        any_succeeded = angel_order_ok or kotak_order_ok or dhan_order_ok
        if any_attempted and not any_succeeded:
            return None
        return (angel_resp if angel_resp
                else kotak_resp if kotak_resp
                else dhan_resp if dhan_resp
                else {"status": True})

    @staticmethod
    def _parse_angel_option_symbol(sym: str):
        """
        Parse an Angel One option symbol into (root, date_str, strike, opt_type).
        """
        import re as _re
        MONTH_MAP = {
            'JAN': '01', 'FEB': '02', 'MAR': '03', 'APR': '04',
            'MAY': '05', 'JUN': '06', 'JUL': '07', 'AUG': '08',
            'SEP': '09', 'OCT': '10', 'NOV': '11', 'DEC': '12',
        }
        m = _re.match(r'^([A-Z]+)(\d{2})([A-Z]{3})(\d{2})(\d+)(CE|PE)$', sym)
        if m:
            root, dd, mmm, yy, strike_s, opt = m.groups()
            mon = MONTH_MAP.get(mmm)
            if not mon:
                return None
            date_str = f"20{yy}-{mon}-{dd}"
            return (root, date_str, int(strike_s), opt)

        WEEK_MONTH_MAP = {
            '1': '01', '2': '02', '3': '03', '4': '04',
            '5': '05', '6': '06', '7': '07', '8': '08',
            '9': '09', 'O': '10', 'N': '11', 'D': '12',
        }
        m = _re.match(r'^([A-Z]+)(\d{2})([1-9OND])(\d{2})(\d+)(CE|PE)$', sym)
        if m:
            root, yy, m_char, dd, strike_s, opt = m.groups()
            mon = WEEK_MONTH_MAP.get(m_char)
            if not mon:
                return None
            date_str = f"20{yy}-{mon}-{dd}"
            return (root, date_str, int(strike_s), opt)

        return None

    def _load_dhan_scrip_master(self):
        """Download Dhan F&O scrip master CSV once per session."""
        if not hasattr(self, "_dhan_scrip_cache"):
            self._dhan_scrip_cache = {}
        if not hasattr(self, "_dhan_scrip_loaded"):
            self._dhan_scrip_loaded = False
        if self._dhan_scrip_loaded:
            return

        try:
            import requests as _req, csv as _csv, io as _io
            r = _req.get(
                "https://images.dhan.co/api-data/api-scrip-master.csv",
                timeout=15)
            r.raise_for_status()
            reader = _csv.DictReader(_io.StringIO(r.text))
            count = 0
            for row in reader:
                if (row.get("SEM_SEGMENT") not in ("D", "B")
                        or row.get("SEM_INSTRUMENT_NAME") not in ("OPTIDX", "OPTFUT", "OPTSTK")):
                    continue
                sid     = row.get("SEM_SMST_SECURITY_ID", "").strip()
                sym     = row.get("SEM_TRADING_SYMBOL", "").strip()
                expiry  = row.get("SEM_EXPIRY_DATE", "").strip()
                strike  = row.get("SEM_STRIKE_PRICE", "").strip()
                opt_t   = row.get("SEM_OPTION_TYPE", "").strip()
                if not (sid and sym and expiry and strike and opt_t):
                    continue
                root = sym.split("-")[0]
                date_str = expiry[:10]
                try:
                    strike_int = int(float(strike))
                except ValueError:
                    continue
                key = (root, date_str, strike_int, opt_t)
                self._dhan_scrip_cache[key] = sid
                count += 1
            self._dhan_scrip_loaded = True
            self.log(f"📡 Dhan scrip master loaded: {count} F&O option entries")
        except Exception as e:
            self.log(f"⚠️  Dhan scrip master load failed: {e}")

    def _lookup_dhan_token(self, tradingsymbol: str, exchange: str):
        """Look up Dhan security_id for an Angel One trading symbol."""
        self._load_dhan_scrip_master()
        key = self._parse_angel_option_symbol(tradingsymbol)
        if key is None:
            self.log(f"⚠️  Dhan: cannot parse symbol '{tradingsymbol}'")
            return None
        sid = self._dhan_scrip_cache.get(key)
        if sid:
            print(f"Dhan token lookup: {tradingsymbol} → key={key} → {sid}")
        else:
            self.log(f"⚠️  Dhan: no match for {tradingsymbol} (key={key})")
        return sid

    def _dhan_exchange(self, angel_exchange):
        """Map Angel One exchange codes to Dhan exchange segment strings."""
        return {
            "NFO": "NSE_FNO",
            "BFO": "BSE_FNO",
            "NSE": "NSE",
            "BSE": "BSE",
            "MCX": "MCX",
        }.get(angel_exchange, "NSE_FNO")

    def _kotak_exchange(self, angel_exchange):
        """Map Angel One exchange codes to Kotak Neo format."""
        return {
            "NFO": "nse_fo",
            "BFO": "bse_fo",
            "NSE": "nse_cm",
            "BSE": "bse_cm",
            "MCX": "mcx_fo",
        }.get(angel_exchange, "nse_fo")

    def _angel_to_kotak_symbol(self, angel_symbol):
        """Convert Angel One option symbol to Kotak Neo format."""
        import calendar, re
        MONTH_NUM = {
            'JAN': 1, 'FEB': 2, 'MAR': 3, 'APR': 4,
            'MAY': 5, 'JUN': 6, 'JUL': 7, 'AUG': 8,
            'SEP': 9, 'OCT': 10, 'NOV': 11, 'DEC': 12,
        }
        MONTH_WEEKLY_CODE = {
            'JAN': '1', 'FEB': '2', 'MAR': '3', 'APR': '4',
            'MAY': '5', 'JUN': '6', 'JUL': '7', 'AUG': '8',
            'SEP': '9', 'OCT': 'O', 'NOV': 'N', 'DEC': 'D',
        }
        MCX_UNDERLYINGS = {
            "CRUDEOIL", "CRUDEOILM", "NATURALGAS", "NATURALGASM",
            "GOLD", "GOLDM", "GOLDPETAL", "SILVER", "SILVERM",
            "COPPER", "ZINC", "LEAD", "ALUMINIUM", "NICKEL",
        }

        m = re.match(r'^([A-Z]+)(\d{2})([A-Z]{3})(\d{2})(\d+)(CE|PE)$', angel_symbol)
        if not m:
            return angel_symbol

        sym, dd, mmm, yy, strike, opt = m.groups()
        month_num = MONTH_NUM.get(mmm)
        if not month_num:
            return angel_symbol
        month_weekly_code = MONTH_WEEKLY_CODE.get(mmm, str(month_num))

        day  = int(dd)
        year = 2000 + int(yy)

        if sym in MCX_UNDERLYINGS:
            return angel_symbol

        if year > 2040:
            actual_strike = yy + strike
            return f"{sym}{dd}{mmm}{actual_strike}{opt}"

        _, last_day = calendar.monthrange(year, month_num)
        expiry_date = dt.date(year, month_num, day)
        monthly_weekday = 1 if expiry_date >= dt.date(2025, 9, 1) else 3
        last_monthly_expiry = max(d for d in range(1, last_day + 1)
                                  if dt.date(year, month_num, d).weekday() == monthly_weekday)

        weekly_symbol = f"{sym}{yy}{month_weekly_code}{dd}{strike}{opt}"
        legacy_weekly_symbol = f"{sym}{yy}{mmm}{dd}{strike}{opt}"
        allow_monthly_fallback = True

        if day == last_monthly_expiry:
            primary  = f"{sym}{yy}{mmm}{strike}{opt}"
            fallback = weekly_symbol
        else:
            primary  = weekly_symbol
            allow_monthly_fallback = last_monthly_expiry - 6 <= day < last_monthly_expiry
            fallback = f"{sym}{yy}{mmm}{strike}{opt}"

        if not allow_monthly_fallback:
            fallback = None

        nse_cache = getattr(self, "_kotak_scrip_cache", {}).get("nse_fo", {})
        if nse_cache:
            for candidate in (primary, legacy_weekly_symbol, fallback):
                if candidate and candidate in nse_cache:
                    return candidate
        return primary

    # ==========================================================
    # MANUAL PUNCH TRADE  (from Strike LTP panel buttons)
    # ==========================================================
    def manual_punch_trade(self, token, transaction_type):
        """
        Place an immediate BUY or SELL from the Strike LTP panel.
        """
        state = self.strike_state.get(token)
        if not state:
            self.log(f"⚠️  Strike not found for token {token} — add it first.")
            return

        # Update lot_size from per-row lots
        lots = self.strike_row_lots.get(token, 1)
        if lots:
            new_lots = max(1, lots)
            state["lot_size"] = self.get_lot_size() * new_lots

        ltp = state.get("ltp") or 0

        if transaction_type == "BUY":
            if state.get("trade_open"):
                self.log(f"ℹ️  A trade is already open for {state.get('tradingsymbol', token)}.")
                return
            if ltp <= 0:
                self.log(f"⚠️  No live LTP yet for {state.get('tradingsymbol', token)} — cannot price the entry.")
                return
            threading.Thread(
                target=lambda: self.open_trade(token, ltp),
                daemon=True, name="manual-buy").start()
            self.log(f"🟢 Manual BUY punched: {state['tradingsymbol']} "
                     f"@ {ltp}  qty={state['lot_size']}")

        else:  # SELL
            if state.get("trade_open") and self.tee is not None:
                exit_ltp = ltp if ltp > 0 else (state.get("entry_price") or 0)
                self.tee._exit_trade(token, exit_ltp, "MANUAL_EXIT")
                self.log(f"🔴 Manual SELL (exit): {state['tradingsymbol']} "
                         f"@ {exit_ltp}  qty={state['lot_size']}")
            else:
                resp = self.place_order(token, "SELL")
                self.log(f"🔴 Manual SELL: {state['tradingsymbol']} "
                         f"@ {ltp}  qty={state['lot_size']}  resp={resp}")

    # ==========================================================
    def _get_candle_sl_target(self, token, price):
        """Return (sl_price, target_price) from candle data for PRICE_BAND mode."""
        mode = self.candle_sl_mode_var.get()
        if mode == "points":
            return None, None

        df = self.ce.get_candles(token) if self.ce else None
        if df is None or len(df) < 2:
            return None, None

        target_tf = self.sl_candle_tf_var.get()
        df = _resample_candles(df, target_tf)
        if df is None or len(df) < 2:
            return None, None

        prev = df.iloc[-2]

        if mode == "prev_ohlc":
            sl_field  = self.sl_ohlc_field_var.get()
            tgt_field = self.target_ohlc_field_var.get()
            return float(prev[sl_field]), float(prev[tgt_field])

        elif mode == "pct_entry":
            sl_pct  = self.sl_pct_entry_var.get() / 100
            tgt_pct = self.target_pct_entry_var.get() / 100
            return round(price * (1 - sl_pct), 2), round(price * (1 + tgt_pct), 2)

        elif mode == "swing_low":
            n = self.swing_lookback_var.get()
            window = df.iloc[-(n + 1):-1]
            if window.empty:
                return None, None
            return round(float(window["low"].min()), 2), None

        return None, None

    # ==========================================================
    # OPEN TRADE
    # ==========================================================
    def open_trade(self, token, price, broker=None, side=None,
                   sl_points=None, tgt_points=None):
        """
        Open a trade position for the given token at the given price.

        sl_points / tgt_points: pass explicitly from place_manual_trade() to
        avoid the old race-condition pattern where _manual_sl_override was
        cleared by a separate thread before this function could read it.
        When None (auto-triggered trades), falls back to state values.
        """
        with self.lock:
            state = self.strike_state.get(token)
            if not state or state["order_in_progress"]:
                return
            state["order_in_progress"] = True

        eff_side = (side or "BUY").upper()
        resp = self.place_order(token, eff_side, broker=broker)
        if not resp:
            print("Order rejected.")
            with self.lock:
                state = self.strike_state.get(token)
                if state:
                    state["order_in_progress"] = False
            return

        # Resolve SL / target points — explicit params first, then state, never GUI dict
        if sl_points is None:
            sl_points = float(getattr(self, "_manual_sl_override", None) or
                              self.state.manual_sl_pts or 50)
        if tgt_points is None:
            tgt_points = float(getattr(self, "_manual_tgt_override", None) or
                               self.state.manual_tgt_pts or 100)

        # PRICE_BAND mode: override sl_points/tgt_points from candle high/low
        if self.state.entry_mode == "PRICE_BAND":
            c_sl, c_tgt = self._get_candle_sl_target(token, price)
            if c_sl is not None:
                sl_points = price - c_sl
            if c_tgt is not None:
                tgt_points = c_tgt - price

        df_now = self.ce.get_candles(token) if self.ce else None
        use_gexp = (self.state.gexp_override and df_now is not None and
                    self.gamma_expansion_detector(df_now))

        if use_gexp:
            method = self.state.gexp_method
            if method == "approach1":
                sl_pct  = self.state.gexp_sl_pct / 100
                rr      = self.state.gexp_rr
                if eff_side == "SELL":
                    sl   = round(price * (1 + sl_pct), 2)
                    risk = sl - price
                    targets = [round(price - risk * rr, 2)]
                else:
                    sl   = round(price * (1 - sl_pct), 2)
                    risk = price - sl
                    targets = [round(price + risk * rr, 2)]
            else:
                if eff_side == "SELL":
                    sl = round(price + self.state.gexp_tsl_step, 2)
                else:
                    sl = round(price - self.state.gexp_tsl_step, 2)
                targets = []
        else:
            if eff_side == "SELL":
                sl      = round(price + sl_points, 2)
                targets = [round(max(0.05, price - tgt_points), 2)]
            else:
                sl      = round(max(0.05, price - sl_points), 2)
                targets = [round(price + tgt_points, 2)]

        with self.lock:
            state = self.strike_state[token]
            state.update({
                "trade_open":           True,
                "entry_band_triggered": False,
                "entry_taken_today":    True,
                "order_in_progress":    False,
                "entry_price":          price,
                "sl":                   sl,
                "highest_price":        price,
                "targets":              targets,
                "targets_hit":          [],
                "gexp_override":        use_gexp,
                "gexp_method":          self.state.gexp_method if use_gexp else "none",
                "gexp_tsl_step":        self.state.gexp_tsl_step if use_gexp else 0,
            })

        entry_time = dt.datetime.now()
        ema = rsi = vwap = sd1u = sd1l = vol = None
        if df_now is not None and len(df_now) > 0:
            last = df_now.iloc[-1]
            ema  = last.get("ema")
            rsi  = last.get("rsi")
            vwap = last.get("vwap")
            sd1u = last.get("vwap_upper1")
            sd1l = last.get("vwap_lower1")
            vol  = last.get("volume")

        self.running_positions[token] = {
            "Date":                entry_time.date(),
            "Token":               token,
            "Symbol":              f"{self.state.index}{state['strike']}{state['type']}",
            "SL_Points":           sl_points,
            "Target_Points":       tgt_points,
            "EntryTime":           entry_time,
            "EntryPrice":          price,
            "IntendedEntryPrice":  price,
            "Qty":                 state["lot_size"],
            "lots":                state.get("lots", 1),
            "side":                eff_side,
            "EMA":                 ema,
            "RSI":                 rsi,
            "VWAP":                vwap,
            "VWAP_SD1_UP":         sd1u,
            "VWAP_SD1_DOWN":       sd1l,
            "EntryVolume":         vol,
        }
        # Broadcast to web clients (calls WebBotApp.add_trade_row override in bot_core.py)
        self.add_trade_row(token, price, side=eff_side)
        self.state.status = f"{token} {eff_side} @ {price}"
        self.ws.broadcast_sync({"type": "status", "value": self.state.status})

    def add_trade_row(self, token, entry_price, side="BUY"):
        """Add trade row to state and broadcast to web clients."""
        data       = self.strike_state[token]
        entry_time = dt.datetime.now().strftime("%H:%M:%S")
        index      = self.state.index.upper()
        instrument = f"{index} {data['strike']} {data['type']}"
        tgt_disp   = round(data["targets"][0], 2) if data["targets"] else 0
        sl_disp    = round(data["sl"], 2) if data.get("sl") is not None else 0
        lots       = data.get("lots", 1)

        self.state.trade_rows[token] = {
            "token":       token,
            "entry_time":  entry_time,
            "instrument":  instrument,
            "side":        side,
            "opt_type":    data.get("type", "CE"),
            "lots":        lots,
            "qty":         data["lot_size"],
            "entry_price": entry_price,
            "ltp":         entry_price,
            "sl":          sl_disp,
            "target":      tgt_disp,
            "pnl":         0.0,
            "status":      "RUNNING",
        }

        self.ws.broadcast_sync({
            "type":        "trade_open",
            "token":       token,
            "entry_time":  entry_time,
            "instrument":  instrument,
            "side":        side,
            "opt_type":    data.get("type", "CE"),
            "lots":        lots,
            "qty":         data["lot_size"],
            "entry_price": entry_price,
            "sl":          sl_disp,
            "target":      tgt_disp,
        })

    def _apply_sl_tgt_edit(self, token, new_sl=None, new_tgt=None, new_qty=None):
        """Apply user-typed Qty / SL / Target values to a live trade."""
        row_data = self.state.trade_rows.get(token)
        st       = self.strike_state.get(token)
        if not st or not st.get("trade_open"):
            return

        try:
            if new_sl is None:
                new_sl  = float(row_data["sl"])
            if new_tgt is None:
                new_tgt = float(row_data["target"])
            if new_qty is None:
                new_qty = int(float(row_data["qty"]))
        except (ValueError, TypeError, KeyError):
            return

        # Validate SL and Target direction against entry price and trade side.
        # trade_rows is the authoritative source: add_trade_row() always writes
        # "entry_price" and "side" (lowercase) to it.
        entry = float(row_data.get("entry_price") or st.get("entry_price") or 0)
        side  = (row_data.get("side") or "BUY").upper()
        if entry > 0:
            if side == "BUY":
                if new_sl >= entry:
                    raise ValueError(
                        f"BUY trade: SL ({new_sl}) must be less than entry price ({entry})")
                if new_tgt <= entry:
                    raise ValueError(
                        f"BUY trade: Target ({new_tgt}) must be greater than entry price ({entry})")
            else:  # SELL
                if new_sl <= entry:
                    raise ValueError(
                        f"SELL trade: SL ({new_sl}) must be greater than entry price ({entry})")
                if new_tgt >= entry:
                    raise ValueError(
                        f"SELL trade: Target ({new_tgt}) must be less than entry price ({entry})")

        old_qty   = st["lot_size"]
        extra_qty = new_qty - old_qty
        if extra_qty > 0:
            def _add_qty(eq=extra_qty, nq=new_qty):
                self.place_order(token, "BUY", qty_override=eq)
                with self.lock:
                    st["lot_size"] = nq
                    if token in self.running_positions:
                        self.running_positions[token]["Qty"] = nq
                self.log(f"➕ {token}: +{eq} qty added — total {nq}")
            threading.Thread(target=_add_qty, daemon=True,
                             name="add-qty").start()

        with self.lock:
            st["sl"]      = new_sl
            st["targets"] = [new_tgt]
        if row_data:
            row_data["sl"]     = new_sl
            row_data["target"] = new_tgt
            row_data["qty"]    = new_qty
        self.log(f"✏️  {token}: SL → {new_sl}  Target → {new_tgt}")

    def manual_close_trade(self, token, ltp_hint=None):
        """Called when the user clicks Close on an active trade row.

        ltp_hint: the price the frontend was actually displaying at the moment
        Close was clicked — the most reliable source (same priority used for
        manual trade entry), since strike_state['ltp'] can go stale for tokens
        whose tick feed isn't continuously updating it.
        """
        st = self.strike_state.get(token)
        if not st or not st.get("trade_open"):
            self.log(f"⚠️  No open trade to close for token {token}")
            return
        row_data  = self.state.trade_rows.get(token)
        ltp = (ltp_hint or (row_data.get("ltp") if row_data else None)
               or st.get("ltp") or st.get("entry_price", 0))
        self.log(f"🔴 Manual close requested — {st.get('tradingsymbol','')}")
        if self.tee:
            # _exit_trade handles state cleanup, cumulative_pnl update, and trade_closed broadcast
            self.tee._exit_trade(token, ltp, "MANUAL")
        else:
            open_side = ((row_data.get("side") if row_data else None) or "BUY").upper()
            exit_tx   = "BUY" if open_side == "SELL" else "SELL"
            self.place_order(token, exit_tx)
            with self.lock:
                st["trade_open"] = False
            # Update trade row status and remove from running positions
            if row_data:
                row_data["status"] = "CLOSED"
            self.running_positions.pop(token, None)
            # Compute P&L from live LTP vs entry price (qty reflects any lots added/removed)
            entry = (row_data.get("entry_price", 0) if row_data else 0)
            qty   = (row_data.get("qty") if row_data else None) or st.get("lot_size", 1)
            pnl = (round((entry - ltp) * qty, 2)
                   if open_side == "SELL"
                   else round((ltp - entry) * qty, 2))
            self.cumulative_pnl += pnl
            self.ws.broadcast_sync({
                "type":           "trade_closed",
                "token":          token,
                "reason":         "MANUAL",
                "pnl":            round(pnl, 2),
                "exit_price":     ltp,
                "cumulative_pnl": self.cumulative_pnl,
            })
        # Clear entry_taken_today so the user can re-enter the same strike without
        # hitting the "Entry already taken today" block in place_manual_trade.
        with self.lock:
            st_now = self.strike_state.get(token)
            if st_now:
                st_now["entry_taken_today"] = False

    # ==========================================================
    # MANAGE TRADE  (called from TradeExecutionEngine via on_tick)
    # ==========================================================
    def manage_trade(self, token, ltp):
        """Delegate to TradeExecutionEngine."""
        if self.tee:
            self.tee.on_tick(token, ltp)
