"""FastAPI Server for Standalone Bot #4: 12H Volatility Compression Squeeze Breakout (27 Coins).
Port: 8003 (proxied via Nginx :84 & /api/squeeze/). Strictly isolated from bot-xrp, bot-sol, bot-link!
"""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
import os
from typing import Optional
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

load_dotenv()

from database import Base, engine, get_db
from engine.strategy_squeeze_12h import EXCLUDED_LIVE_COINS, SCAN_30_COINS, TRADABLE_27_COINS
from engine.trader import ensure_squeeze_schema_migrations, get_effective_wave_risk
from models import SqueezeLog, SqueezeSettings, SqueezeTrade, SqueezeWave

Base.metadata.create_all(bind=engine)
ensure_squeeze_schema_migrations(engine)

from ws_loop import mirror_trader, squeeze_12h_loop, trader_instance


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(squeeze_12h_loop())
    yield
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    await trader_instance.exchange.close()
    await mirror_trader.exchange.close()


app = FastAPI(title="Bot #4 — 12H Volatility Squeeze (27 Coins)", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


class SettingsUpdate(BaseModel):
    execution_mode: Optional[str] = None
    allocation_pct: Optional[float] = None
    wave_risk_pct: Optional[float] = None
    max_coin_risk_pct: Optional[float] = None
    short_wave_risk_pct: Optional[float] = None
    short_max_coin_risk_pct: Optional[float] = None
    sl_pct: Optional[float] = None
    tp_pct: Optional[float] = None
    min_breadth: Optional[int] = None
    max_open_waves: Optional[int] = None
    is_active: Optional[bool] = None
    account2_enabled: Optional[bool] = None


@app.get("/")
async def serve_dashboard():
    idx = os.path.join(STATIC_DIR, "index.html")
    if os.path.exists(idx):
        return FileResponse(idx)
    return {"service": "bot-squeeze", "status": "ok"}


@app.get("/api/health")
async def health():
    return {
        "status": "ok",
        "bot": "bot-squeeze-12h",
        "scan_coins": len(SCAN_30_COINS),
        "tradable_coins": len(TRADABLE_27_COINS),
        "excluded_coins": sorted(EXCLUDED_LIVE_COINS),
        "nick1_keys": trader_instance.exchange.has_credentials,
        "nick2_keys": mirror_trader.exchange.has_credentials,
        "nick1_hedge_mode": trader_instance.exchange.is_hedge_mode,
        "nick2_hedge_mode": mirror_trader.exchange.is_hedge_mode,
    }


@app.get("/api/status")
async def get_status(db: Session = Depends(get_db)):
    s = db.query(SqueezeSettings).first()
    if not s:
        trader_instance._ensure_default_settings()
        s = db.query(SqueezeSettings).first()

    bal1 = {"total": 0.0, "free": 0.0, "positions": {}}
    bal2 = {"total": 0.0, "free": 0.0, "positions": {}, "enabled": bool(s.account2_enabled), "has_keys": mirror_trader.exchange.has_credentials}

    if trader_instance.exchange.has_credentials:
        try:
            t1, f1 = await asyncio.wait_for(
                trader_instance.exchange.get_balance_details("USDT", allow_reset=False), timeout=8.0
            )
            p1 = await asyncio.wait_for(
                trader_instance.exchange.get_all_tradable_positions(allow_reset=False), timeout=8.0
            )
            bal1 = {"total": round(t1, 2), "free": round(f1, 2), "positions": p1}
        except Exception as e:
            bal1["error"] = str(e)

    if mirror_trader.exchange.has_credentials:
        try:
            t2, f2 = await asyncio.wait_for(
                mirror_trader.exchange.get_balance_details("USDT", allow_reset=False), timeout=8.0
            )
            p2 = await asyncio.wait_for(
                mirror_trader.exchange.get_all_tradable_positions(allow_reset=False), timeout=8.0
            )
            bal2.update({"total": round(t2, 2), "free": round(f2, 2), "positions": p2})
        except Exception as e:
            bal2["error"] = str(e)

    open_trades = db.query(SqueezeTrade).filter(SqueezeTrade.status == "OPEN").order_by(SqueezeTrade.id.desc()).all()
    closed_trades = db.query(SqueezeTrade).filter(SqueezeTrade.status == "CLOSED").order_by(SqueezeTrade.id.desc()).limit(50).all()
    recent_waves = db.query(SqueezeWave).order_by(SqueezeWave.id.desc()).limit(20).all()
    recent_logs = db.query(SqueezeLog).order_by(SqueezeLog.id.desc()).limit(60).all()

    def ser_trade(t: SqueezeTrade):
        return {
            "id": t.id,
            "account_id": t.account_id,
            "mode": t.mode,
            "wave_candle_ms": t.wave_candle_ms,
            "symbol": t.symbol,
            "side": t.side,
            "entry_time": t.entry_time.isoformat() if t.entry_time else None,
            "exit_time": t.exit_time.isoformat() if t.exit_time else None,
            "entry_price": t.entry_price,
            "exit_price": t.exit_price,
            "size": t.size,
            "notional_usd": round(t.notional_usd or 0.0, 2),
            "leverage": t.leverage,
            "risk_pct_used": t.risk_pct_used,
            "stop_loss": t.stop_loss,
            "take_profit": t.take_profit,
            "status": t.status,
            "exit_reason": t.exit_reason,
            "pnl": round(t.pnl or 0.0, 2),
            "fees_and_funding": round(t.fees_and_funding or 0.0, 2),
            "r_multiple": t.r_multiple,
            "signal_vrat": t.signal_vrat,
            "signal_tbr": t.signal_tbr,
            "signal_breadth": t.signal_breadth,
            "tp_type": t.tp_type,
        }

    long_w, long_c = get_effective_wave_risk(s, "LONG")
    short_w, short_c = get_effective_wave_risk(s, "SHORT")

    return {
        "settings": {
            "execution_mode": s.execution_mode,
            "allocation_pct": s.allocation_pct,
            "wave_risk_pct": long_w,
            "max_coin_risk_pct": long_c,
            "short_wave_risk_pct": short_w,
            "short_max_coin_risk_pct": short_c,
            "sl_pct": s.sl_pct,
            "tp_pct": s.tp_pct,
            "min_breadth": s.min_breadth,
            "max_open_waves": s.max_open_waves,
            "paper_balance_usd": round(s.paper_balance_usd or 0.0, 2),
            "is_active": bool(s.is_active),
            "account2_enabled": bool(s.account2_enabled),
        },
        "universe": {
            "scan_count": len(SCAN_30_COINS),
            "tradable_count": len(TRADABLE_27_COINS),
            "excluded": sorted(EXCLUDED_LIVE_COINS),
        },
        "nick1": bal1,
        "nick2": bal2,
        "radar": trader_instance.last_scan_snapshot,
        "open_trades": [ser_trade(t) for t in open_trades],
        "closed_trades": [ser_trade(t) for t in closed_trades],
        "waves": [
            {
                "id": w.id,
                "candle_open_ms": w.candle_open_ms,
                "side": w.side,
                "raw_breadth": w.raw_breadth,
                "tbr_passed_count": w.tbr_passed_count,
                "raw_symbols": w.raw_symbols,
                "entered_symbols": w.entered_symbols,
                "created_at": w.created_at.isoformat() if w.created_at else None,
            }
            for w in recent_waves
        ],
        "logs": [
            {"id": l.id, "timestamp": l.timestamp.isoformat() if l.timestamp else None, "level": l.level, "message": l.message}
            for l in recent_logs
        ],
    }


@app.post("/api/settings")
async def update_settings(payload: SettingsUpdate, db: Session = Depends(get_db)):
    s = db.query(SqueezeSettings).first()
    if not s:
        trader_instance._ensure_default_settings()
        s = db.query(SqueezeSettings).first()

    if payload.execution_mode is not None:
        m = payload.execution_mode.upper().strip()
        if m not in ("LIVE", "PAPER"):
            raise HTTPException(400, "execution_mode must be LIVE or PAPER")
        s.execution_mode = m
    if payload.allocation_pct is not None:
        s.allocation_pct = max(5.0, min(100.0, float(payload.allocation_pct)))
    if payload.wave_risk_pct is not None:
        s.wave_risk_pct = round(max(0.2, min(6.0, float(payload.wave_risk_pct))), 2)
    if payload.max_coin_risk_pct is not None:
        s.max_coin_risk_pct = round(max(0.1, min(3.0, float(payload.max_coin_risk_pct))), 2)
    if payload.short_wave_risk_pct is not None:
        s.short_wave_risk_pct = round(max(0.2, min(6.0, float(payload.short_wave_risk_pct))), 2)
    if payload.short_max_coin_risk_pct is not None:
        s.short_max_coin_risk_pct = round(max(0.1, min(3.0, float(payload.short_max_coin_risk_pct))), 2)
    if payload.sl_pct is not None:
        s.sl_pct = max(0.5, min(5.0, float(payload.sl_pct)))
    if payload.tp_pct is not None:
        s.tp_pct = max(5.0, min(60.0, float(payload.tp_pct)))
    if payload.min_breadth is not None:
        s.min_breadth = max(1, min(10, int(payload.min_breadth)))
    if payload.max_open_waves is not None:
        s.max_open_waves = max(1, min(10, int(payload.max_open_waves)))
    if payload.is_active is not None:
        s.is_active = bool(payload.is_active)
    if payload.account2_enabled is not None:
        s.account2_enabled = bool(payload.account2_enabled)

    s.updated_at = datetime.utcnow()
    db.commit()
    eff_lw, eff_lc = get_effective_wave_risk(s, "LONG")
    eff_sw, eff_sc = get_effective_wave_risk(s, "SHORT")
    trader_instance.log(
        f"Cập nhật cài đặt: mode={s.execution_mode}, active={s.is_active}, "
        f"LONG={eff_lw}% (cap {eff_lc}%), SHORT={eff_sw}% (cap {eff_sc}%), "
        f"SL={s.sl_pct}%, TP={s.tp_pct}%, min_B={s.min_breadth}, acc2={s.account2_enabled}"
    )
    return {"ok": True}


@app.post("/api/scan-now")
async def trigger_readonly_radar():
    """Manually refresh the 30-coin closed 12H Squeeze radar (read-only, does NOT open trades)."""
    ok, _, summary = await trader_instance.scan_universe_12h(expected_open_ms=None)
    return {"ok": ok, "summary": summary}


@app.post("/api/trades/{trade_id}/close")
async def close_single_trade(trade_id: int, account_id: int = 1):
    eng = trader_instance if account_id == 1 else mirror_trader
    ok, msg = await eng.manual_close_trade(trade_id)
    if not ok:
        raise HTTPException(400, msg)
    return {"ok": True, "message": msg}
