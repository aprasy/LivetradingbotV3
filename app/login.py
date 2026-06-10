import os
import json as _json
import threading
import datetime as dt
import pyotp
import requests
import time

import config
from SmartApi import SmartConnect
from SmartApi.smartWebSocketV2 import SmartWebSocketV2


# ── Credential storage ────────────────────────────────────────────────────────

def _creds_path():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, "credentials.json")


def _load_all_credentials():
    path = _creds_path()
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return _json.load(f)
    except Exception:
        return {}


def _save_broker_credentials(broker, creds_dict):
    path = _creds_path()
    try:
        all_creds = _load_all_credentials()
        all_creds[broker] = creds_dict
        with open(path, "w", encoding="utf-8") as f:
            _json.dump(all_creds, f, indent=2)
    except Exception as e:
        print(f"[credentials] save failed: {e}")


def _default_creds(broker):
    """Return config.py values as fallback when credentials.json has no entry."""
    if broker == "angel":
        return {
            "api_key":     getattr(config, "API_KEY", ""),
            "client_id":   getattr(config, "CLIENT_ID", ""),
            "pin":         getattr(config, "PIN", ""),
            "totp_secret": getattr(config, "TOTP_SECRET", ""),
        }
    if broker == "kotak":
        return {
            "consumer_key": getattr(config, "KOTAK_CONSUMER_KEY", ""),
            "mobile_no":    getattr(config, "KOTAK_MOBILE_NO", ""),
            "ucc":          getattr(config, "KOTAK_UCC", ""),
            "mpin":         getattr(config, "KOTAK_MPIN", ""),
            "totp_secret":  getattr(config, "KOTAK_TOTP_SECRET", ""),
        }
    if broker == "dhan":
        return {
            "client_id":    getattr(config, "DHAN_CLIENT_ID", ""),
            "access_token": getattr(config, "DHAN_ACCESS_TOKEN", ""),
        }
    return {}


def _load_accounts():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, "accounts.json")
    if not os.path.exists(path):
        return {"angel": [], "kotak": [], "dhan": []}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = _json.load(fh)
        return {k: data.get(k, []) for k in ("angel", "kotak", "dhan")}
    except Exception as exc:
        print(f"[accounts.json] parse error: {exc}")
        return {"angel": [], "kotak": [], "dhan": []}


def _save_accounts(all_accounts):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, "accounts.json")
    try:
        with open(path, "w", encoding="utf-8") as fh:
            _json.dump(all_accounts, fh, indent=2)
    except Exception as exc:
        print(f"[accounts.json] save error: {exc}")


def _get_neo_version():
    try:
        import neo_api_client
        return getattr(neo_api_client, "__version__", "unknown")
    except Exception:
        return "not installed"


# ─────────────────────────────────────────────────────────────────────────────

class LoginMixin:
    """Broker login, credential popup, instrument master, market LTP WebSocket."""

    # show_login_popup and show_add_account_popup removed — handled by web frontend modals.
    # API endpoints /api/login and /api/add_account call _login_* and add_sub_account_api directly.

    def add_sub_account_api(self, broker, label, creds):
        """
        Add a sub-account for copy trading (called from REST API).
        Returns (ok, msg).
        """
        BROKER_LABELS = {"angel": "Angelone", "kotak": "Kotak Neo", "dhan": "Dhan HQ"}
        ok, msg, session = False, "", None

        if broker == "angel":
            try:
                totp = pyotp.TOTP(creds["totp_secret"]).now()
                sc   = SmartConnect(api_key=creds["api_key"], timeout=30)
                data = sc.generateSession(creds["client_id"], creds["pin"], totp)
                if not data.get("status"):
                    raise Exception("Angel login failed")
                session, ok = sc, True
            except Exception as e:
                msg = str(e)
        elif broker == "kotak":
            try:
                from neo_api_client import NeoAPI
                neo = NeoAPI(consumer_key=creds["consumer_key"],
                             environment="prod",
                             access_token=None, neo_fin_key=None)
                t = pyotp.TOTP(creds["totp_secret"]).now()
                neo.totp_login(mobile_number=str(creds["mobile_no"]),
                               ucc=str(creds["ucc"]), totp=t)
                resp = neo.totp_validate(mpin=str(creds["mpin"]))
                ok = resp is not None and not (
                    isinstance(resp, dict) and
                    (resp.get("error") or resp.get("Error") or resp.get("fault")))
                if ok:
                    session = neo
                else:
                    msg = str(resp)
            except Exception as e:
                msg = str(e)
        elif broker == "dhan":
            try:
                from dhanhq import dhanhq as DhanHQ, DhanContext
                ctx  = DhanContext(client_id=creds["client_id"],
                                   access_token=creds["access_token"])
                dhan = DhanHQ(ctx)
                r    = dhan.get_fund_limits()
                if isinstance(r, dict) and r.get("status") == "failure":
                    raise Exception(r.get("remarks") or "auth failed")
                session, ok = dhan, True
            except Exception as e:
                msg = str(e)

        if ok and session is not None:
            if broker == "angel":
                self._angel_sub_sessions.append(session)
            elif broker == "kotak":
                self._kotak_sub_sessions.append(session)
            elif broker == "dhan":
                self._dhan_sub_sessions.append(session)
            acct_entry = dict(creds, label=label)
            all_accts  = _load_accounts()
            all_accts.setdefault(broker, []).append(acct_entry)
            _save_accounts(all_accts)
            self.log(f"✅ Sub-account [{label}] added ({BROKER_LABELS.get(broker, broker)})")
            self._refresh_broker_indicators()

        return ok, msg

    # ==========================================================
    # INDIVIDUAL BROKER LOGIN METHODS
    # ==========================================================

    def _login_angel(self, creds):
        """Login to Angel One with the given credential dict. Returns (ok, msg)."""
        try:
            totp = pyotp.TOTP(creds["totp_secret"]).now()
            self.smart = SmartConnect(api_key=creds["api_key"], timeout=30)
            data = self.smart.generateSession(
                creds["client_id"], creds["pin"], totp)
            if not data.get("status"):
                raise Exception("Angel One Login Failed — bad response")
            self.jwt_token   = data["data"]["jwtToken"].replace("Bearer ", "")
            self.feed_token  = data["data"]["feedToken"]
            self.client_code = data["data"]["clientcode"]
            self.angel_logged_in = True
            self.is_logged_in    = True
            self.log("✅ Angel One Login Success")
            _save_broker_credentials("angel", creds)
            self._refresh_broker_indicators()
            self.start_market_ltp_stream()
            self.ws.broadcast_sync({
                "type":   "login_status",
                "broker": "angel",
                "ok":     True,
            })
            threading.Thread(target=self._init_sub_account_lists,
                             daemon=True, name="sub-acct-login").start()
            return True, ""
        except Exception as e:
            self.angel_logged_in = False
            self.log(f"❌ Angel One Login Failed: {e}")
            self.ws.broadcast_sync({
                "type":   "login_status",
                "broker": "angel",
                "ok":     False,
                "msg":    str(e),
            })
            return False, str(e)

    def _login_kotak(self, creds):
        """Login to Kotak Neo with the given credential dict. Returns (ok, msg)."""
        try:
            from neo_api_client import NeoAPI
        except ImportError:
            msg = ("neo_api_client not installed.\n"
                   "Run: pip install --force-reinstall "
                   "\"git+https://github.com/Kotak-Neo/Kotak-neo-api-v2.git@v2.0.1\"")
            self.log(f"❌ Kotak: {msg}")
            return False, msg

        try:
            self.log("🔄 Kotak Neo: initialising NeoAPI (v2 SDK)…")
            self.kotak = NeoAPI(
                consumer_key=creds["consumer_key"],
                environment="prod",
                access_token=None, neo_fin_key=None,
            )
            kotak_totp = pyotp.TOTP(creds["totp_secret"]).now()
            self.log(f"🔄 Kotak Neo: Step 1 — totp_login() TOTP={kotak_totp}…")
            login_resp = self.kotak.totp_login(
                mobile_number=str(creds["mobile_no"]),
                ucc=str(creds["ucc"]),
                totp=kotak_totp,
            )
            self.log(f"   Kotak totp_login() raw: {login_resp}")
            if isinstance(login_resp, dict):
                err1 = (login_resp.get("error") or login_resp.get("Error")
                        or login_resp.get("message", ""))
                stat1 = str(login_resp.get("status", "")).lower()
                if err1 and stat1 not in ("ok", "success", "200", ""):
                    raise Exception(f"Kotak totp_login() failed — {err1}")

            self.log("🔄 Kotak Neo: Step 2 — totp_validate() MPIN…")
            resp = self.kotak.totp_validate(mpin=str(creds["mpin"]))
            self.log(f"   Kotak totp_validate() raw: {resp}")

            kotak_ok = False
            if resp is not None:
                if isinstance(resp, dict):
                    status_val = str(resp.get("status", "")).lower()
                    error_val  = resp.get("error") or resp.get("Error") or resp.get("fault")
                    has_token  = bool(
                        resp.get("token") or resp.get("access_token")
                        or resp.get("trade_token")
                        or (isinstance(resp.get("data"), dict)
                            and (resp["data"].get("token")
                                 or resp["data"].get("trade_token"))))
                    if not error_val:
                        if status_val in ("ok", "success", "200") or has_token:
                            kotak_ok = True
                        elif status_val == "":
                            kotak_ok = True
                elif resp is True or str(resp).lower() in ("ok", "success"):
                    kotak_ok = True

            if kotak_ok:
                self.kotak_logged_in = True
                self.log("✅ Kotak Neo Login Success")
                _save_broker_credentials("kotak", creds)
                self._refresh_broker_indicators()
                self.ws.broadcast_sync({
                    "type":   "login_status",
                    "broker": "kotak",
                    "ok":     True,
                })
                threading.Thread(target=self._init_sub_account_lists,
                                 daemon=True, name="sub-acct-login").start()
                return True, ""
            else:
                raise Exception(
                    f"Kotak login response did not indicate success.\nRaw: {resp}")
        except Exception as e:
            self.kotak_logged_in = False
            self.log(f"❌ Kotak Neo Login Failed: {e}")
            self.ws.broadcast_sync({
                "type":   "login_status",
                "broker": "kotak",
                "ok":     False,
                "msg":    str(e),
            })
            return False, str(e)

    def _login_dhan(self, creds):
        """Login to Dhan HQ with the given credential dict. Returns (ok, msg)."""
        try:
            from dhanhq import dhanhq as DhanHQ, DhanContext
        except ImportError:
            msg = "dhanhq not installed. Run: pip install dhanhq"
            self.log(f"❌ Dhan: {msg}")
            return False, msg

        try:
            self.log("🔄 Dhan HQ: initialising client…")
            ctx = DhanContext(
                client_id=creds["client_id"],
                access_token=creds["access_token"],
            )
            self.dhan_context = ctx
            self.dhan = DhanHQ(ctx)
            resp = self.dhan.get_fund_limits()
            if isinstance(resp, dict) and resp.get("status") == "failure":
                raise Exception(resp.get("remarks") or resp.get("message") or "Dhan auth failed")
            self.dhan_logged_in = True
            self.log("✅ Dhan Login Success")
            _save_broker_credentials("dhan", creds)
            self._refresh_broker_indicators()
            self.ws.broadcast_sync({
                "type":   "login_status",
                "broker": "dhan",
                "ok":     True,
            })
            threading.Thread(
                target=self._load_dhan_scrip_master,
                daemon=True, name="dhan-scrip-preload").start()
            threading.Thread(target=self._init_sub_account_lists,
                             daemon=True, name="sub-acct-login").start()
            return True, ""
        except Exception as e:
            self.dhan_logged_in = False
            self.log(f"❌ Dhan Login Failed: {e}")
            self.ws.broadcast_sync({
                "type":   "login_status",
                "broker": "dhan",
                "ok":     False,
                "msg":    str(e),
            })
            return False, str(e)

    # ==========================================================
    # LOGOUT
    # ==========================================================
    def _logout_angel(self):
        self.angel_logged_in = False
        self.is_logged_in = any([self.kotak_logged_in, self.dhan_logged_in])
        # Reset market WS and REST poll so both can restart on next login
        self.market_ws_running = False
        self._market_rest_poll_running = False
        sws = getattr(self, "sws_market", None)
        if sws:
            try:
                sws.close_connection()
            except Exception:
                pass
            self.sws_market = None
        self.smart = None
        self.jwt_token = self.feed_token = self.client_code = None
        self._angel_sub_sessions = []
        self.log("🔴 Angel One logged out")
        self._refresh_broker_indicators()
        self._on_broker_logout()

    def _logout_kotak(self):
        self.kotak_logged_in = False
        self.is_logged_in = any([self.angel_logged_in, self.dhan_logged_in])
        self.kotak = None
        self._kotak_sub_sessions = []
        self.log("🔴 Kotak Neo logged out")
        self._refresh_broker_indicators()
        self._on_broker_logout()

    def _logout_dhan(self):
        self.dhan_logged_in = False
        self.is_logged_in = any([self.angel_logged_in, self.kotak_logged_in])
        self.dhan = None
        self.dhan_context = None
        self._dhan_sub_sessions = []
        self.log("🔴 Dhan HQ logged out")
        self._refresh_broker_indicators()
        self._on_broker_logout()

    def _on_broker_logout(self):
        """Clear OC and strike panel when all brokers are logged out."""
        if self.is_logged_in:
            return
        self.oc_data = []
        self.oc_ltps = {}
        self.state.oc_data = []
        self.state.oc_ltps = {}
        with self.lock:
            self.strike_state.clear()
        self.state.strike_rows.clear()
        self.ws.broadcast_sync({"type": "oc_clear"})
        self.ws.broadcast_sync({"type": "strike_panel_clear"})

    # ==========================================================
    # SUB-ACCOUNT LOGIN (accounts.json)
    # ==========================================================
    def _init_sub_account_lists(self):
        accounts = _load_accounts()

        self._angel_sub_sessions = []
        for acct in accounts["angel"][1:]:
            label = acct.get("label", "angel-sub")
            try:
                totp = pyotp.TOTP(acct["totp_secret"]).now()
                sc   = SmartConnect(api_key=acct["api_key"], timeout=30)
                data = sc.generateSession(acct["client_id"], acct["pin"], totp)
                if not data.get("status"):
                    raise Exception(data)
                self._angel_sub_sessions.append(sc)
                self.log(f"✅ Angel sub [{label}] logged in")
            except Exception as e:
                self.log(f"❌ Angel sub [{label}] login failed: {e}")

        self._kotak_sub_sessions = []
        for acct in accounts["kotak"][1:]:
            label = acct.get("label", "kotak-sub")
            try:
                from neo_api_client import NeoAPI
                neo = NeoAPI(consumer_key=acct["consumer_key"],
                             environment="prod",
                             access_token=None, neo_fin_key=None)
                kotak_totp = pyotp.TOTP(acct["totp_secret"]).now()
                login_resp = neo.totp_login(
                    mobile_number=str(acct["mobile_no"]),
                    ucc=str(acct["ucc"]), totp=kotak_totp)
                if isinstance(login_resp, dict):
                    err = login_resp.get("error") or login_resp.get("Error")
                    if err:
                        raise Exception(err)
                resp = neo.totp_validate(mpin=str(acct["mpin"]))
                ok = isinstance(resp, dict) and not (
                    resp.get("error") or resp.get("Error") or resp.get("fault"))
                if not ok:
                    raise Exception(f"validate rejected: {resp}")
                self._kotak_sub_sessions.append(neo)
                self.log(f"✅ Kotak sub [{label}] logged in")
            except Exception as e:
                self.log(f"❌ Kotak sub [{label}] login failed: {e}")

        self._dhan_sub_sessions = []
        for acct in accounts["dhan"][1:]:
            label = acct.get("label", "dhan-sub")
            try:
                from dhanhq import dhanhq as DhanHQ, DhanContext
                ctx  = DhanContext(client_id=acct["client_id"],
                                   access_token=acct["access_token"])
                dhan = DhanHQ(ctx)
                resp = dhan.get_fund_limits()
                if isinstance(resp, dict) and resp.get("status") == "failure":
                    raise Exception(resp.get("remarks") or "auth failed")
                self._dhan_sub_sessions.append(dhan)
                self.log(f"✅ Dhan sub [{label}] logged in")
            except Exception as e:
                self.log(f"❌ Dhan sub [{label}] login failed: {e}")

        # Broadcast updated broker indicators after all sub-accounts processed
        self._refresh_broker_indicators()

    # ==========================================================
    # LOAD INSTRUMENT MASTER
    # ==========================================================
    def load_master(self):
        import json
        base_dir     = os.path.dirname(os.path.abspath(__file__))
        cache_folder = os.path.join(base_dir, "data_cache")
        os.makedirs(cache_folder, exist_ok=True)
        today     = dt.datetime.now().strftime("%Y%m%d")
        file_name = os.path.join(cache_folder,
                                 f"instrument_master_{today}.json")
        if os.path.exists(file_name):
            with open(file_name) as f:
                self.instrument_master = json.load(f)
            print("Loaded Master from Cache:", file_name)
            self.state.status = "Master Loaded (Cached) ✅"
            self.state.master_loaded = True
            self.ws.broadcast_sync({"type": "status", "value": self.state.status})
            self.ws.broadcast_sync({"type": "master_status", "ok": True})
            self.update_expiry_list()
            self.update_gap_controls()
            if self.dhan_logged_in:
                self._load_dhan_master(cache_folder, today)
            self.start_market_ltp_stream()
            self.start_market_ltp_rest_poll()
            return
        print("Downloading Master File…")
        url = ("https://margincalculator.angelbroking.com/OpenAPI_File"
               "/files/OpenAPIScripMaster.json")
        r = requests.get(url)
        self.instrument_master = r.json()
        with open(file_name, "w") as f:
            json.dump(self.instrument_master, f)
        print("Master Downloaded & Saved:", file_name)
        self.state.status = "Master Loaded (Fresh) ✅"
        self.state.master_loaded = True
        self.ws.broadcast_sync({"type": "status", "value": self.state.status})
        self.ws.broadcast_sync({"type": "master_status", "ok": True})
        self.update_expiry_list()
        if self.dhan_logged_in:
            self._load_dhan_master(cache_folder, today)
        self.start_market_ltp_stream()
        self.start_market_ltp_rest_poll()

    def _load_dhan_master(self, cache_folder, today):
        file_name = os.path.join(cache_folder, f"dhan_scrip_master_{today}.csv")
        if not os.path.exists(file_name):
            try:
                self.log("🔄 Downloading Dhan scrip master…")
                r = requests.get(
                    "https://images.dhan.co/api-data/api-scrip-master.csv",
                    timeout=30)
                r.raise_for_status()
                with open(file_name, "w", encoding="utf-8", newline="") as f:
                    f.write(r.text)
                self.log(f"✅ Dhan scrip master saved ({file_name})")
            except Exception as e:
                self.log(f"⚠️  Dhan scrip master download failed: {e}")
                return
        else:
            self.log(f"ℹ️  Dhan scrip master cached ({file_name})")
        self._dhan_scrip_master_path = file_name

    def load_master_threaded(self):
        threading.Thread(target=self._load_master_safe,
                         daemon=True).start()

    def _load_kotak_scrip_master(self):
        if not self.kotak_logged_in:
            return
        if getattr(self, "_kotak_scrip_cache", None):
            return
        self._kotak_scrip_cache = {}
        import io as _io, requests as _req, pandas as _pd
        try:
            from neo_api_client.api.scrip_master_api import ScripMasterAPI as _SMA
            scrip_api = _SMA(self.kotak.api_client)
            for seg in ("nse_fo", "bse_fo", "mcx_fo"):
                try:
                    self.log(f"🔄 Kotak: fetching {seg} scrip master URL…")
                    url_result = scrip_api.scrip_master_init(exchange_segment=seg)
                    if isinstance(url_result, dict):
                        self.log(f"⚠️  Kotak scrip master {seg}: {url_result}")
                        continue
                    csv_url = str(url_result)
                    self.log(f"🔄 Kotak: downloading {seg} CSV…")
                    r = _req.get(csv_url, timeout=30)
                    r.raise_for_status()
                    df = _pd.read_csv(_io.StringIO(r.text))
                    df.columns = df.columns.str.strip()
                    cache = {}
                    sym_col = next((c for c in df.columns if c.strip() == "pSymbol"), None)
                    tok_col = next((c for c in df.columns if c.strip() == "pTrdSymbol"), None)
                    if sym_col and tok_col:
                        for sym, tok in zip(df[sym_col].astype(str), df[tok_col].astype(str)):
                            sym = sym.strip(); tok = tok.strip()
                            if sym and tok and tok != "nan":
                                cache[tok] = sym
                    self._kotak_scrip_cache[seg] = cache
                    self.log(f"📡 Kotak {seg} scrip master: {len(cache)} options cached")
                except Exception as e:
                    self.log(f"⚠️  Kotak scrip master {seg} failed: {e}")
        except Exception as e:
            self.log(f"⚠️  Kotak scrip master load failed: {e}")

    def _load_master_safe(self):
        self.ws.broadcast_sync({"type": "loading", "value": True})
        try:
            self.state.status = "Loading instrument master…"
            self.ws.broadcast_sync({"type": "status", "value": self.state.status})
            self.load_master()
            if self.kotak_logged_in:
                threading.Thread(
                    target=self._load_kotak_scrip_master,
                    daemon=True, name="kotak-scrip-preload").start()
        finally:
            self.ws.broadcast_sync({"type": "loading", "value": False})

    # ==========================================================
    # MARKET LTP STREAM
    # ==========================================================
    def start_market_ltp_stream(self):
        if self.market_ws_running:
            return
        if not self.angel_logged_in:
            return
        self.market_ws_running = True
        market_tokens = self.get_market_tokens()
        if not market_tokens:
            return
        self.market_token_map = market_tokens
        self.sws_market = SmartWebSocketV2(
            self.jwt_token, config.API_KEY,
            self.client_code, self.feed_token)
        exch_map   = {"NSE": 1, "BSE": 3, "MCX": 5}
        token_list = [{
            "exchangeType": exch_map.get(d["exchange"], 1),
            "tokens": [d["token"]]
        } for d in market_tokens.values()]
        print("Subscribing Market Tokens:", token_list)

        def on_open(ws):
            print("Market WebSocket Connected ✅")
            self.sws_market.subscribe("marketwatch", 3, token_list)

        def on_data(ws, msg):
            try:
                token = msg.get("token") or msg.get("symbolToken")
                raw   = msg.get("last_traded_price") or msg.get("ltp")
                if raw is None:
                    return
                ltp = float(raw) / 100

                prev_raw = msg.get("closed_price")
                chg = pct = 0.0
                if prev_raw:
                    prev = float(prev_raw) / 100
                    chg  = ltp - prev
                    pct  = (chg / prev * 100) if prev else 0

                for name, d in self.market_token_map.items():
                    if str(d["token"]) == str(token):
                        self._spot_ltp_cache[name] = ltp   # cache for pinbar retest
                        # Update state
                        self.state.market_ltps[name] = {
                            "ltp": ltp, "chg": round(chg, 2), "pct": round(pct, 2)
                        }
                        # Also update mock label for compat
                        lbl = self.market_ltp_labels.get(name)
                        if lbl:
                            lbl.config(text=f"{ltp:.2f}")
                        # Broadcast to web clients
                        self.ws.broadcast_sync({
                            "type": "market_ltp",
                            "sym":  name,
                            "ltp":  ltp,
                            "chg":  round(chg, 2),
                            "pct":  round(pct, 2),
                        })
                        if (not self.oc_data
                                and name.upper() == self.index_var.get().upper()):
                            threading.Thread(
                                target=self.refresh_option_chain,
                                daemon=True, name="oc-refresh-on-ltp"
                            ).start()
                        break
            except Exception as e:
                print("Market LTP error:", e)

        def on_error(ws, err):
            print("Market WebSocket Error:", err)

        def on_close(ws):
            self.market_ws_running = False
            print("Market WebSocket Closed — reconnecting in 5s…")
            if not getattr(self, '_market_ws_reconnecting', False):
                self._market_ws_reconnecting = True
                def _retry():
                    time.sleep(5)
                    self._market_ws_reconnecting = False
                    self.start_market_ltp_stream()
                threading.Thread(target=_retry, daemon=True).start()

        self.sws_market.on_open  = on_open
        self.sws_market.on_data  = on_data
        self.sws_market.on_error = on_error
        self.sws_market.on_close = on_close
        threading.Thread(target=self.sws_market.connect,
                         daemon=True).start()

    def start_market_ltp_rest_poll(self):
        """
        REST-based polling fallback for market LTPs (NIFTY/BANKNIFTY/SENSEX/CRUDEOIL).
        Runs every 4 seconds while Angel is logged in.  This provides immediate data
        on login / re-login and fills gaps when the WebSocket drops.
        """
        if getattr(self, "_market_rest_poll_running", False):
            return
        self._market_rest_poll_running = True

        def _poll():
            import time as _t
            while self.angel_logged_in and self.smart and self.instrument_master:
                try:
                    tokens = self.get_market_tokens()
                    if tokens:
                        exch_tokens: dict[str, list] = {}
                        tok_to_name: dict[str, str] = {}
                        for name, d in tokens.items():
                            exch = d["exchange"]
                            exch_tokens.setdefault(exch, []).append(d["token"])
                            tok_to_name[str(d["token"])] = name
                        for exch, tok_list in exch_tokens.items():
                            try:
                                resp = self.smart.getMarketData("LTP", {exch: tok_list})
                                if resp and resp.get("status"):
                                    for item in resp.get("data", {}).get("fetched", []):
                                        sym_tok = str(item.get("symbolToken") or item.get("token") or "")
                                        ltp_raw = item.get("ltp") or item.get("last_traded_price")
                                        if not ltp_raw or not sym_tok:
                                            continue
                                        ltp = float(ltp_raw)
                                        if ltp <= 0:
                                            continue
                                        name = tok_to_name.get(sym_tok)
                                        if not name:
                                            continue
                                        prev = self.state.market_ltps.get(name, {})
                                        prev_ltp = prev.get("ltp", ltp)
                                        chg = round(ltp - prev_ltp, 2)
                                        pct = round((chg / prev_ltp * 100) if prev_ltp else 0, 2)
                                        self.state.market_ltps[name] = {
                                            "ltp": ltp, "chg": chg, "pct": pct
                                        }
                                        lbl = self.market_ltp_labels.get(name)
                                        if lbl:
                                            lbl.config(text=f"{ltp:.2f}")
                                        self.ws.broadcast_sync({
                                            "type": "market_ltp",
                                            "sym":  name,
                                            "ltp":  ltp,
                                            "chg":  chg,
                                            "pct":  pct,
                                        })
                                        if (not self.oc_data
                                                and name.upper() == self.index_var.get().upper()):
                                            threading.Thread(
                                                target=self.refresh_option_chain,
                                                daemon=True, name="oc-refresh-rest").start()
                            except Exception:
                                pass
                except Exception as _e:
                    print(f"[market-poll] error: {_e}")
                _t.sleep(4)
            self._market_rest_poll_running = False

        threading.Thread(target=_poll, daemon=True, name="market-ltp-rest-poll").start()
        self.log("📊 Market LTP REST poll started")
