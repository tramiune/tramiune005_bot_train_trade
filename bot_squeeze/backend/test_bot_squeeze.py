"""Exhaustive Verification Suite for bot-squeeze (27-Coin 12H Volatility Squeeze · Gói B)."""
import asyncio
import os
import sys
import numpy as np
import pandas as pd

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.abspath(os.path.join(BACKEND_DIR, "..", ".."))
sys.path.insert(0, BACKEND_DIR)

from engine.exchange import SqueezeBinanceFutures
from engine.strategy_squeeze_12h import (
    EXCLUDED_LIVE_COINS,
    SCAN_30_COINS,
    TRADABLE_27_COINS,
    TRADABLE_27_SET,
    assert_tradable_symbol,
    evaluate_coin_12h,
    evaluate_universe_wave,
)
from engine.trader import _raw_klines_to_df


def test_1_safety_firewall():
    print("[TEST 1] Safety Firewall (Hard-block SOL/LINK/XRP & unknown coins)...")
    assert len(SCAN_30_COINS) == 30
    assert len(TRADABLE_27_COINS) == 27
    for bad in ("SOLUSDT", "LINKUSDT", "XRPUSDT", "SOL/USDT", "LINK/USDT:USDT", "XRP/USDT", "PEPEUSDT", ""):
        blocked = False
        try:
            assert_tradable_symbol(bad)
        except RuntimeError:
            blocked = True
        assert blocked, f"FIREWALL BREACH: {bad} was NOT blocked!"

    for good in TRADABLE_27_COINS:
        assert assert_tradable_symbol(good) == good

    # Wave aggregator: SOL + LINK + ETH break Don30 LONG -> breadth=3, ONLY ETH is tradable!
    mock_res = {s: {"ready": True, "is_squeezed": False, "raw_side": "NONE", "final_side": "NONE"} for s in SCAN_30_COINS}
    for s in ("SOLUSDT", "LINKUSDT", "ETHUSDT"):
        mock_res[s] = {"ready": True, "is_squeezed": True, "raw_side": "LONG", "taker_pass": True, "final_side": "LONG"}
    w = evaluate_universe_wave(mock_res, min_breadth=2)
    assert len(w["waves"]) == 1
    assert w["waves"][0]["raw_breadth"] == 3
    assert w["waves"][0]["tradable_symbols"] == ["ETHUSDT"]
    assert set(w["waves"][0]["excluded_skipped"]) == {"SOLUSDT", "LINKUSDT"}
    print("   PASS! Firewall hard-blocks SOL/LINK/XRP while preserving 30-coin Breadth.\n")


def test_2_backtest_parity():
    print("[TEST 2] 100% Signal Parity vs Audited Backtest (local 1m -> 12H closed bars)...")
    data_dir = os.path.join(REPO_DIR, "data", "futures_um")
    cases = [
        # (sym, closed_bar_open_utc, expected_raw, expected_final)
        ("ETHUSDT", "2023-01-04 00:00:00", "LONG", "LONG"),   # bar close = 2023-01-04 12:00 UTC (19:00 VN)
        ("BTCUSDT", "2025-05-08 00:00:00", "LONG", "LONG"),   # bar close = 2025-05-08 12:00 UTC (19:00 VN)
        ("UNIUSDT", "2025-12-01 00:00:00", "SHORT", "SHORT"), # bar close = 2025-12-01 12:00 UTC (19:00 VN)
    ]
    for sym, bar_open_str, exp_raw, exp_final in cases:
        p = os.path.join(data_dir, f"{sym}_1m.npz")
        if not os.path.exists(p):
            print(f"   SKIP {sym} (no local npz)")
            continue
        z = np.load(p)
        t1 = z["time"].astype(np.int64)
        b = (t1 // 43200) * 43200
        df = pd.DataFrame({
            "b": b, "o": z["open"].astype(np.float64), "h": z["high"].astype(np.float64),
            "l": z["low"].astype(np.float64), "c": z["close"].astype(np.float64),
            "v": z["volume"].astype(np.float64), "tb": z["taker_buy_volume"].astype(np.float64),
        })
        g = df.groupby("b", sort=True)
        d12 = pd.DataFrame({
            "timestamp": g["b"].first().index.to_numpy(dtype=np.int64) * 1000,
            "open": g["o"].first().to_numpy(), "high": g["h"].max().to_numpy(),
            "low": g["l"].min().to_numpy(), "close": g["c"].last().to_numpy(),
            "volume": g["v"].sum().to_numpy(), "taker_buy_vol": g["tb"].sum().to_numpy(),
            "n": g.size().to_numpy(),
        })
        d12 = d12[d12["n"] == 720].drop(columns="n").reset_index(drop=True)
        target_ms = int(pd.Timestamp(bar_open_str, tz="UTC").timestamp() * 1000)
        sub = d12[d12["timestamp"] <= target_ms].tail(199).reset_index(drop=True)
        assert int(sub["timestamp"].iloc[-1]) == target_ms
        res = evaluate_coin_12h(sub)
        assert res["ready"] is True
        assert res["raw_side"] == exp_raw, f"{sym}: got raw={res['raw_side']}, expected {exp_raw} ({res})"
        assert res["final_side"] == exp_final, f"{sym}: got final={res['final_side']}, expected {exp_final} ({res})"
        print(f"   PASS {sym} @ {bar_open_str} UTC: {res['final_side']} | BBW={res['bbw_prev']}<=q15={res['bbw_q15']} | Vol={res['vrat']}x | TBR={res['tbr_pct']}%")
    print()


async def test_3_live_binance_markets_and_radar():
    print("[TEST 3] Live Binance Public Markets Resolution (ALL 27 Tradable Coins + 30-Coin 12H Radar)...")
    ex = SqueezeBinanceFutures(api_key="", secret_key="")
    try:
        await ex.load_markets()
        marks = await ex.fetch_all_mark_prices()
        for sym in TRADABLE_27_COINS:
            ccxt_sym = ex.resolve_ccxt_symbol(sym)
            assert ccxt_sym in ex.exchange.markets, f"Missing CCXT market for {sym} -> {ccxt_sym}"
            min_amt, min_cost = ex.get_symbol_limits(sym)
            mp = marks.get(sym, 0.0)
            assert mp > 0, f"No mark price for {sym}"
            # Verify precision formatting works for a $300 notional order on EVERY coin!
            qty = 300.0 / mp
            fmt_qty = float(ex.exchange.amount_to_precision(ccxt_sym, qty))
            fmt_sl = float(ex.exchange.price_to_precision(ccxt_sym, mp * 0.985))
            fmt_tp = float(ex.exchange.price_to_precision(ccxt_sym, mp * 1.225))
            assert fmt_qty > 0 and fmt_sl > 0 and fmt_tp > 0
            assert fmt_qty * mp >= min_cost * 0.95, f"{sym} min_cost check failed"
        print(f"   PASS! All 27 tradable coins (including 1000SHIBUSDT -> {ex.resolve_ccxt_symbol('1000SHIBUSDT')}) resolved & formatted cleanly!")

        # Also test async firewall refusal on exchange methods BEFORE network call
        for bad in ("SOLUSDT", "LINKUSDT", "XRPUSDT"):
            for coro in (
                ex.execute_live_trade(bad, "LONG", 1.0, 10),
                ex.close_symbol_position(bad),
                ex.cancel_symbol_orders(bad),
                ex.place_conditional_order(bad, "STOP_MARKET", "LONG", 1.0, 100.0),
            ):
                caught = False
                try:
                    await coro
                except RuntimeError:
                    caught = True
                assert caught, f"Exchange method did not block {bad}!"

        # Live 30-coin 12H fetch + evaluate
        sem = asyncio.Semaphore(6)
        async def _scan(sym):
            async with sem:
                raw = await ex.fetch_12h_klines_raw(sym, limit=200)
            df = _raw_klines_to_df(raw).iloc[:-1].reset_index(drop=True)
            return sym, evaluate_coin_12h(df)
        pairs = await asyncio.gather(*[_scan(s) for s in SCAN_30_COINS])
        res_map = dict(pairs)
        w = evaluate_universe_wave(res_map, min_breadth=2)
        assert w["scanned_ready"] == 30, f"Expected 30/30 coins ready, got {w['scanned_ready']}"
        print(
            f"   PASS! Live 30-coin 12H Radar: 30/30 ready | Squeezed(BBW<=q15)={w['squeezed_count']} "
            f"({', '.join(w['squeezed_coins'][:6])}{'...' if w['squeezed_count']>6 else ''}) | "
            f"Last closed raw Don30: L={w['raw_long_count']} / S={w['raw_short_count']}\n"
        )
    finally:
        await ex.close()


async def test_4_atomic_sl_fail_emergency_close():
    print("[TEST 4] Atomic SL-Failure Emergency Close & TP Fallback Simulation...")
    ex = SqueezeBinanceFutures(api_key="DUMMY_KEY", secret_key="DUMMY_SEC")
    ex.is_hedge_mode = False
    await ex.load_markets()

    calls = []
    closed_emergency = []

    async def fake_set_margin(*a, **kw): return None
    async def fake_set_lev(*a, **kw): return None
    async def fake_mark(sym): return 2000.0
    async def fake_close(sym):
        closed_emergency.append(sym)
        return 2000.0

    # Case A: Entry succeeds, STOP_MARKET fails 3x -> MUST emergency-close ETHUSDT!
    async def fake_create_sl_fail(sym, typ, side, amt, price=None, params=None):
        calls.append((sym, typ, side, amt, price))
        if typ == "market":
            return {"id": "E1", "average": 2000.0}
        if typ == "STOP_MARKET":
            raise Exception("Simulated Binance SL error")
        return {"id": "T1"}

    ex.exchange.set_margin_mode = fake_set_margin
    ex.exchange.set_leverage = fake_set_lev
    ex.fetch_mark_price = fake_mark
    ex.close_symbol_position = fake_close
    ex.exchange.create_order = fake_create_sl_fail

    res = await ex.execute_live_trade("ETHUSDT", "LONG", 0.5, 15, sl_pct=0.015, tp_pct=0.225)
    assert res is None, "Must return None when SL fails!"
    assert closed_emergency == ["ETHUSDT"], f"Emergency close NOT triggered! {closed_emergency}"
    assert sum(1 for c in calls if c[1] == "STOP_MARKET") == 3

    # Case B: Entry + SL succeed, TAKE_PROFIT (Limit) fails 3x -> MUST fallback to TAKE_PROFIT_MARKET!
    calls.clear(); closed_emergency.clear()
    async def fake_create_tp_fb(sym, typ, side, amt, price=None, params=None):
        calls.append((sym, typ, side, amt, price, params))
        if typ == "market": return {"id": "E2", "average": 2000.0}
        if typ == "STOP_MARKET": return {"id": "S2"}
        if typ == "TAKE_PROFIT": raise Exception("Simulated Limit TP reject")
        if typ == "TAKE_PROFIT_MARKET": return {"id": "TP_MKT_2"}
        return {"id": "X"}

    ex.exchange.create_order = fake_create_tp_fb
    res2 = await ex.execute_live_trade("ETHUSDT", "LONG", 0.5, 15, sl_pct=0.015, tp_pct=0.225)
    assert res2 is not None and res2["tp_placed"] is True
    assert res2["tp_type"] == "TAKE_PROFIT_MARKET"
    assert abs(res2["sl_price"] - 1970.0) < 0.1
    assert abs(res2["tp_price"] - 2450.0) < 0.1
    assert closed_emergency == []

    # Case C: Happy path — Entry + SL + TAKE_PROFIT (Limit) all succeed!
    calls.clear()
    async def fake_create_ok(sym, typ, side, amt, price=None, params=None):
        calls.append((sym, typ, side, amt, price, params))
        if typ == "market": return {"id": "E3", "average": 2000.0}
        if typ == "STOP_MARKET": return {"id": "S3"}
        if typ == "TAKE_PROFIT": return {"id": "TP_LIM_3"}
        return {"id": "X"}

    ex.exchange.create_order = fake_create_ok
    res3 = await ex.execute_live_trade("ETHUSDT", "SHORT", 0.5, 15, sl_pct=0.015, tp_pct=0.225)
    assert res3 is not None and res3["tp_type"] == "TAKE_PROFIT (LIMIT)"
    assert abs(res3["sl_price"] - 2030.0) < 0.1
    assert abs(res3["tp_price"] - 1550.0) < 0.1
    assert res3["tp_trigger_price"] > res3["tp_price"]  # SHORT trigger slightly ABOVE limit TP!
    await ex.close()
    print("   PASS! Emergency close, TP fallback, and SHORT/LONG SL/TP math 100% verified!\n")


async def main():
    test_1_safety_firewall()
    test_2_backtest_parity()
    await test_3_live_binance_markets_and_radar()
    await test_4_atomic_sl_fail_emergency_close()
    print("ALL 4 VERIFICATION SUITES PASSED 100%!")


if __name__ == "__main__":
    asyncio.run(main())
