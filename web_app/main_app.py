"""
web_app/main_app.py — FastAPI application for Charticks Live Trading Bot.

Design rule: endpoints never write to bot.state directly.
All mutations go through bot.do_*() wrapper methods which own state transitions.
"""

import asyncio
import threading
import os
from typing import Optional, Dict

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, UploadFile, File, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

from web_app.ws_manager import manager
from web_app.bot_core import WebBotApp, _safe_pos
from web_app.web_auth import (
    verify_password,
    create_session_token, verify_session_token,
    get_or_create_session_id, invalidate_token,
    is_user_active, mark_user_active, mark_user_inactive,
    COOKIE_NAME,
)

# ── App ───────────────────────────────────────────────────────────────────────
app = FastAPI(title="Charticks Live Bot")

# session_id → WebBotApp
session_bots: Dict[str, WebBotApp] = {}

# ── Static files ──────────────────────────────────────────────────────────────
_static_dir = os.path.join(os.path.dirname(__file__), "static")
if os.path.isdir(_static_dir):
    app.mount("/static", StaticFiles(directory=_static_dir), name="static")


# ── Startup ───────────────────────────────────────────────────────────────────
@app.on_event("startup")
async def startup():
    manager._loop = asyncio.get_event_loop()
    print("[startup] Charticks Live Bot ready")


# ── Session helpers ───────────────────────────────────────────────────────────

def _get_session_bot(request: Request) -> WebBotApp:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    username = verify_session_token(token)
    if not username:
        raise HTTPException(status_code=401, detail="Session expired")
    sid = get_or_create_session_id(token)
    if sid not in session_bots:
        session_bots[sid] = WebBotApp(session_id=sid)
    return session_bots[sid]


def _get_session_id(request: Request) -> Optional[str]:
    token = request.cookies.get(COOKIE_NAME)
    if not token or not verify_session_token(token):
        return None
    return get_or_create_session_id(token)


# ── Pages ─────────────────────────────────────────────────────────────────────

@app.get("/login")
async def login_page():
    path = os.path.join(_static_dir, "login.html")
    if os.path.exists(path):
        return FileResponse(path)
    return JSONResponse({"error": "login.html not found"}, status_code=404)


@app.get("/")
async def index(request: Request):
    token = request.cookies.get(COOKIE_NAME)
    if not token or not verify_session_token(token):
        return RedirectResponse("/login")
    path = os.path.join(_static_dir, "index.html")
    if os.path.exists(path):
        return FileResponse(path)
    return JSONResponse({"message": "Charticks Live Bot API"})


# ── Web-app auth ──────────────────────────────────────────────────────────────

class WebLoginRequest(BaseModel):
    username: str
    password: str


@app.post("/api/web_login")
async def api_web_login(req: WebLoginRequest):
    if not verify_password(req.username, req.password):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    if is_user_active(req.username):
        raise HTTPException(status_code=409, detail="User already logged in")
    token = create_session_token(req.username)
    sid   = get_or_create_session_id(token)
    if sid not in session_bots:
        session_bots[sid] = WebBotApp(session_id=sid)
    mark_user_active(req.username)
    resp = JSONResponse({"ok": True})
    resp.set_cookie(key=COOKIE_NAME, value=token, httponly=True, samesite="lax")
    return resp


@app.post("/api/web_logout")
async def api_web_logout(request: Request):
    token = request.cookies.get(COOKIE_NAME)
    if token:
        username = verify_session_token(token)
        if username:
            mark_user_inactive(username)
        invalidate_token(token)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE_NAME)
    return resp


# ── WebSocket ─────────────────────────────────────────────────────────────────

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    token = websocket.cookies.get(COOKIE_NAME)
    if not token or not verify_session_token(token):
        await websocket.close(code=4001)
        return

    sid = get_or_create_session_id(token)
    if sid not in session_bots:
        session_bots[sid] = WebBotApp(session_id=sid)
    bot = session_bots[sid]

    await manager.connect(websocket, sid)
    try:
        await websocket.send_json({"type": "full_state", "state": bot._state_snapshot()})
        while True:
            try:
                # 30 s idle timeout — server sends a ping to keep the connection
                # alive through proxies and load-balancers that drop idle sockets.
                data = await asyncio.wait_for(websocket.receive_json(), timeout=30.0)
                _handle_ws_command(data, bot)
            except asyncio.TimeoutError:
                await websocket.send_json({"type": "ping"})
            except (ValueError, KeyError):
                pass  # ignore malformed / non-JSON messages
    except WebSocketDisconnect:
        manager.disconnect(websocket, sid)
    except Exception as e:
        print(f"[WS] error: {e}")
        manager.disconnect(websocket, sid)


def _handle_ws_command(data: dict, bot: WebBotApp):
    cmd = data.get("cmd")
    if cmd == "ping":
        bot.ws.broadcast_sync({"type": "pong"})
    elif cmd == "get_state":
        bot.ws.broadcast_sync({"type": "full_state", "state": bot._state_snapshot()})


# ── Pydantic models ───────────────────────────────────────────────────────────

class LoginRequest(BaseModel):
    broker: str
    credentials: dict

class LogoutRequest(BaseModel):
    broker: str

class StartBotRequest(BaseModel):
    index: Optional[str]              = None
    expiry: Optional[str]             = None
    spot_time: Optional[str]          = None
    entry_price: Optional[str]        = None
    tolerance: Optional[str]          = None
    sl_points: Optional[str]          = None
    target_points: Optional[str]      = None
    lots: Optional[int]               = None
    trade_mode: Optional[str]         = None
    entry_mode: Optional[str]         = None
    trade_exec_mode: Optional[str]    = None
    live_interval: Optional[str]      = None
    spot_detect_mode: Optional[str]   = None
    ema_fast: Optional[int]           = None
    ema_slow: Optional[int]           = None
    spot_candle_tf: Optional[str]     = None
    pdh_pdl_target: Optional[str]     = None
    pdh_value: Optional[float]        = None
    pdl_value: Optional[float]        = None
    data_feed_broker: Optional[str]   = None
    enable_tsl: Optional[bool]        = None
    tsl_step: Optional[float]         = None
    gexp_override: Optional[bool]     = None
    gexp_method: Optional[str]        = None
    gexp_sl_pct: Optional[float]      = None
    gexp_rr: Optional[float]          = None
    gexp_tsl_step: Optional[float]    = None
    strike_mode: Optional[str]        = None
    custom_range_from: Optional[int]  = None
    custom_range_to: Optional[int]    = None
    custom_range_ce: Optional[bool]   = None
    custom_range_pe: Optional[bool]   = None
    angel_enabled: Optional[bool]     = None
    kotak_enabled: Optional[bool]     = None
    dhan_enabled: Optional[bool]      = None
    directional_vars: Optional[dict]  = None
    legacy_gap_vars: Optional[dict]   = None

class ConnectFeedRequest(BaseModel):
    broker: str

class OcSelectRequest(BaseModel):
    token: str
    strike: int
    opt_type: str
    symbol: str

class AddStrikeRequest(BaseModel):
    token: Optional[str]    = None
    strike: Optional[int]   = None
    opt_type: Optional[str] = None
    symbol: Optional[str]   = None
    side: Optional[str]     = "BUY"

class ManualTradeRequest(BaseModel):
    token: Optional[str]         = None
    opt_type: Optional[str]      = None
    strike: Optional[int]        = None
    side: Optional[str]          = "BUY"
    lots: Optional[int]          = 1
    order_type: Optional[str]    = "MARKET"
    limit_price: Optional[float] = 0.0
    sl_pts: Optional[float]      = 50.0
    tgt_pts: Optional[float]     = 100.0
    current_ltp: Optional[float] = 0.0

class StrategyRequest(BaseModel):
    label: Optional[str]          = "strategy"
    entry_mode: Optional[str]     = "PRICE_BAND"
    entry_price: Optional[str]    = ""
    tolerance: Optional[str]      = ""
    sl_points: Optional[str]      = ""
    target_points: Optional[str]  = ""
    enable_tsl: Optional[bool]    = False
    tsl_step: Optional[float]     = 10.0
    gexp_override: Optional[bool] = False
    gexp_method: Optional[str]    = "approach1"
    gexp_sl_pct: Optional[float]  = 30.0
    gexp_rr: Optional[float]      = 3.0
    gexp_tsl_step: Optional[float]= 20.0

class RunStrategyRequest(BaseModel):
    strategy: str
    lots: int           = 1
    sl_pts: float       = 50.0
    tgt_pts: float      = 100.0

class AddAccountRequest(BaseModel):
    broker: str
    label: str
    credentials: dict

class OutputFolderRequest(BaseModel):
    folder: str

class RuleConditionRequest(BaseModel):
    conditions: list
    logic: Optional[str] = "AND"

class SetIndexRequest(BaseModel):
    index: str

class SetExpiryRequest(BaseModel):
    expiry: str

class LotsRequest(BaseModel):
    token: str
    lots: int

class UpdateSlTgtRequest(BaseModel):
    token: str
    sl:   float
    tgt:  float


# ═════════════════════════════════════════════════════════════════════════════
# REST API  — all endpoints delegate to bot.do_*() wrappers
# ═════════════════════════════════════════════════════════════════════════════

# ── Login / Logout ────────────────────────────────────────────────────────

@app.post("/api/login")
async def api_login(req: LoginRequest, request: Request):
    bot = _get_session_bot(request)
    bot.do_login(req.broker.lower(), req.credentials)
    return {"ok": True, "message": f"Login initiated for {req.broker}"}


@app.post("/api/logout")
async def api_logout(req: LogoutRequest, request: Request):
    bot = _get_session_bot(request)
    bot.do_logout(req.broker.lower())
    return {"ok": True}


# ── Instrument master ─────────────────────────────────────────────────────

@app.post("/api/load_master")
async def api_load_master(request: Request):
    bot = _get_session_bot(request)
    bot.do_load_master()
    return {"ok": True, "message": "Loading instrument master..."}


# ── Full state ────────────────────────────────────────────────────────────

@app.get("/api/state")
async def api_state(request: Request):
    bot = _get_session_bot(request)
    return bot._state_snapshot()


# ── Option chain ──────────────────────────────────────────────────────────

@app.post("/api/option_chain/refresh")
async def api_oc_refresh(request: Request):
    bot = _get_session_bot(request)
    bot.do_refresh_oc()
    return {"ok": True}


@app.post("/api/option_chain/select")
async def api_oc_select(req: OcSelectRequest, request: Request):
    bot = _get_session_bot(request)
    bot.do_oc_select(req.token, req.strike, req.opt_type, req.symbol)
    return {"ok": True}


@app.post("/api/option_chain/add_strike")
async def api_add_strike(request: Request, req: Optional[AddStrikeRequest] = None):
    bot = _get_session_bot(request)
    if req:
        bot.do_add_strike(req.token, req.opt_type, req.strike, req.side or "BUY")
    else:
        bot.do_add_strike(None, None, None)
    return {"ok": True}


# ── Bot lifecycle ─────────────────────────────────────────────────────────

@app.post("/api/bot/start")
async def api_start_bot(req: StartBotRequest, request: Request):
    bot = _get_session_bot(request)
    bot.do_start_bot(req.dict(exclude_none=True))
    return {"ok": True, "message": "Bot starting..."}


@app.post("/api/bot/stop")
async def api_stop_bot(request: Request):
    bot = _get_session_bot(request)
    bot.do_stop_bot()
    return {"ok": True}


@app.post("/api/bot/connect_feed")
async def api_connect_feed(req: ConnectFeedRequest, request: Request):
    bot = _get_session_bot(request)
    bot.do_connect_feed(req.broker)
    return {"ok": True}


@app.post("/api/bot/disconnect_feed")
async def api_disconnect_feed(request: Request):
    bot = _get_session_bot(request)
    bot.do_disconnect_feed()
    return {"ok": True}


# ── Manual trades ─────────────────────────────────────────────────────────

@app.post("/api/trade/place_manual")
async def api_place_manual(req: ManualTradeRequest, request: Request):
    bot = _get_session_bot(request)
    bot.do_place_manual_trade(
        token       = req.token,
        opt_type    = req.opt_type,
        strike      = req.strike,
        side        = req.side,
        lots        = req.lots,
        order_type  = req.order_type,
        limit_price = req.limit_price,
        sl_pts      = req.sl_pts,
        tgt_pts     = req.tgt_pts,
        current_ltp = req.current_ltp or 0.0,
    )
    return {"ok": True}


@app.post("/api/trade/close/{token}")
async def api_close_trade(token: str, request: Request, ltp: Optional[float] = None):
    bot = _get_session_bot(request)
    bot.do_close_trade(token, ltp)
    return {"ok": True}


@app.post("/api/trade/add_lots")
async def api_add_lots(req: LotsRequest, request: Request):
    bot = _get_session_bot(request)
    bot.do_add_lots(req.token, req.lots)
    return {"ok": True}


@app.post("/api/trade/remove_lots")
async def api_remove_lots(req: LotsRequest, request: Request):
    bot = _get_session_bot(request)
    try:
        bot.do_remove_lots(req.token, req.lots)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True}


@app.post("/api/trade/update_sl_tgt")
async def api_update_sl_tgt(req: UpdateSlTgtRequest, request: Request):
    bot = _get_session_bot(request)
    try:
        bot.do_update_sl_tgt(req.token, req.sl, req.tgt)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True}


@app.get("/api/trades")
async def api_get_trades(request: Request):
    bot = _get_session_bot(request)
    return {
        "running":   {t: _safe_pos(p) for t, p in bot.running_positions.items()},
        "completed": bot.completed_trades[-50:],
        "pnl":       bot.cumulative_pnl,
    }


# ── Strike management ─────────────────────────────────────────────────────

@app.post("/api/strikes/remove/{token}")
async def api_remove_strike(token: str, request: Request):
    bot = _get_session_bot(request)
    bot.remove_strike(token)
    return {"ok": True}


@app.post("/api/strikes/clear")
async def api_clear_strikes(request: Request):
    bot = _get_session_bot(request)
    bot.clear_strike_panel()
    return {"ok": True}


# ── Strategies ────────────────────────────────────────────────────────────

@app.post("/api/strategy/save")
async def api_save_strategy(req: StrategyRequest, request: Request):
    bot = _get_session_bot(request)
    bot.do_save_strategy(req.dict())
    return {"ok": True, "count": len(bot.state.strategies)}


@app.delete("/api/strategy/{idx}")
async def api_delete_strategy(idx: int, request: Request):
    bot = _get_session_bot(request)
    if not bot.do_delete_strategy(idx):
        raise HTTPException(status_code=404, detail="Strategy index out of range")
    return {"ok": True}


@app.post("/api/strategy/run")
async def api_run_strategy(req: RunStrategyRequest, request: Request):
    bot = _get_session_bot(request)
    bot.do_run_strategy(req.strategy, req.lots, req.sl_pts, req.tgt_pts)
    return {"ok": True}


# ── Sub-accounts ──────────────────────────────────────────────────────────

@app.post("/api/accounts/add")
async def api_add_account(req: AddAccountRequest, request: Request):
    bot    = _get_session_bot(request)
    broker = req.broker.lower()
    creds  = dict(req.credentials, label=req.label)

    def _do_add():
        ok, msg, session = False, "", None
        try:
            if broker == "angel":
                import pyotp
                from SmartApi import SmartConnect
                totp = pyotp.TOTP(creds["totp_secret"]).now()
                sc   = SmartConnect(api_key=creds["api_key"], timeout=30)
                data = sc.generateSession(creds["client_id"], creds["pin"], totp)
                if not data.get("status"):
                    raise Exception("Angel login failed")
                session, ok = sc, True
            elif broker == "kotak":
                import pyotp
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
                session = neo if ok else None
                if not ok: msg = str(resp)
            elif broker == "dhan":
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
            if broker == "angel":   bot._angel_sub_sessions.append(session)
            elif broker == "kotak": bot._kotak_sub_sessions.append(session)
            elif broker == "dhan":  bot._dhan_sub_sessions.append(session)
            from app.login import _load_accounts, _save_accounts
            all_accts = _load_accounts()
            all_accts.setdefault(broker, []).append(creds)
            _save_accounts(all_accts)
            bot.log(f"Sub-account [{req.label}] added ({broker})")
            bot._refresh_broker_indicators()
        else:
            bot.log(f"Sub-account [{req.label}] failed: {msg}")

    threading.Thread(target=_do_add, daemon=True).start()
    return {"ok": True, "message": "Adding sub-account..."}


# ── Logs ──────────────────────────────────────────────────────────────────

@app.get("/api/logs")
async def api_logs(request: Request):
    bot = _get_session_bot(request)
    return {"logs": bot.state._log_pending[-200:]}


# ── Config ────────────────────────────────────────────────────────────────

@app.post("/api/config/output_folder")
async def api_set_output_folder(req: OutputFolderRequest, request: Request):
    bot = _get_session_bot(request)
    bot.do_set_output_folder(req.folder)
    return {"ok": True}


@app.post("/api/config/rules")
async def api_set_rules(req: RuleConditionRequest, request: Request):
    bot = _get_session_bot(request)
    bot.do_set_rules(req.conditions, req.logic)
    return {"ok": True, "count": len(req.conditions)}


# ── Index / Expiry ────────────────────────────────────────────────────────

@app.post("/api/set_index")
async def api_set_index(req: SetIndexRequest, request: Request):
    bot = _get_session_bot(request)
    if not bot.instrument_master:
        raise HTTPException(status_code=400, detail="Load instrument master first")
    bot.do_set_index(req.index)
    return {"ok": True, "index": bot.state.index}


@app.post("/api/set_expiry")
async def api_set_expiry(req: SetExpiryRequest, request: Request):
    bot = _get_session_bot(request)
    bot.do_set_expiry(req.expiry)
    return {"ok": True, "expiry": bot.state.expiry}
