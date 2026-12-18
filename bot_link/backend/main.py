"""Standalone FastAPI Server for bot-link (Port 8002, serves both REST API and Web UI).
100% isolated from web_app (bot-sol & bot-xrp).
"""
import asyncio
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional

from dotenv import load_dotenv
from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session
import pandas as pd

load_dotenv()

from database import Base, engine, get_db
from engine.strategy_link_30m import (
    FUNDING_LONG_MAX,
    FUNDING_SHORT_MIN,
    RECOMMENDED_BARS,
    SYMBOL,
    TIMEFRAME,
    compute_indicators,
)
from engine.trader import ensure_link_schema_migrations, get_effective_risk_pct, get_or_create_settings
from models import LinkLog, LinkSettings, LinkTrade
from ws_loop import link_30m_loop, mirror_trader, trader_instance

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


@asynccontextmanager
async def lifespan(app: FastAPI):
    Base.metadata.create_all(bind=engine)
    ensure_link_schema_migrations(engine)
    trader_instance.load_persisted_state()
    mirror_trader.load_persisted_state()
    task = asyncio.create_task(link_30m_loop())
    yield
    trader_instance.stop(persist=False)
    task.cancel()
    await trader_instance.exchange.close()
    await mirror_trader.exchange.close()


app = FastAPI(title="Bot LINK 30m — Standalone Command Center", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _iso_utc(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


@app.get("/")
def serve_ui():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


class SettingsUpdate(BaseModel):
    execution_mode: Optional[str] = None  # "PAPER" | "LIVE"
    capital_mode: Optional[str] = None    # "FIXED_USD" | "ALLOC_PCT"
    fixed_capital_usd: Optional[float] = None
    allocation_pct: Optional[float] = None
    risk_pct: Optional[float] = None
    short_risk_pct: Optional[float] = None
    use_funding_filter: Optional[bool] = None


class PaperResetRequest(BaseModel):
    initial_usd: float = 1300.0


class TestTradeRequest(BaseModel):
    side: str = "LONG"


@app.get("/api/status")
async def get_status(db: Session = Depends(get_db)):
    s = get_or_create_settings(db)
    mark = await trader_instance.exchange.fetch_mark_price()
    binance_total, binance_free = (0.0, 0.0)
    if trader_instance.exchange.has_credentials:
        try:
            binance_total, binance_free = await asyncio.wait_for(
                trader_instance.exchange.get_balance_details("USDT", allow_reset=False), timeout=8.0
            )
        except Exception:
            pass

    if s.execution_mode == "PAPER":
        effective_capital = float(s.paper_balance_usd)
    elif s.capital_mode == "ALLOC_PCT":
        effective_capital = round(binance_total * (float(s.allocation_pct) / 100.0), 2)
    else:
        effective_capital = float(s.fixed_capital_usd)

    long_risk_pct = get_effective_risk_pct(s, "LONG")
    short_risk_pct = get_effective_risk_pct(s, "SHORT")
    risk_usd = round(effective_capital * (long_risk_pct / 100.0), 2)
    notional_usd = round(risk_usd / (float(s.sl_pct) / 100.0), 2)
    real_lev = round(notional_usd / max(1.0, effective_capital), 2)
    short_risk_usd = round(effective_capital * (short_risk_pct / 100.0), 2)
    short_notional_usd = round(short_risk_usd / (float(s.sl_pct) / 100.0), 2)
    short_real_lev = round(short_notional_usd / max(1.0, effective_capital), 2)

    open_tr = db.query(LinkTrade).filter(
        LinkTrade.account_id == 1,
        LinkTrade.mode == s.execution_mode,
        LinkTrade.status == "OPEN",
    ).first()
    open_dict = None
    if open_tr:
        px = mark or open_tr.entry_price
        sign = 1.0 if open_tr.side == "LONG" else -1.0
        upnl = sign * (px - open_tr.entry_price) * open_tr.size + float(open_tr.funding_paid_usd or 0.0)
        open_dict = {
            "id": open_tr.id,
            "mode": open_tr.mode,
            "side": open_tr.side,
            "entry_price": open_tr.entry_price,
            "mark_price": round(px, 4),
            "stop_loss": open_tr.stop_loss,
            "take_profit": open_tr.take_profit,
            "size": open_tr.size,
            "notional_usd": open_tr.notional_usd,
            "risk_usd": open_tr.risk_usd,
            "leverage": open_tr.leverage,
            "upnl_usd": round(upnl, 2),
            "upnl_r": round(upnl / max(0.01, open_tr.risk_usd), 2),
            "entry_time": _iso_utc(open_tr.entry_time),
        }

    closed_trades = db.query(LinkTrade).filter(
        LinkTrade.account_id == 1,
        LinkTrade.mode == s.execution_mode,
        LinkTrade.status == "CLOSED",
    ).all()
    total_pnl = sum(float(t.pnl_usd or 0.0) for t in closed_trades)
    total_r = sum(float(t.pnl_r or 0.0) for t in closed_trades)
    wins = sum(1 for t in closed_trades if (t.pnl_usd or 0.0) > 0)

    return {
        "running": trader_instance.is_running,
        "status": "RUNNING" if trader_instance.is_running else "STOPPED",
        "symbol": SYMBOL,
        "timeframe": TIMEFRAME,
        "has_binance_keys": trader_instance.exchange.has_credentials,
        "mark_price": round(mark, 4) if mark else None,
        "binance_total_usd": round(binance_total, 2),
        "binance_free_usd": round(binance_free, 2),
        "settings": {
            "execution_mode": s.execution_mode,
            "capital_mode": s.capital_mode,
            "fixed_capital_usd": s.fixed_capital_usd,
            "paper_balance_usd": s.paper_balance_usd,
            "allocation_pct": s.allocation_pct,
            "risk_pct": long_risk_pct,
            "short_risk_pct": short_risk_pct,
            "use_funding_filter": s.use_funding_filter,
            "sl_pct": s.sl_pct,
            "tp_pct": s.tp_pct,
            "funding_long_max_pct": round(FUNDING_LONG_MAX * 100.0, 4),
            "funding_short_min_pct": round(FUNDING_SHORT_MIN * 100.0, 4),
        },
        "sizing_preview": {
            "effective_capital_usd": round(effective_capital, 2),
            "risk_per_trade_usd": risk_usd,
            "notional_per_trade_usd": notional_usd,
            "effective_leverage": real_lev,
            "short_risk_per_trade_usd": short_risk_usd,
            "short_notional_per_trade_usd": short_notional_usd,
            "short_effective_leverage": short_real_lev,
        },
        "indicators": trader_instance.last_signal_details,
        "open_trade": open_dict,
        "stats": {
            "closed_count": len(closed_trades),
            "wins": wins,
            "win_rate_pct": round((wins / len(closed_trades) * 100.0), 1) if closed_trades else 0.0,
            "total_pnl_usd": round(total_pnl, 2),
            "total_r": round(total_r, 2),
        },
    }


@app.post("/api/start")
async def start_bot(db: Session = Depends(get_db)):
    s = get_or_create_settings(db)
    if s.execution_mode == "LIVE" and not trader_instance.exchange.has_credentials:
        return {"status": "error", "message": "Chế độ LIVE cần cấu hình BINANCE_API_KEY & BINANCE_SECRET_KEY trong .env!"}
    trader_instance.start()
    return {"status": "RUNNING"}


@app.post("/api/stop")
async def stop_bot():
    trader_instance.stop()
    return {"status": "STOPPED"}


@app.post("/api/settings")
async def update_settings(data: SettingsUpdate, db: Session = Depends(get_db)):
    s = get_or_create_settings(db)
    if data.execution_mode in ("PAPER", "LIVE"):
        if data.execution_mode == "LIVE" and not trader_instance.exchange.has_credentials:
            return {"status": "error", "message": "Chưa có API Key Binance trong bot_link/backend/.env — chỉ có thể dùng chế độ PAPER!"}
        if data.execution_mode != s.execution_mode:
            trader_instance.stop()  # Auto-pause when switching PAPER <-> LIVE for safety!
            s.execution_mode = data.execution_mode
    if data.capital_mode in ("FIXED_USD", "ALLOC_PCT"):
        s.capital_mode = data.capital_mode
    if data.fixed_capital_usd is not None and data.fixed_capital_usd >= 10.0:
        s.fixed_capital_usd = round(float(data.fixed_capital_usd), 2)
    if data.allocation_pct is not None and 1.0 <= data.allocation_pct <= 100.0:
        s.allocation_pct = round(float(data.allocation_pct), 1)
    if data.risk_pct is not None and 0.5 <= data.risk_pct <= 30.0:
        s.risk_pct = round(float(data.risk_pct), 2)
    if data.short_risk_pct is not None and 0.5 <= data.short_risk_pct <= 30.0:
        s.short_risk_pct = round(float(data.short_risk_pct), 2)
    if data.use_funding_filter is not None:
        s.use_funding_filter = bool(data.use_funding_filter)
    s.updated_at = datetime.now(timezone.utc)
    db.commit()
    eff_l = get_effective_risk_pct(s, "LONG")
    eff_s = get_effective_risk_pct(s, "SHORT")
    trader_instance.log(
        f"Cập nhật cài đặt: Mode={s.execution_mode} | Capital={s.capital_mode} "
        f"(Fixed=${s.fixed_capital_usd}, Alloc={s.allocation_pct}%) | Risk=L {eff_l}% / S {eff_s}% | FundingFilter={s.use_funding_filter}"
    )
    try:
        await trader_instance.refresh_live_indicators()
    except Exception:
        pass
    return {"status": "ok"}


@app.post("/api/paper_reset")
def reset_paper(req: PaperResetRequest, db: Session = Depends(get_db)):
    s = get_or_create_settings(db)
    s.paper_balance_usd = round(max(10.0, float(req.initial_usd)), 2)
    db.query(LinkTrade).filter(LinkTrade.mode == "PAPER").delete()
    db.commit()
    trader_instance.log(f"[PAPER] Đã reset ví giả lập về ${s.paper_balance_usd:,.2f} và xóa lịch sử lệnh PAPER.")
    return {"status": "ok", "paper_balance_usd": s.paper_balance_usd}


@app.post("/api/test_order")
async def test_order(req: TestTradeRequest, db: Session = Depends(get_db)):
    s = get_or_create_settings(db)
    if s.execution_mode != "PAPER":
        return {"status": "error", "message": "Nút Test chỉ cho phép chạy ở chế độ PAPER để tránh bắn nhầm lệnh thật!"}
    open_tr = db.query(LinkTrade).filter(LinkTrade.mode == "PAPER", LinkTrade.status == "OPEN").first()
    if open_tr:
        return {"status": "error", "message": f"Đang có lệnh PAPER #{open_tr.id} đang mở, hãy đóng trước khi test."}
    px = await trader_instance.exchange.fetch_mark_price()
    if not px:
        return {"status": "error", "message": "Không lấy được giá LINKUSDT từ Binance."}
    fr_rate, _ = await trader_instance.exchange.fetch_last_settled_funding_rate()
    side = "SHORT" if req.side.upper() == "SHORT" else "LONG"
    return await trader_instance.open_trade(side=side, entry_ref_price=px, funding_rate=fr_rate, tag=" (🧪 Test Paper)")


@app.post("/api/close_position")
async def close_position():
    return await trader_instance.manual_close_all()


@app.get("/api/klines")
async def get_klines(limit: int = 300):
    """Return 30m candles + causal Nadaraya-Watson Upper/Mid/Lower bands for the UI chart."""
    ohlcv = await trader_instance.exchange.fetch_ohlcv(TIMEFRAME, limit=RECOMMENDED_BARS, fresh=True)
    if not ohlcv:
        return {"candles": [], "nw_upper": [], "nw_mid": [], "nw_lower": []}
    df = pd.DataFrame(ohlcv, columns=["timestamp", "open", "high", "low", "close", "volume"])
    ind = compute_indicators(df)

    n = len(df)
    start = max(0, n - min(limit, 500))
    candles, up_s, mid_s, lo_s = [], [], [], []
    for i in range(start, n):
        t_sec = int(df["timestamp"].iloc[i] // 1000)
        candles.append({
            "time": t_sec,
            "open": float(df["open"].iloc[i]),
            "high": float(df["high"].iloc[i]),
            "low": float(df["low"].iloc[i]),
            "close": float(df["close"].iloc[i]),
            "volume": float(df["volume"].iloc[i]),
        })
        if pd.notna(ind["upper"][i]):
            up_s.append({"time": t_sec, "value": round(float(ind["upper"][i]), 4)})
            mid_s.append({"time": t_sec, "value": round(float(ind["nw"][i]), 4)})
            lo_s.append({"time": t_sec, "value": round(float(ind["lower"][i]), 4)})

    return {"candles": candles, "nw_upper": up_s, "nw_mid": mid_s, "nw_lower": lo_s}


@app.get("/api/trades")
def get_trades(mode: Optional[str] = None, account_id: int = 1, db: Session = Depends(get_db)):
    q = db.query(LinkTrade).filter(LinkTrade.account_id == account_id)
    if mode in ("PAPER", "LIVE"):
        q = q.filter(LinkTrade.mode == mode)
    rows = q.order_by(LinkTrade.entry_time.desc()).limit(100).all()
    return [
        {
            "id": t.id,
            "mode": t.mode,
            "side": t.side,
            "entry_price": t.entry_price,
            "exit_price": t.exit_price,
            "stop_loss": t.stop_loss,
            "take_profit": t.take_profit,
            "size": t.size,
            "notional_usd": t.notional_usd,
            "risk_usd": t.risk_usd,
            "leverage": t.leverage,
            "funding_at_entry": t.funding_at_entry,
            "funding_paid_usd": t.funding_paid_usd,
            "fee_usd": t.fee_usd,
            "pnl_usd": t.pnl_usd,
            "pnl_r": t.pnl_r,
            "exit_reason": t.exit_reason,
            "status": t.status,
            "entry_time": _iso_utc(t.entry_time),
            "exit_time": _iso_utc(t.exit_time),
        }
        for t in rows
    ]


class Account2ToggleRequest(BaseModel):
    enabled: bool


@app.get("/api/account2/status")
async def get_account2_status(db: Session = Depends(get_db)):
    s = get_or_create_settings(db)
    configured = mirror_trader.exchange.has_credentials
    enabled = bool(getattr(s, "account2_enabled", True)) and configured
    total_bal, free_bal = (0.0, 0.0)
    live_pos = None
    if configured:
        try:
            total_bal, free_bal = await asyncio.wait_for(
                mirror_trader.exchange.get_balance_details("USDT", allow_reset=False), timeout=8.0
            )
        except Exception:
            pass
        try:
            live_pos = await asyncio.wait_for(
                mirror_trader.exchange.get_link_position(allow_reset=False), timeout=8.0
            )
        except Exception:
            pass

    eff_cap = round(total_bal * (float(s.allocation_pct) / 100.0), 2) if s.capital_mode == "ALLOC_PCT" else float(s.fixed_capital_usd)
    l_rp = get_effective_risk_pct(s, "LONG")
    s_rp = get_effective_risk_pct(s, "SHORT")
    risk_usd = round(eff_cap * (l_rp / 100.0), 2)
    notional_usd = round(risk_usd / max(0.005, float(s.sl_pct) / 100.0), 2)
    short_risk_usd = round(eff_cap * (s_rp / 100.0), 2)
    short_notional_usd = round(short_risk_usd / max(0.005, float(s.sl_pct) / 100.0), 2)

    open_tr = db.query(LinkTrade).filter(
        LinkTrade.account_id == 2,
        LinkTrade.mode == "LIVE",
        LinkTrade.status == "OPEN",
    ).first()
    open_dict = None
    if open_tr:
        mark = (live_pos["mark_price"] if live_pos else None) or await trader_instance.exchange.fetch_mark_price() or open_tr.entry_price
        sign = 1.0 if open_tr.side == "LONG" else -1.0
        upnl = live_pos["unrealized_pnl"] if live_pos else (sign * (mark - open_tr.entry_price) * open_tr.size)
        open_dict = {
            "id": open_tr.id,
            "side": open_tr.side,
            "entry_price": open_tr.entry_price,
            "mark_price": round(float(mark), 4),
            "stop_loss": open_tr.stop_loss,
            "take_profit": open_tr.take_profit,
            "size": open_tr.size,
            "upnl_usd": round(float(upnl), 2),
            "entry_time": _iso_utc(open_tr.entry_time),
        }

    closed = db.query(LinkTrade).filter(
        LinkTrade.account_id == 2,
        LinkTrade.mode == "LIVE",
        LinkTrade.status == "CLOSED",
    ).all()
    total_pnl = sum(float(t.pnl_usd or 0.0) for t in closed)
    wins = sum(1 for t in closed if (t.pnl_usd or 0.0) > 0)

    return {
        "configured": configured,
        "enabled": enabled,
        "label": mirror_trader.account_label,
        "symbol": SYMBOL,
        "total_balance": round(total_bal, 2),
        "free_balance": round(free_bal, 2),
        "effective_capital": eff_cap,
        "risk_pct": l_rp,
        "short_risk_pct": s_rp,
        "allocation_pct": float(s.allocation_pct),
        "risk_usd": risk_usd,
        "notional_usd": notional_usd,
        "short_risk_usd": short_risk_usd,
        "short_notional_usd": short_notional_usd,
        "min_notional_usd": 20.5,
        "open_trade": open_dict,
        "live_position": live_pos,
        "stats": {
            "closed_count": len(closed),
            "wins": wins,
            "total_pnl": round(total_pnl, 2),
        },
    }


@app.post("/api/account2/toggle")
async def toggle_account2(req: Account2ToggleRequest, db: Session = Depends(get_db)):
    if not mirror_trader.exchange.has_credentials:
        return {"status": "error", "message": "Chưa cấu hình API Key Nick 2 trong .env!"}
    s = get_or_create_settings(db)
    s.account2_enabled = bool(req.enabled)
    s.updated_at = datetime.now(timezone.utc)
    db.commit()
    mirror_trader.is_running = bool(req.enabled)
    mirror_trader.log(f"{'ĐÃ BẬT' if req.enabled else 'ĐÃ TẠM DỪNG'} Mirror LINK 30m cho {mirror_trader.account_label}.")
    return {"status": "ok", "enabled": mirror_trader.is_running}


@app.post("/api/account2/close_position")
async def close_account2_position():
    if not mirror_trader.exchange.has_credentials:
        return {"status": "error", "message": "Chưa cấu hình API Key Nick 2 trong .env!"}
    return await mirror_trader.manual_close_all()


@app.get("/api/logs")
def get_logs(limit: int = 40, db: Session = Depends(get_db)):
    rows = db.query(LinkLog).order_by(LinkLog.id.desc()).limit(min(limit, 200)).all()
    return [
        {
            "id": l.id,
            "level": l.level,
            "message": l.message,
            "timestamp": _iso_utc(l.timestamp),
        }
        for l in rows
    ]


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("BOT_PORT", "8002"))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)
