"""Independent Binance Server-Clock Synchronized 12H Candle Loop for bot-squeeze (27 Coins)."""
import asyncio
import os
import sys
import time

from engine.strategy_squeeze_12h import LOOP_INTERVAL_SEC, SCAN_30_COINS, TRADABLE_27_COINS
from engine.trader import SqueezeTradingEngine

trader_instance = SqueezeTradingEngine(account_id=1, account_label="NICK 1")

_acc2_key = os.getenv("BINANCE_API_KEY_2", "").strip()
_acc2_sec = os.getenv("BINANCE_SECRET_KEY_2", "").strip()
_acc2_label = os.getenv("ACCOUNT_2_LABEL", "NICK 2 — CHỊ").strip() or "NICK 2 — CHỊ"
mirror_trader = SqueezeTradingEngine(
    account_id=2,
    account_label=_acc2_label,
    api_key=_acc2_key,
    secret_key=_acc2_sec,
)
trader_instance.mirror_trader = mirror_trader


async def _sync_clock_offset_ms() -> int:
    try:
        t0 = int(time.time() * 1000)
        srv_ms = await trader_instance.exchange.fetch_server_time_ms()
        t1 = int(time.time() * 1000)
        offset = srv_ms - ((t0 + t1) // 2)
        if abs(offset) < 60_000:
            return offset
    except Exception as e:
        print(f"[SQUEEZE 12H] Clock sync warning: {e}", flush=True)
        await trader_instance.exchange.reset_public_session()
    return 0


async def squeeze_12h_loop():
    print(
        f"[SQUEEZE 12H] Initializing standalone 12H Squeeze Bot "
        f"(Scan={len(SCAN_30_COINS)} coins, Trade={len(TRADABLE_27_COINS)} coins, Excluded=SOL/LINK/XRP)...",
        flush=True,
    )
    # Initialize Nick 1 and Nick 2 in separate blocks so a transient error on one never blocks the other
    try:
        await trader_instance.exchange.load_markets()
        if trader_instance.exchange.has_credentials:
            await trader_instance.exchange.ensure_hedge_mode_known()
            print(
                f"[SQUEEZE 12H] Nick 1 ready: markets={len(trader_instance.exchange.exchange.markets or {})}, "
                f"hedge_mode={trader_instance.exchange.is_hedge_mode}",
                flush=True,
            )
    except Exception as e:
        print(f"[SQUEEZE 12H] Nick 1 startup init warning: {e}", flush=True)

    if mirror_trader.exchange.has_credentials:
        try:
            await mirror_trader.exchange.load_markets()
            await mirror_trader.exchange.ensure_hedge_mode_known()
            print(
                f"[SQUEEZE 12H] Nick 2 ready: markets={len(mirror_trader.exchange.exchange.markets or {})}, "
                f"hedge_mode={mirror_trader.exchange.is_hedge_mode}",
                flush=True,
            )
        except Exception as e:
            print(f"[SQUEEZE 12H] Nick 2 startup init warning: {e}", flush=True)

    # Initial read-only radar warmup for Dashboard (does NOT fire trades on old bar)
    try:
        ok, _, summary = await trader_instance.scan_universe_12h(expected_open_ms=None)
        if ok and summary:
            print(
                f"[SQUEEZE 12H] Initial radar ready: {summary['scanned_ready']}/30 coins | "
                f"Squeezed(BBW<=q15)={summary['squeezed_count']} | "
                f"Last closed raw Don30: L={summary['raw_long_count']} / S={summary['raw_short_count']}",
                flush=True,
            )
    except Exception as e:
        print(f"[SQUEEZE 12H] Initial radar warmup warning: {e}", flush=True)

    clock_offset_ms = await _sync_clock_offset_ms()
    last_clock_sync = time.time()
    now_init_ms = int(time.time() * 1000) + clock_offset_ms
    init_bucket_sec = (now_init_ms // 1000 // LOOP_INTERVAL_SEC) * LOOP_INTERVAL_SEC
    init_sec_into_bar = (now_init_ms / 1000.0) - init_bucket_sec
    # If restarted right after a 12H boundary (<= 30s), still evaluate the just-closed bar
    # (DB dedup in SqueezeTrade guarantees zero duplicate orders if already traded).
    if init_sec_into_bar <= 30.0:
        last_candle_time = init_bucket_sec - 2 * LOOP_INTERVAL_SEC
    else:
        last_candle_time = init_bucket_sec - LOOP_INTERVAL_SEC
    last_manage_time = 0.0
    max_retry_age = 300.0

    print(
        f"[SQUEEZE 12H] Clock offset={clock_offset_ms:+d}ms | Initialized last_candle_time={last_candle_time} "
        f"(sec_into_bar={init_sec_into_bar:.1f}s)",
        flush=True,
    )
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
                if sec_into_bar < 2.0:
                    await asyncio.sleep(2.0 - sec_into_bar)
                    now_srv_ms = int(time.time() * 1000) + clock_offset_ms
                    sec_into_bar = (now_srv_ms / 1000.0) - current_bucket_sec

                ok = await trader_instance.on_candle_closed(
                    expected_open_ms=target_closed_sec * 1000,
                    sec_into_bar=sec_into_bar,
                )
                if ok:
                    last_candle_time = max(last_candle_time, target_closed_sec)
                elif sec_into_bar <= max_retry_age:
                    await asyncio.sleep(2.0)
                    continue
                else:
                    trader_instance.log(
                        f"Quá thời gian chờ nến 12H {target_closed_sec} chốt đủ coin -> bỏ qua chu kỳ này.",
                        "WARNING",
                    )
                    last_candle_time = max(last_candle_time, target_closed_sec)

            if now_wall - last_manage_time >= 20.0:
                last_manage_time = now_wall
                try:
                    await trader_instance.manage_open_trades()
                except Exception as e_m:
                    print(f"[SQUEEZE 12H] manage_open_trades warning: {e_m}", flush=True)
                if mirror_trader.exchange.has_credentials:
                    try:
                        await mirror_trader.manage_open_trades()
                    except Exception as e_m2:
                        print(f"[SQUEEZE 12H] [NICK 2] manage_open_trades warning: {e_m2}", flush=True)

            now_srv_ms = int(time.time() * 1000) + clock_offset_ms
            sec_into_bar = (now_srv_ms / 1000.0) - ((now_srv_ms // 1000 // LOOP_INTERVAL_SEC) * LOOP_INTERVAL_SEC)
            sec_to_next = (LOOP_INTERVAL_SEC - sec_into_bar) + 2.0
            await asyncio.sleep(min(10.0, max(0.5, sec_to_next)))
        except asyncio.CancelledError:
            break
        except Exception as e:
            print(f"[SQUEEZE 12H] Loop error: {e}. Retrying in 5s...", flush=True)
            await asyncio.sleep(5.0)
