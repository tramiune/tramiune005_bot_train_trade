import asyncio
import pandas as pd
import time
import os
import sys
from dotenv import load_dotenv

load_dotenv()

BOT_MODE = os.getenv("BOT_MODE", "XRP") # "XRP" or "SOL"

# Load corresponding trading engine
from engine.trader import TradingEngine

trader_instance = TradingEngine(account_id=1, account_label="NICK 1")

_acc2_key = (os.getenv("BINANCE_API_KEY_2") or "").strip()
_acc2_sec = (os.getenv("BINANCE_SECRET_KEY_2") or "").strip()
_acc2_label = (os.getenv("ACCOUNT_2_LABEL") or "NICK 2 — CHỊ").strip() or "NICK 2 — CHỊ"
mirror_trader = TradingEngine(
    account_id=2,
    account_label=_acc2_label,
    api_key=_acc2_key,
    secret_key=_acc2_sec,
)
trader_instance.mirror_trader = mirror_trader

async def verify_futures_source(symbol, interval):
    import httpx
    from engine.telegram import send_telegram_message
    try:
        mine = await trader_instance.exchange.fetch_ohlcv(symbol, interval, limit=4)
        async with httpx.AsyncClient(timeout=10) as client:
            fut = (await client.get("https://fapi.binance.com/fapi/v1/klines",
                                    params={"symbol": symbol.replace('/', ''), "interval": interval, "limit": 4})).json()
        truth = {k[0]: [float(x) for x in k[1:5]] for k in fut}
        closed = [(k[0], [float(x) for x in k[1:5]]) for k in mine[:-1]]
        if closed and all(truth.get(t) == v for t, v in closed):
            print(f"DATA SOURCE VERIFIED: {symbol} matches Binance Futures.")
        else:
            print("DATA SOURCE MISMATCH: candle feed does NOT match Binance Futures!")
            await send_telegram_message(f"⚠️ Dữ liệu nến {symbol} KHÔNG khớp Binance Futures!")
    except Exception as e:
        print(f"Futures source self-check could not run: {e}")

async def _sync_clock_offset_ms() -> int:
    try:
        t0 = int(time.time() * 1000)
        srv = await trader_instance.exchange.exchange.fapiPublicGetTime()
        t1 = int(time.time() * 1000)
        srv_ms = int(srv.get('serverTime', (t0 + t1) // 2))
        offset = srv_ms - ((t0 + t1) // 2)
        if abs(offset) < 60_000:
            return offset
    except Exception as e:
        print(f"Clock sync warning (using local UTC clock): {e}")
        await trader_instance.exchange.reset_session()
    return 0

async def binance_ws_loop():
    if BOT_MODE == "XRP":
        symbol = "XRP/USDT"
        interval = "5m"
        loop_interval = 300
        max_retry_age = 90
    else:
        symbol = "SOL/USDT"
        interval = "4h"
        loop_interval = 14400
        max_retry_age = 3600  # 60 phút: tránh bỏ sót nến đảo chiều 4H khi Binance/VPS lag hoặc bảo trì
        
    print(f"Starting {BOT_MODE} Bot Engine on {symbol} {interval}...")
    await verify_futures_source(symbol, interval)

    # Xác minh sẵn Hedge Mode cho cả Nick 1 & Nick 2 ngay lúc khởi động (tách khối độc lập)
    try:
        if trader_instance.exchange.api_key and trader_instance.exchange.secret_key:
            await trader_instance.exchange.ensure_hedge_mode_known()
            print(
                f"[{BOT_MODE}] Nick 1 hedge_mode={trader_instance.exchange.is_hedge_mode} "
                f"(verified={trader_instance.exchange._hedge_mode_verified})",
                flush=True,
            )
    except Exception as e_hm1:
        print(f"[{BOT_MODE}] Nick 1 startup hedge_mode check warning: {e_hm1}", flush=True)

    try:
        if mirror_trader.exchange.api_key and mirror_trader.exchange.secret_key:
            await mirror_trader.exchange.ensure_hedge_mode_known()
            print(
                f"[{BOT_MODE}] Nick 2 hedge_mode={mirror_trader.exchange.is_hedge_mode} "
                f"(verified={mirror_trader.exchange._hedge_mode_verified})",
                flush=True,
            )
    except Exception as e_hm2:
        print(f"[{BOT_MODE}] Nick 2 startup hedge_mode check warning: {e_hm2}", flush=True)
    
    clock_offset_ms = await _sync_clock_offset_ms()
    last_clock_sync = time.time()
    now_init_ms = int(time.time() * 1000) + clock_offset_ms
    now_init_sec = int(now_init_ms // 1000)
    init_bucket_sec = (now_init_sec // loop_interval) * loop_interval
    init_sec_into_bar = (now_init_ms / 1000.0) - init_bucket_sec
    # Khởi tạo mốc nến đã đóng gần nhất theo giờ chuẩn Binance (tăng đơn điệu 100%, không bao giờ lùi ngược)
    last_candle_time = init_bucket_sec - loop_interval
    if BOT_MODE == "SOL" and init_sec_into_bar <= 300.0:
        # Nếu bot-sol vừa restart trong 5 phút đầu sau mốc đóng nến 4H, lùi 1 nến để không bỏ sót nến 4H vừa đóng
        last_candle_time = init_bucket_sec - 2 * loop_interval
    last_manage_time = 0
    last_heartbeat_time = 0
    print(f"[{BOT_MODE}] Clock offset={clock_offset_ms:+d}ms | Initialized last_candle_time={last_candle_time} (sec_into_bar={init_sec_into_bar:.1f}s)")
    sys.stdout.flush()

    # Đối soát ngược trend ngay lúc khởi động bot-sol (chỉ chạy khi quá cửa sổ 5 phút đầu bar,
    # vì nếu <= 5 phút thì vòng lặp chính sẽ lập tức chạy on_candle_closed cho cây nến vừa đóng)
    if BOT_MODE == "SOL" and init_sec_into_bar > 300.0:
        try:
            await trader_instance.check_sol_startup_mismatch()
        except Exception as e_sm:
            print(f"[{BOT_MODE}] Startup trend mismatch check warning: {e_sm}", flush=True)
    
    while True:
        try:
            now_wall = time.time()
            if now_wall - last_clock_sync >= 1800:
                clock_offset_ms = await _sync_clock_offset_ms()
                last_clock_sync = now_wall

            now_srv_ms = int(now_wall * 1000) + clock_offset_ms
            current_bucket_sec = (now_srv_ms // 1000 // loop_interval) * loop_interval
            target_closed_sec = current_bucket_sec - loop_interval
            sec_into_bar = (now_srv_ms / 1000.0) - current_bucket_sec

            # ƯU TIÊN SỐ 1: Bắt đúng từng cây nến vừa đóng cửa (0% sót nến, 0% trùng nến do lệch CDN)
            if target_closed_sec > last_candle_time:
                if sec_into_bar < 1.5:
                    await asyncio.sleep(1.5 - sec_into_bar)
                    now_srv_ms = int(time.time() * 1000) + clock_offset_ms
                    sec_into_bar = (now_srv_ms / 1000.0) - current_bucket_sec

                print(f"Candle Closed at {target_closed_sec}! Triggering Engine...")
                sys.stdout.flush()
                ok = await trader_instance.on_candle_closed(BOT_MODE, expected_open_ms=target_closed_sec * 1000)
                if ok:
                    last_candle_time = max(last_candle_time, target_closed_sec)
                else:
                    if sec_into_bar <= max_retry_age:
                        retry_sleep = 1.5 if sec_into_bar <= 60.0 else 10.0
                        print(f"[{BOT_MODE}] Candle {target_closed_sec} waiting for finalized Binance bar ({sec_into_bar:.1f}s/{max_retry_age}s), retrying in {retry_sleep:.1f}s...")
                        sys.stdout.flush()
                        await asyncio.sleep(retry_sleep)
                        continue
                    else:
                        print(f"[{BOT_MODE}] WARNING: Candle {target_closed_sec} exceeded max retry window ({sec_into_bar:.1f}s/{max_retry_age}s), advancing.")
                        sys.stdout.flush()
                        last_candle_time = max(last_candle_time, target_closed_sec)
                        if BOT_MODE == "SOL":
                            try:
                                from engine.telegram import send_telegram_message
                                await send_telegram_message(
                                    f"⚠️ <b>[SOL 4H] Mất dữ liệu nến đóng quá {int(max_retry_age // 60)} phút!</b>\n"
                                    f"Bot đã vượt qua cửa sổ chờ nến {target_closed_sec}. Lớp đối soát ngược Supertrend sẽ tự bảo vệ ở lần đóng nến kế tiếp."
                                )
                            except Exception:
                                pass

            now_ts = int(time.time())
            if now_ts - last_manage_time >= 30:
                last_manage_time = now_ts
                try:
                    await trader_instance.manage_open_trades()
                except Exception as e_m:
                    print(f"[{BOT_MODE}] manage_open_trades warning: {e_m}", flush=True)
                if mirror_trader.exchange.api_key and mirror_trader.exchange.secret_key:
                    try:
                        await mirror_trader.manage_open_trades()
                    except Exception as e_m2:
                        print(f"[{BOT_MODE}] [NICK 2] manage_open_trades warning: {e_m2}", flush=True)

            if now_ts - last_heartbeat_time >= 15:
                last_heartbeat_time = now_ts
                ohlcv = await trader_instance.exchange.fetch_ohlcv(symbol, interval, limit=2)
                if ohlcv and len(ohlcv) >= 1:
                    print(f"REST Polling {symbol} {interval} alive, latest close: {ohlcv[-1][4]}")
                    sys.stdout.flush()

            # Tính chính xác thời gian ngủ để thức dậy đúng mốc +1.50s của cây nến kế tiếp
            now_srv_ms = int(time.time() * 1000) + clock_offset_ms
            sec_into_bar = (now_srv_ms / 1000.0) - ((now_srv_ms // 1000 // loop_interval) * loop_interval)
            sec_to_next_trigger = (loop_interval - sec_into_bar) + 1.5
            await asyncio.sleep(min(8.0, max(0.2, sec_to_next_trigger)))
                
        except Exception as e:
            print(f"REST Polling error: {e}. Resetting session & retrying in 3s...")
            sys.stdout.flush()
            await trader_instance.exchange.reset_session()
            await asyncio.sleep(3)
