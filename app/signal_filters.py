import datetime as dt

import pandas as pd


def _eval_single_condition(cond, last, prev, ltp, context=None):
    """Evaluate one Rule Builder condition dict against a candle row."""
    ind = cond.get("indicator", "")
    op  = cond.get("operator", "")
    ctx = context or {}
    try:
        threshold = float(cond.get("value", 0))
    except (TypeError, ValueError):
        threshold = 0.0

    try:
        if ind == "RSI":
            rsi = last.get("rsi")
            if pd.isna(rsi):
                return False
            return rsi > threshold if "greater" in op else rsi < threshold

        if ind == "EMA Cross":
            ema_now  = last.get("ema")
            ema_prev = prev.get("ema")
            c_now    = last.get("close")
            c_prev   = prev.get("close")
            if any(pd.isna(v) for v in [ema_now, ema_prev, c_now, c_prev]):
                return False
            if "above" in op:
                return c_prev <= ema_prev and c_now > ema_now
            return c_prev >= ema_prev and c_now < ema_now

        if ind == "Price vs EMA":
            ema = last.get("ema")
            c   = last.get("close")
            if pd.isna(ema) or pd.isna(c):
                return False
            return c > ema if ">" in op else c < ema

        if ind == "ADX":
            adx = last.get("adx")
            if pd.isna(adx):
                return False
            return adx > threshold

        if ind == "DI Cross":
            pdi = last.get("plus_di")
            mdi = last.get("minus_di")
            if pd.isna(pdi) or pd.isna(mdi):
                return False
            return pdi > mdi if "DI+ > DI-" in op else mdi > pdi

        if ind == "Supertrend":
            sd = last.get("supertrend_dir")
            if pd.isna(sd):
                return False
            return sd == 1 if "Bullish" in op else sd == -1

        if ind == "Price vs VWAP":
            vwap = last.get("vwap")
            c    = last.get("close")
            if pd.isna(vwap) or pd.isna(c):
                return False
            return c > vwap if ">" in op else c < vwap

        if ind == "Price vs VWAP Upper1":
            band = last.get("vwap_upper1")
            c    = last.get("close")
            if pd.isna(band) or pd.isna(c):
                return False
            return c > band if ">" in op else c < band

        if ind == "Price vs VWAP Lower1":
            band = last.get("vwap_lower1")
            c    = last.get("close")
            if pd.isna(band) or pd.isna(c):
                return False
            return c > band if ">" in op else c < band

        if ind == "Candle Direction":
            c = last.get("close")
            o = last.get("open")
            if pd.isna(c) or pd.isna(o):
                return False
            return c > o if "Bullish" in op else c < o

        # ── Spot 15-min Pinbar Retest indicators ──────────────────────────
        if ind == "Spot 15m: Pinbar Detected":
            return ctx.get("pinbar_candle_a") is not None

        if ind == "Spot 15m: Candle B Confirmed":
            return ctx.get("pinbar_b_confirmed", False)

        if ind == "Spot 15m: At Pinbar High":
            ca       = ctx.get("pinbar_candle_a")
            spot_ltp = ctx.get("spot_ltp")
            if not ca or not spot_ltp:
                return False
            return abs(float(spot_ltp) - float(ca["high"])) <= threshold

    except Exception:
        return False

    return False


class SignalFilterMixin:
    """Spot detection and entry condition helpers."""

    def compute_pdh_pdl(self, date=None):
        manual_pdh = self.pdh_value_var.get()
        manual_pdl = self.pdl_value_var.get()
        if manual_pdh > 0 or manual_pdl > 0:
            return (manual_pdh or None, manual_pdl or None)
        bt_index_df = getattr(self, 'bt_index_df', None)
        if bt_index_df is None:
            return None, None
        try:
            if date is None:
                date = dt.datetime.now().date()
            prev_data = bt_index_df[bt_index_df["date"] < date]
            if prev_data.empty:
                return None, None
            prev_date = prev_data["date"].max()
            prev_day  = prev_data[prev_data["date"] == prev_date]
            return float(prev_day["high"].max()), float(prev_day["low"].min())
        except Exception as e:
            print("compute_pdh_pdl error:", e)
            return None, None

    def check_ema_cross_signal(self, df):
        fast = self.ema_fast_var.get()
        slow = self.ema_slow_var.get()
        if df is None or len(df) < max(fast, slow) + 2:
            return False
        try:
            df = df.copy()
            df["ema_fast"] = df["close"].ewm(span=fast, adjust=False).mean()
            df["ema_slow"] = df["close"].ewm(span=slow, adjust=False).mean()
            prev = df.iloc[-2]
            last = df.iloc[-1]
            return (prev["ema_fast"] <= prev["ema_slow"] and
                    last["ema_fast"] >  last["ema_slow"])
        except Exception as e:
            print("check_ema_cross_signal error:", e)
            return False

    def check_pdh_pdl_touch(self, df, pdh, pdl):
        if df is None or len(df) < 2:
            return False
        last   = df.iloc[-1]
        target = self.pdh_pdl_target_var.get()
        if pdh and target in ("PDH", "BOTH") and last["high"] >= pdh:
            return True
        if pdl and target in ("PDL", "BOTH") and last["low"] <= pdl:
            return True
        return False

    def entry_band_hit(self, ltp):
        try:
            ep_raw  = self.numeric_entries["Entry Price"].get_value()
            tol_raw = self.numeric_entries["Tolerance"].get_value()
            if ep_raw is None or tol_raw is None:
                return False
            entry_price = float(ep_raw)
            tolerance   = float(tol_raw)
        except (TypeError, ValueError):
            return False
        return (entry_price - tolerance) <= ltp <= (entry_price + tolerance)

    def vwap_reclaim_entry(self, df):
        if df is None or len(df) < 3:
            return None
        prev = df.iloc[-2]
        last = df.iloc[-1]
        if pd.isna(prev.get("vwap_lower1")) or pd.isna(last.get("vwap_lower1")):
            return None
        if (prev["close"] < prev["vwap_lower1"]
                and last["close"] > last["vwap_lower1"]):
            body      = abs(last["close"] - last["open"])
            prev_body = abs(prev["close"] - prev["open"])
            if body > prev_body:
                return last["high"]
        return None

    def gamma_expansion_detector(self, df):
        if df is None or len(df) < 20:
            return False
        last   = df.iloc[-1]
        prev   = df.iloc[-2]
        recent = df.tail(5)
        if abs(last["close"] - last["open"]) < abs(prev["close"] - prev["open"]) * 1.3:
            return False
        vol_mean = recent["volume"].mean()
        if vol_mean == 0 or last["volume"] < vol_mean * 1.5:
            return False
        if last["close"] < last["vwap"]:
            return False
        if (last["high"] - last["low"]) < (recent["high"].max() - recent["low"].min()) * 0.25:
            return False
        return True

    # ── Rule Builder evaluation ────────────────────────────────────────────────

    def eval_rule_builder(self, df, ltp):
        """Evaluate all Rule Builder conditions against the latest closed candle."""
        if df is None or len(df) < 2:
            return False
        last = df.iloc[-1]
        prev = df.iloc[-2]
        conditions = self._get_rule_conditions()
        if not conditions:
            return False
        index_name = ""
        try:
            index_name = self.index_var.get().upper()
        except Exception:
            pass
        context = {
            "pinbar_candle_a":    getattr(self, "_pinbar_candle_a", None),
            "pinbar_b_confirmed": getattr(self, "_pinbar_b_confirmed", False),
            "spot_ltp":           getattr(self, "_spot_ltp_cache", {}).get(index_name),
        }
        results = [_eval_single_condition(c, last, prev, ltp, context) for c in conditions]
        logic = self.rule_logic_var.get()
        return all(results) if logic == "AND" else any(results)

    def compute_rsi(self, series, period):
        delta    = series.diff()
        gain     = delta.clip(lower=0)
        loss     = -delta.clip(upper=0)
        avg_gain = gain.ewm(alpha=1/period, adjust=False).mean()
        avg_loss = loss.ewm(alpha=1/period, adjust=False).mean()
        rs       = avg_gain / avg_loss
        return 100 - (100 / (1 + rs))
