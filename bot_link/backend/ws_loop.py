"""Independent Binance Server-Clock Synchronized 30m Candle Loop for bot-link."""
import asyncio
import os
import sys
import time
import httpx

from engine.strategy_link_30m import LOOP_INTERVAL_SEC, SYMBOL, SYMBOL_RAW, TIMEFRAME
from engine.telegram import send_telegram_message
from engine.trader import LinkTradingEngine

trader_instance = LinkTradingEngine(account_id=1, account_label="NICK 1")

_acc2_key = os.getenv("BINANCE_API_KEY_2", "").strip()
_acc2_sec = os.getenv("BINANCE_SECRET_KEY_2", "").strip()
_acc2_label = os.getenv("ACCOUNT_2_LABEL", "NICK 2 — CHỊ").strip() or "NICK 2 — CHỊ"
mirror_trader = LinkTradingEngine(
    account_id=2,
    account_label=_acc2_label,
    api_key=_acc2_key,
    secret_key=_acc2_sec,
)
trader_instance.mirror_trader = mirror_trader


async def verify_futures_source():
    try:
        mine = await trader_instance.exchange.fetch_ohlcv(TIMEFRAME, limit=4, fresh=True)
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                "https://fapi.binance.com/fapi/v1/klines",
                params={"symbol": SYMBOL_RAW, "interval": TIMEFRAME, "limit": 4},
            )
            fut = resp.json()
        truth = {int(k[0]): [float(x) for x in k[1:5]] for k in fut}
        closed = [(int(k[0]), [float(x) for x in k[1:5]]) for k in mine[:-1]]
        if closed and all(truth.get(t) == v for t, v in closed):
            print(f"[LINK 30m] DATA SOURCE VERIFIED: {SYMBOL} matches Binance USD-M Futures.", flush=True)
        else:
            print(f"[LINK 30m] DATA SOURCE MISMATCH for {SYMBOL}!", flush=True)
            await send_telegram_message(f"⚠️ [LINK 30m] Dữ liệu nến {SYMBOL} KHÔNG khớp Binance Futures!")
    except Exception as e:
        print(f"[LINK 30m] Source check warning: {e}", flush=True)


async def _sync_clock_offset_ms() -> int:
    try:
        t0 = int(time.time() * 1000)
        srv = await trader_instance.exchange.exchange.fapiPublicGetTime()
        t1 = int(time.time() * 1000)
        srv_ms = int(srv.get("serverTime", (t0 + t1) // 2))
        offset = srv_ms - ((t0 + t1) // 2)
        if abs(offset) < 60_000:
            return offset
    except Exception as e:
        print(f"[LINK 30m] Clock sync warning: {e}")
        await trader_instance.exchange.reset_session()
    return 0


async def link_30m_loop():
    print(f"[LINK 30m] Initializing standalone loop for {SYMBOL} {TIMEFRAME} (starts STOPPED)...")
    await verify_futures_source()

    # Xác minh sẵn Hedge Mode cho cả Nick 1 & Nick 2 ngay lúc khởi động (tách khối độc lập)
    try:
        if trader_instance.exchange.has_credentials:
            await trader_instance.exchange.ensure_hedge_mode_known()
            print(
                f"[LINK 30m] Nick 1 hedge_mode={trader_instance.exchange.is_hedge_mode} "
                f"(verified={trader_instance.exchange._hedge_mode_verified})",
                flush=True,
            )
    except Exception as e_hm1:
        print(f"[LINK 30m] Nick 1 startup hedge_mode check warning: {e_hm1}", flush=True)

    try:
        if mirror_trader.exchange.has_credentials:
            await mirror_trader.exchange.ensure_hedge_mode_known()
            print(
                f"[LINK 30m] Nick 2 hedge_mode={mirror_trader.exchange.is_hedge_mode} "
                f"(verified={mirror_trader.exchange._hedge_mode_verified})",
                flush=True,
            )
    except Exception as e_hm2:
        print(f"[LINK 30m] Nick 2 startup hedge_mode check warning: {e_hm2}", flush=True)
    try:
        await trader_instance.refresh_live_indicators()
    except Exception as e:
        print(f"[LINK 30m] Initial indicator warmup warning: {e}")

    clock_offset_ms = await _sync_clock_offset_ms()
    last_clock_sync = time.time()
    now_init_sec = int((time.time() * 1000 + clock_offset_ms) // 1000)
    last_candle_time = ((now_init_sec // LOOP_INTERVAL_SEC) - 1) * LOOP_INTERVAL_SEC
    last_manage_time = 0.0
    max_retry_age = 180.0

    print(f"[LINK 30m] Clock offset={clock_offset_ms:+d}ms | Initialized last_candle_time={last_candle_time}")
    sys.stdout.flush()

    while True:
        try:
            now_wall = time.time()
            if now_wall - last_clock_sync >= 1800:
                clock_offset_ms = await _sync_clock_offset_ms()
                last_clock_sync = now_wall

            now_srv_ms = int(now_wall * 1000) + clock_offset_ms
            current_bucket_sec = (now_srv_ms // 1000 // LOOP_INTERVAL_SEC) * LOOP_INTERVAL_SEC
            target_closed_sec = current_bucket_sec - LOOP_INTERVAL_SEC
            sec_into_bar = (now_srv_ms / 1000.0) - current_bucket_sec

            if target_closed_sec > last_candle_time:
                if sec_into_bar < 1.5:
                    await asyncio.sleep(1.5 - sec_into_bar)
                    now_srv_ms = int(time.time() * 1000) + clock_offset_ms
                    sec_into_bar = (now_srv_ms / 1000.0) - current_bucket_sec

                ok = await trader_instance.on_candle_closed(expected_open_ms=target_closed_sec * 1000)
                if ok:
                    last_candle_time = max(last_candle_time, target_closed_sec)
                elif sec_into_bar <= max_retry_age:
                    await asyncio.sleep(1.5)
                    continue
                else:
                    last_candle_time = max(last_candle_time, target_closed_sec)

            if now_wall - last_manage_time >= 15.0:
                last_manage_time = now_wall
                try:
                    await trader_instance.manage_open_trades()
                except Exception as e_m:
                    print(f"[LINK 30m] manage_open_trades warning: {e_m}", flush=True)
                if mirror_trader.exchange.has_credentials:
                    try:
                        await mirror_trader.manage_open_trades()
                    except Exception as e_m2:
                        print(f"[LINK 30m] [NICK 2] manage_open_trades warning: {e_m2}", flush=True)

            now_srv_ms = int(time.time() * 1000) + clock_offset_ms
            sec_into_bar = (now_srv_ms / 1000.0) - ((now_srv_ms // 1000 // LOOP_INTERVAL_SEC) * LOOP_INTERVAL_SEC)
            sec_to_next = (LOOP_INTERVAL_SEC - sec_into_bar) + 1.5
            await asyncio.sleep(min(8.0, max(0.3, sec_to_next)))
        except asyncio.CancelledError:
            break
        except Exception as e:
            print(f"[LINK 30m] Loop error: {e}. Retrying in 3s...")
            await trader_instance.exchange.reset_session()
            await asyncio.sleep(3.0)
