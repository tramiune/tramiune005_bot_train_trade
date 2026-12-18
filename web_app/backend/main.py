from dotenv import load_dotenv
load_dotenv()
import logging
from fastapi import FastAPI, Depends
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session
from database import engine, Base, get_db
from models import Trade, SystemLog, BotConfig, Settings, VirtualWallet
from typing import Optional
from engine.trader import TradingEngine, ensure_webapp_schema_migrations, get_account_risk_pct
from contextlib import asynccontextmanager
from fetch_more import fetch_lots_of_klines
from kline_cache import prefetch_klines, KLINES_CACHE
import asyncio
import ccxt.async_support as ccxt
from datetime import datetime

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")

from ws_engine import trader_instance, mirror_trader, binance_ws_loop

@asynccontextmanager
async def lifespan(app: FastAPI):
    Base.metadata.create_all(bind=engine)
    ensure_webapp_schema_migrations(engine)
    # Restore Nick 2 enabled state from DB
    from database import SessionLocal
    db_init = SessionLocal()
    try:
        st_init = db_init.query(Settings).first()
        acc2_on = bool(getattr(st_init, "account2_enabled", True)) if st_init else True
        mirror_trader.is_running = acc2_on and bool(mirror_trader.exchange.api_key and mirror_trader.exchange.secret_key)
        if mirror_trader.is_running:
            mirror_trader.log(f"Sẵn sàng Mirror {mirror_trader.account_label} cho {mirror_trader._own_symbol()}.")
    finally:
        db_init.close()
    import asyncio
    
    asyncio.create_task(trader_instance.start())
    asyncio.create_task(binance_ws_loop())
    
    yield
    trader_instance.stop()
    await trader_instance.exchange.close()
    await mirror_trader.exchange.close()

app = FastAPI(lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


from pydantic import BaseModel
class SettingsUpdate(BaseModel):
    risk_pct: Optional[float] = None
    account2_risk_pct: Optional[float] = None

@app.get("/api/settings")
def get_settings(db: Session = Depends(get_db)):
    settings = db.query(Settings).first()
    if not settings:
        settings = Settings(risk_pct=30.0)
        db.add(settings)
        db.commit()
    return {
        "risk_pct": settings.risk_pct,
        "account2_risk_pct": get_account_risk_pct(settings, 2, fallback=settings.risk_pct or 10.0),
    }

@app.post("/api/settings")
def update_settings(data: SettingsUpdate, db: Session = Depends(get_db)):
    if data.risk_pct is not None and (data.risk_pct < 0.5 or data.risk_pct > 25.0):
        return {"status": "error", "message": "Risk/lệnh Nick 1 phải nằm trong khoảng an toàn 0.5% - 25.0%!"}
    if data.account2_risk_pct is not None and (data.account2_risk_pct < 0.5 or data.account2_risk_pct > 25.0):
        return {"status": "error", "message": "Risk/lệnh Nick 2 phải nằm trong khoảng an toàn 0.5% - 25.0%!"}
    settings = db.query(Settings).first()
    if not settings:
        settings = Settings(
            risk_pct=round(float(data.risk_pct), 2) if data.risk_pct is not None else 10.0,
            account2_risk_pct=round(float(data.account2_risk_pct), 2) if data.account2_risk_pct is not None else None,
        )
        db.add(settings)
    else:
        if data.risk_pct is not None:
            settings.risk_pct = round(float(data.risk_pct), 2)
        if data.account2_risk_pct is not None:
            settings.account2_risk_pct = round(float(data.account2_risk_pct), 2)
    db.commit()
    return {
        "status": "ok",
        "risk_pct": settings.risk_pct,
        "account2_risk_pct": get_account_risk_pct(settings, 2, fallback=settings.risk_pct or 10.0),
    }

@app.get("/api/status")
def get_status():
    return {"status": "RUNNING" if trader_instance.is_running else "STOPPED"}

@app.post("/api/start")
async def start_bot():
    if not trader_instance.is_running:
        trader_instance.is_running = True
        trader_instance.log("Trading Engine set to ACTIVE (Will execute new trades).")
    return {"status": "RUNNING"}

@app.post("/api/stop")
async def stop_bot():
    if trader_instance.is_running:
        trader_instance.stop()
    return {"status": "STOPPED"}

from pydantic import BaseModel
from typing import Optional

class TestOrderRequest(BaseModel):
    entry_price: Optional[float] = None
    side: Optional[str] = "LONG"

@app.post("/api/test_order")
async def test_order(req: Optional[TestOrderRequest] = None):
    try:
        side = req.side if req and req.side else "LONG"
        price = req.entry_price if req and req.entry_price and req.entry_price > 0 else None
        return await trader_instance.execute_test_trade(price, side)
    except Exception as e:
        return {"status": "error", "message": str(e)}

@app.post("/api/cancel_orders")
async def cancel_orders():
    import os
    bot_mode = os.getenv("BOT_MODE", "XRP")
    symbol = "XRP/USDT" if bot_mode == "XRP" else "SOL/USDT"
    symbol_raw = symbol.replace('/', '')
    async with trader_instance._trade_lock:
        try:
            # 1. Close open position & cancel all resting orders strictly for this bot's symbol
            await trader_instance.exchange.close_position(symbol)
            try:
                await trader_instance.exchange.exchange.fapiPrivateDeleteAlgoOpenOrders({'symbol': symbol_raw})
            except Exception:
                pass
            # 2. Finalize DB trades with exact Binance PnL/fees/funding
            await trader_instance._finalize_closed_trades_in_db(symbol, reason_note="Đóng thủ công trên Web UI")
            return {"status": "ok", "message": f"Đã đóng vị thế và hủy toàn bộ lệnh {symbol} trên Binance!"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

def get_or_create_wallet(strategy: str, db: Session) -> VirtualWallet:
    wallet = db.query(VirtualWallet).filter_by(strategy=strategy).first()
    if not wallet:
        wallet = VirtualWallet(strategy=strategy, allocation_pct=50.0, realized_pnl=0.0)
        db.add(wallet)
        db.commit()
        db.refresh(wallet)
    return wallet

class AllocationUpdate(BaseModel):
    xrp_pct: float
    sol_pct: float

@app.get("/api/wallets")
async def get_wallets(db: Session = Depends(get_db)):
    from engine.exchange import BinanceFutures
    import os
    
    api_key = os.getenv("BINANCE_API_KEY", "")
    secret = os.getenv("BINANCE_SECRET_KEY", "")
    if not api_key or not secret:
        return {"status": "keys_missing", "total_balance": 0.0, "total_free": 0.0, "wallets": {}}
        
    engine_exchange = BinanceFutures()
    try:
        balance_data = await engine_exchange.exchange.fetch_balance()
        total_free = float(balance_data.get('USDT', {}).get('free', 0.0))
        total_wallet = float(balance_data.get('USDT', {}).get('total', 0.0))
        
        w_xrp = get_or_create_wallet("XRP", db)
        w_sol = get_or_create_wallet("SOL", db)
        
        # Đã sửa lỗi hiển thị sụt tiền khi vào lệnh: Tính dựa trên total_wallet (Tổng tài sản) thay vì total_free (Tài sản rảnh rỗi).
        # Và bỏ cộng thêm realized_pnl để tránh đếm kép.
        xrp_balance = max(0.0, total_wallet * (w_xrp.allocation_pct / 100.0))
        sol_balance = max(0.0, total_wallet * (w_sol.allocation_pct / 100.0))
        
        return {
            "status": "ok",
            "total_balance": round(total_wallet, 2),
            "total_free": round(total_free, 2),
            "wallets": {
                "XRP": {
                    "strategy": "XRP",
                    "allocation_pct": w_xrp.allocation_pct,
                    "balance": round(xrp_balance, 2),
                    "realized_pnl": round(w_xrp.realized_pnl, 4)
                },
                "SOL": {
                    "strategy": "SOL",
                    "allocation_pct": w_sol.allocation_pct,
                    "balance": round(sol_balance, 2),
                    "realized_pnl": round(w_sol.realized_pnl, 4)
                }
            }
        }
    except Exception as e:
        return {"status": "error", "message": str(e), "total_balance": 0.0, "total_free": 0.0, "wallets": {}}
    finally:
        await engine_exchange.close()

@app.post("/api/wallets/allocation")
def update_allocation(data: AllocationUpdate, db: Session = Depends(get_db)):
    if not (1.0 <= data.xrp_pct <= 100.0 and 1.0 <= data.sol_pct <= 100.0):
        return {"status": "error", "message": "Tỷ lệ phân bổ ví phải trong khoảng 1% - 100%!"}
    w_xrp = get_or_create_wallet("XRP", db)
    w_sol = get_or_create_wallet("SOL", db)
    w_xrp.allocation_pct = data.xrp_pct
    w_sol.allocation_pct = data.sol_pct
    db.commit()
    return {"status": "ok", "xrp_pct": data.xrp_pct, "sol_pct": data.sol_pct}

@app.get("/api/balance")
async def get_balance(db: Session = Depends(get_db)):
    from engine.exchange import BinanceFutures
    import os
    
    api_key = os.getenv("BINANCE_API_KEY", "")
    secret = os.getenv("BINANCE_SECRET_KEY", "")
    if not api_key or not secret:
        return {"balance": 0.0, "status": "keys_missing"}
        
    engine_exchange = BinanceFutures()
    try:
        if not engine_exchange.exchange.apiKey or not engine_exchange.exchange.secret:
            return {"balance": 0.0, "status": "keys_missing"}
        
        balance_data = await engine_exchange.exchange.fetch_balance()
        usdt_free = float(balance_data.get('USDT', {}).get('free', 0.0))
        usdt_total = float(balance_data.get('USDT', {}).get('total', 0.0))
        
        bot_mode = os.getenv("BOT_MODE", "XRP")
        wallet = get_or_create_wallet(bot_mode, db)
        
        virtual_balance = max(0.0, usdt_total * (wallet.allocation_pct / 100.0))
        
        return {
            "balance": round(virtual_balance, 2),
            "total_balance": round(usdt_total, 2),
            "allocation_pct": wallet.allocation_pct,
            "realized_pnl": round(wallet.realized_pnl, 4),
            "strategy": bot_mode,
            "status": "ok"
        }
    except Exception as e:
        return {"balance": 0.0, "status": "error", "message": str(e)}
    finally:
        await engine_exchange.close()

@app.get("/api/telegram/status")
def get_telegram_status():
    import os
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    ready = bool(token and chat_id and chat_id != "<WILL_BE_UPDATED>")
    return {"ready": ready}

@app.get("/api/trades")
def get_trades(account_id: int = 1, db: Session = Depends(get_db)):
    return db.query(Trade).filter(Trade.account_id == account_id).order_by(Trade.entry_time.desc()).all()


class Account2ToggleRequest(BaseModel):
    enabled: bool


@app.get("/api/account2/status")
async def get_account2_status(db: Session = Depends(get_db)):
    import os
    bot_mode = os.getenv("BOT_MODE", "XRP")
    symbol = "XRP/USDT" if bot_mode == "XRP" else "SOL/USDT"
    configured = bool(mirror_trader.exchange.api_key and mirror_trader.exchange.secret_key)
    st = db.query(Settings).first()
    enabled = bool(getattr(st, "account2_enabled", True)) and configured if st else configured
    risk_pct = get_account_risk_pct(st, 2, fallback=10.0)
    wallet = get_or_create_wallet(bot_mode, db)
    alloc_pct = float(wallet.allocation_pct)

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
                mirror_trader.exchange.get_symbol_position(symbol, allow_reset=False), timeout=8.0
            )
        except Exception:
            pass

    eff_cap = round(total_bal * (alloc_pct / 100.0), 2)
    risk_usd = round(eff_cap * (risk_pct / 100.0), 2)
    sl_est = 0.0055 if bot_mode == "XRP" else 0.12
    notional_est = round(risk_usd / sl_est, 2)

    open_tr = db.query(Trade).filter(
        Trade.account_id == 2,
        Trade.symbol == symbol,
        Trade.status == "OPEN",
    ).first()
    open_dict = None
    if open_tr:
        mark = float(live_pos["mark_price"]) if live_pos else float(open_tr.entry_price)
        sign = 1.0 if open_tr.side == "LONG" else -1.0
        upnl = float(live_pos["unrealized_pnl"]) if live_pos else (sign * (mark - open_tr.entry_price) * open_tr.size)
        open_dict = {
            "id": open_tr.id,
            "side": open_tr.side,
            "entry_price": open_tr.entry_price,
            "mark_price": round(mark, 4),
            "stop_loss": open_tr.stop_loss,
            "take_profit": open_tr.take_profit,
            "size": open_tr.size,
            "upnl_usd": round(upnl, 2),
            "entry_time": open_tr.entry_time.isoformat() if open_tr.entry_time else None,
        }

    closed = db.query(Trade).filter(
        Trade.account_id == 2,
        Trade.symbol == symbol,
        Trade.status == "CLOSED",
    ).all()
    total_pnl = sum(float(t.pnl or 0.0) for t in closed)
    wins = sum(1 for t in closed if (t.pnl or 0.0) > 0)

    return {
        "configured": configured,
        "enabled": enabled,
        "label": mirror_trader.account_label,
        "symbol": symbol,
        "total_balance": round(total_bal, 2),
        "free_balance": round(free_bal, 2),
        "effective_capital": eff_cap,
        "risk_pct": risk_pct,
        "allocation_pct": alloc_pct,
        "risk_usd": risk_usd,
        "notional_usd": notional_est,
        "min_notional_usd": 5.5,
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
    if not (mirror_trader.exchange.api_key and mirror_trader.exchange.secret_key):
        return {"status": "error", "message": "Chưa cấu hình API Key Nick 2 trong .env!"}
    st = db.query(Settings).first()
    if not st:
        st = Settings(risk_pct=10.0, account2_enabled=bool(req.enabled))
        db.add(st)
    else:
        st.account2_enabled = bool(req.enabled)
    db.commit()
    mirror_trader.is_running = bool(req.enabled)
    mirror_trader.log(f"{'ĐÃ BẬT' if req.enabled else 'ĐÃ TẠM DỪNG'} Mirror {mirror_trader._own_symbol()} cho {mirror_trader.account_label}.")
    return {"status": "ok", "enabled": mirror_trader.is_running}


@app.post("/api/account2/close_position")
async def close_account2_position():
    import os
    if not (mirror_trader.exchange.api_key and mirror_trader.exchange.secret_key):
        return {"status": "error", "message": "Chưa cấu hình API Key Nick 2 trong .env!"}
    bot_mode = os.getenv("BOT_MODE", "XRP")
    symbol = "XRP/USDT" if bot_mode == "XRP" else "SOL/USDT"
    symbol_raw = symbol.replace('/', '')
    async with mirror_trader._trade_lock:
        try:
            await mirror_trader.exchange.close_position(symbol)
            try:
                await mirror_trader.exchange.exchange.fapiPrivateDeleteAlgoOpenOrders({'symbol': symbol_raw})
            except Exception:
                pass
            await mirror_trader._finalize_closed_trades_in_db(symbol, reason_note="Đóng thủ công Nick 2 trên Web UI")
            return {"status": "ok", "message": f"Đã đóng vị thế và hủy toàn bộ lệnh {symbol} của {mirror_trader.account_label}!"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

@app.get("/api/configs")
def get_configs(db: Session = Depends(get_db)):
    return db.query(BotConfig).all()

@app.get("/api/backtest")
async def run_backtest(symbol: str, db: Session = Depends(get_db)):
    import pandas as pd
    
    # 1. Check if we already have trades for this symbol in SQLite
    trades = db.query(Trade).filter(Trade.symbol == symbol).order_by(Trade.entry_time.asc()).all()
    
    # 2. If NO TRADES exist in DB for this symbol, we LAZY LOAD (Calculate Backtest & Save)
    if not trades:
        logging.info(f"No historical trades found for {symbol} in DB. Lazy loading 35,000 candles from Binance...")
        try:
            data = await fetch_lots_of_klines(trader_instance.exchange.exchange, symbol, '1h', 35000)
            df = pd.DataFrame(data, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
            
            backtest_results = []
            strategy_name = ""
            if symbol == "DOGE/USDT":
                from engine.backtester import backtest_doge_rr25
                backtest_results = backtest_doge_rr25(df)
                strategy_name = "DOGE_RR25"
            elif symbol == "SOL/USDT":
                from engine.backtester import backtest_sol_god_mode
                btc_data = await fetch_lots_of_klines(trader_instance.exchange.exchange, "BTC/USDT", '1h', 35000)
                btc_df = pd.DataFrame(btc_data, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
                backtest_results = backtest_sol_god_mode(df, btc_df)
                strategy_name = "SOL_GOD_MODE"
            elif symbol == "BTC/USDT":
                from engine.backtester import backtest_btc_rr2
                from engine.indicators import calculate_atr
                df["atr14"] = calculate_atr(df, 14)
                backtest_results = backtest_btc_rr2(df)
                strategy_name = "BTC_RR2"

            
            # Save newly calculated backtest trades to SQLite
            logging.info(f"Calculated {len(backtest_results)} trades. Saving to SQLite...")
            for t in backtest_results:
                trade = Trade(
                    symbol=symbol,
                    strategy=strategy_name,
                    side=t["side"],
                    entry_price=t["entry"],
                    stop_loss=t["sl"],
                    take_profit=t["tp"],
                    status="CLOSED",
                    entry_time=datetime.fromtimestamp(t["time"]),
                    exit_time=datetime.fromtimestamp(t.get("exit_time", t["time"]))
                )
                db.add(trade)
            db.commit()
            
            # Fetch again after saving
            trades = db.query(Trade).filter(Trade.symbol == symbol).order_by(Trade.entry_time.asc()).all()
            
        except Exception as e:
            logging.error(f"Lazy load backtest error: {e}")
            db.rollback()

    # 3. Return the Data from SQLite
    result = []
    for t in trades:
        result.append({
            "time": t.entry_time.timestamp(),
            "side": t.side,
            "entry": t.entry_price,
            "sl": t.stop_loss,
            "tp": t.take_profit,
            "exit_time": t.exit_time.timestamp() if t.exit_time else t.entry_time.timestamp()
        })
    return result

@app.get("/api/klines")
def get_klines(symbol: str, interval: str, limit: int = 1000, endTime: int = None):
    cache_key = f"{symbol}_{interval}"
    
    if cache_key not in KLINES_CACHE:
        # Fallback to direct fetch if cache is still building (supports limit > 1000 via multi-page endTime)
        import ccxt
        exchange = ccxt.binance({'options': {'defaultType': 'future'}})
        ccxt_sym = symbol.replace('USDT', '/USDT')
        if limit <= 1000:
            params = {'endTime': endTime} if endTime else {}
            ohlcv = exchange.fetch_ohlcv(ccxt_sym, interval, limit=limit, params=params)
        else:
            all_candles = []
            cur_end = endTime
            rem = limit
            while rem > 0:
                b_lim = min(rem, 1000)
                params = {'endTime': cur_end} if cur_end is not None else {}
                batch = exchange.fetch_ohlcv(ccxt_sym, interval, limit=b_lim, params=params)
                if not batch:
                    break
                all_candles = batch + all_candles
                cur_end = int(batch[0][0]) - 1
                rem -= len(batch)
                if len(batch) < b_lim:
                    break
            dedup = {int(c[0]): c for c in all_candles}
            ohlcv = [dedup[k] for k in sorted(dedup.keys())][-limit:]
        formatted = [{"time": int(d[0] / 1000), "open": float(d[1]), "high": float(d[2]), "low": float(d[3]), "close": float(d[4]), "volume": float(d[5])} for d in ohlcv]
        return {"status": "success", "data": formatted}
        
    data = KLINES_CACHE[cache_key]
    
    if endTime:
        # Find index where time <= endTime/1000
        # Data is sorted ascending
        target = endTime / 1000
        
        # Older than what the in-memory cache holds -> read from SQLite (table name derived from a
        # cache key that already exists, so it cannot be injected through query params)
        if data and target <= data[0]['time']:
            from sqlalchemy import text
            table_name = f"klines_{symbol.lower()}_{interval}"
            with engine.connect() as conn:
                rows = conn.execute(
                    text(f"SELECT time, open, high, low, close, volume FROM {table_name} WHERE time <= :t ORDER BY time DESC LIMIT :n"),
                    {"t": target, "n": limit}
                ).fetchall()
            older = [{"time": int(r[0]), "open": r[1], "high": r[2], "low": r[3], "close": r[4], "volume": r[5]} for r in reversed(rows)]
            return {"status": "success", "data": older}
        
        # Binary search for performance
        import bisect
        keys = [d['time'] for d in data]
        idx = bisect.bisect_right(keys, target)
        
        start_idx = max(0, idx - limit)
        return {"status": "success", "data": data[start_idx:idx]}
    else:
        # Return last `limit` candles
        return {"status": "success", "data": data[-limit:]}
