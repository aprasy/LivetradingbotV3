import threading
import time
import datetime as dt

from SmartApi.smartWebSocketV2 import SmartWebSocketV2


class OptionChainEngine:
    """
    Single WebSocket connection for ALL subscribed tokens.
    Maintains tick_store in memory — no REST calls after startup.
    Automatically reconnects and restores subscription.

    tick_store[token] = {
        "ltp"       : float,
        "volume"    : int,      # cumulative contracts today
        "timestamp" : datetime,
    }
    """

    def __init__(self, jwt_token, api_key, client_code, feed_token):
        self.jwt_token   = jwt_token
        self.api_key     = api_key
        self.client_code = client_code
        self.feed_token  = feed_token

        self.tick_store     = {}          # {token: {ltp, volume, timestamp}}
        self.lock           = threading.Lock()
        self.sws            = None
        self.connected      = False
        self.running        = False
        self._token_list    = []          # [{exchangeType, tokens:[...]}]
        self._reconnect_lock = threading.Lock()   # prevents concurrent reconnects
        self.last_tick_time = time.time()

        # Callbacks registered by CandleEngine
        self.on_tick_cb   = None        # called on every tick

    # ----------------------------------------------------------
    def subscribe(self, token_list):
        """
        token_list: [{exchangeType: int, tokens: [str, ...]}, ...]
        Call once after login. Engine handles all reconnects internally.
        """
        self._token_list = token_list
        self._connect()

    def _connect(self):
        # Non-blocking acquire: if another thread is already reconnecting, skip.
        if not self._reconnect_lock.acquire(blocking=False):
            return
        try:
            if self.sws:
                try:
                    self.sws.close_connection()
                except Exception:
                    pass
            self.sws = None

            self.sws = SmartWebSocketV2(
                self.jwt_token,
                self.api_key,
                self.client_code,
                self.feed_token
            )

            def on_open(ws):
                print("OptionChainEngine WebSocket Connected ✅")
                self.connected      = True
                self.last_tick_time = time.time()
                # Subscribe ALL tokens in one call
                self.sws.subscribe("optionchain", 3, self._token_list)

            def on_data(ws, msg):
                self._on_data(msg)

            def on_close(ws):
                self.connected = False
                if self.running:
                    print("OptionChainEngine WebSocket Closed — will reconnect in 5 s")
                    time.sleep(5)
                    self._connect()
                else:
                    print("OptionChainEngine WebSocket Closed (stopped — no reconnect)")

            def on_error(ws, err):
                print("OptionChainEngine WebSocket Error:", err)
                err_str = str(err).lower()
                if "max retry" in err_str or "connection closed" in err_str:
                    # SmartWebSocketV2 exhausted its own retries.
                    # Set running=False so on_close won't also schedule a reconnect,
                    # then schedule a fresh _connect() in 10 s.
                    self.running = False
                    threading.Timer(10, self._connect).start()

            self.sws.on_open  = on_open
            self.sws.on_data  = on_data
            self.sws.on_close = on_close
            self.sws.on_error = on_error

            self.running = True
            threading.Thread(target=self.sws.connect, daemon=True).start()

        finally:
            self._reconnect_lock.release()

    def _on_data(self, msg):
        """Process every incoming tick — store in tick_store."""
        try:
            self.last_tick_time = time.time()

            token = msg.get("token") or msg.get("symbolToken")
            if not token:
                return

            # LTP — explicit None check (Angel sends 0 on first ticks)
            raw_ltp = msg.get("last_traded_price")
            if raw_ltp is None:
                raw_ltp = msg.get("ltp")
            if raw_ltp is None:
                return
            try:
                ltp = float(raw_ltp) / 100
            except (TypeError, ValueError):
                return

            # Cumulative volume (contracts)
            raw_vol = msg.get("volume_trade_for_the_day") \
                   or msg.get("total_traded_volume") \
                   or msg.get("volume")
            try:
                cum_vol = int(float(raw_vol)) if raw_vol is not None else None
            except (TypeError, ValueError):
                cum_vol = None

            now = dt.datetime.now()

            with self.lock:
                self.tick_store[token] = {
                    "ltp"       : ltp,
                    "volume"    : cum_vol,
                    "timestamp" : now,
                }

            # Fire callback to CandleEngine (non-blocking)
            if self.on_tick_cb:
                self.on_tick_cb(token, ltp, cum_vol, now)

            # REAL-TIME ENTRY CALL
            if hasattr(self, "app_ref"):
                self.app_ref.process_tick_entry(token, ltp)

        except Exception as e:
            print("OptionChainEngine tick error:", e)

    def get_ltp(self, token):
        with self.lock:
            entry = self.tick_store.get(token)
            return entry["ltp"] if entry else None

    def get_tick(self, token):
        with self.lock:
            return self.tick_store.get(token, {}).copy()

    def stop(self):
        self.running = False
        try:
            if self.sws:
                self.sws.close_connection()
        except Exception:
            pass
