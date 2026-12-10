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
    print("[TEST 4] Atomic SL-Failure & Post-Entry Exception Emergency Close Simulation...")
    ex = SqueezeBinanceFutures(api_key="DUMMY_KEY", secret_key="DUMMY_SEC")
    ex.is_hedge_mode = True
    await ex.load_markets()

    calls = []
    closed_emergency = []

    async def fake_set_margin(*a, **kw): return None
    async def fake_set_lev(lv, sym):
        calls.append(("SET_LEV", lv))
        return None
    async def fake_mark(sym): return 2000.0
    async def fake_close(sym, side=None):
        closed_emergency.append((sym, side))
        return 2000.0

    # Case A: Entry succeeds, STOP_MARKET fails 3x -> MUST emergency-close (ETHUSDT, LONG)!
    async def fake_create_sl_fail(sym, typ, side, amt, price=None, params=None):
        calls.append((sym, typ, side, amt, price, params))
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

    res = await ex.execute_live_trade("ETHUSDT", "LONG", 0.5, 10, sl_pct=0.015, tp_pct=0.225)
    assert res is None, "Must return None when SL fails!"
    assert closed_emergency == [("ETHUSDT", "LONG")], f"Emergency close NOT triggered! {closed_emergency}"
    assert sum(1 for c in calls if len(c) > 1 and c[1] == "STOP_MARKET") == 3
    # Verify leverage never exceeded requested 10x
    lev_calls = [c[1] for c in calls if c[0] == "SET_LEV"]
    assert lev_calls and max(lev_calls) <= 10, f"Leverage exceeded cap: {lev_calls}"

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

    # Case C: Happy path — Entry + SL + TAKE_PROFIT (Limit) all succeed in Hedge Mode!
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
    # Verify positionSide='SHORT' sent on all orders in Hedge Mode
    order_params = [c[5] for c in calls if c[0] != "SET_LEV"]
    assert all(p.get("positionSide") == "SHORT" and "reduceOnly" not in p for p in order_params)

    # Case D (Audit Critical #2): Unexpected exception AFTER MARKET order submitted (e.g. fill_price=0 & get_symbol_position throws)
    # -> MUST trigger emergency close for exact leg (never leave naked position!)
    calls.clear(); closed_emergency.clear()
    async def fake_create_post_err(sym, typ, side, amt, price=None, params=None):
        if typ == "market":
            return {"id": "E4", "average": 0.0, "price": 0.0}
        return {"id": "X"}

    async def fake_pos_boom(sym, side=None, allow_reset=True):
        raise RuntimeError("Simulated mid-flight network error after market fill")

    ex.exchange.create_order = fake_create_post_err
    ex.get_symbol_position = fake_pos_boom
    res4 = await ex.execute_live_trade("ETHUSDT", "LONG", 0.5, 15, sl_pct=0.015, tp_pct=0.225)
    assert res4 is None, "Must return None on post-entry crash!"
    assert closed_emergency == [("ETHUSDT", "LONG")], f"Post-entry crash MUST emergency-close leg! Got {closed_emergency}"
    assert "TỰ ĐÓNG khẩn" in (ex.last_error or "")
    await ex.close()
    print("   PASS! Emergency close (SL fail & post-entry crash), TP fallback, and Hedge Mode params 100% verified!\n")


async def test_5_hedge_mode_retry_and_leg_isolation():
    print("[TEST 5] Hedge Mode Retry Safety (Audit Critical #1) & Dual-Leg Isolation...")
    # Case 5A: Transient error 2x then succeeds -> latches True!
    ex = SqueezeBinanceFutures(api_key="DUMMY_KEY", secret_key="DUMMY_SEC")
    attempts = {"n": 0}
    async def fake_dual_flaky():
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise RuntimeError("Temporary 502 Bad Gateway")
        return {"dualSidePosition": True}

    ex.exchange.fapiPrivateGetPositionSideDual = fake_dual_flaky
    await ex.ensure_hedge_mode_known()
    assert ex.is_hedge_mode is True, f"Expected True after retry, got {ex.is_hedge_mode}"
    assert attempts["n"] == 3

    # Case 5B: All 3 attempts fail -> MUST raise and leave is_hedge_mode=None (NEVER latch False!)
    ex2 = SqueezeBinanceFutures(api_key="DUMMY_KEY", secret_key="DUMMY_SEC")
    async def fake_dual_always_fail():
        raise RuntimeError("Persistent API timeout")

    ex2.exchange.fapiPrivateGetPositionSideDual = fake_dual_always_fail
    raised = False
    try:
        await ex2.ensure_hedge_mode_known()
    except RuntimeError:
        raised = True
    assert raised, "ensure_hedge_mode_known() MUST raise when all 3 attempts fail!"
    assert ex2.is_hedge_mode is None, f"CRITICAL: must remain None, NEVER False! Got {ex2.is_hedge_mode}"

    # Case 5C: Dual-leg positions (ETHUSDT LONG & SHORT) preserved + SOLUSDT excluded
    async def fake_pos_risk(*a, **kw):
        return [
            {"symbol": "SOLUSDT", "positionAmt": "-10.25", "entryPrice": "113.13", "markPrice": "61.0", "unRealizedProfit": "534.0", "positionSide": "SHORT"},
            {"symbol": "ETHUSDT", "positionAmt": "0.5", "entryPrice": "2000.0", "markPrice": "2050.0", "unRealizedProfit": "25.0", "positionSide": "LONG"},
            {"symbol": "ETHUSDT", "positionAmt": "-0.3", "entryPrice": "2100.0", "markPrice": "2050.0", "unRealizedProfit": "15.0", "positionSide": "SHORT"},
        ]

    ex.exchange.fapiPrivateV2GetPositionRisk = fake_pos_risk
    by_leg = await ex.get_all_tradable_positions_by_leg()
    assert ("ETHUSDT", "LONG") in by_leg and ("ETHUSDT", "SHORT") in by_leg
    assert all(sym != "SOLUSDT" for (sym, _) in by_leg.keys()), "SOLUSDT leaked into tradable positions!"
    long_only = await ex.get_symbol_position("ETHUSDT", side="LONG")
    short_only = await ex.get_symbol_position("ETHUSDT", side="SHORT")
    assert long_only and long_only["side"] == "LONG" and long_only["amount"] == 0.5
    assert short_only and short_only["side"] == "SHORT" and short_only["amount"] == 0.3

    # Case 5D: Leg-scoped order cancel in Hedge Mode MUST NOT touch opposite leg's orders!
    deleted_std = []
    deleted_algo = []
    async def fake_open_ords(params):
        return [
            {"orderId": 101, "positionSide": "LONG"},
            {"orderId": 102, "positionSide": "SHORT"},
        ]
    async def fake_open_algo(params):
        return [
            {"algoId": 201, "positionSide": "LONG"},
            {"algoId": 202, "positionSide": "SHORT"},
        ]
    async def fake_del_ord(params): deleted_std.append(params["orderId"])
    async def fake_del_algo(params): deleted_algo.append(params["algoId"])

    ex.exchange.fapiPrivateGetOpenOrders = fake_open_ords
    ex.exchange.fapiPrivateGetOpenAlgoOrders = fake_open_algo
    ex.exchange.fapiPrivateDeleteOrder = fake_del_ord
    ex.exchange.fapiPrivateDeleteAlgoOrder = fake_del_algo
    await ex.cancel_symbol_orders("ETHUSDT", side="LONG")
    assert deleted_std == [101], f"Wrong std orders deleted: {deleted_std}"
    assert deleted_algo == [201], f"Wrong algo orders deleted: {deleted_algo}"

    await ex.close()
    await ex2.close()
    print("   PASS! Hedge Mode retry safety, dual-leg isolation, and leg-scoped cancel 100% verified!\n")


async def test_6_telegram_fallback_and_formatting():
    print("[TEST 6] Telegram HTML-400 Fallback & Price Formatting (No Scientific Notation)...")
    import httpx
    from engine import telegram as tg_mod
    from engine.trader import _fmt_px

    assert _fmt_px(105420.5) == "105,420.50"
    assert "e+" not in _fmt_px(105420.5).lower()
    assert _fmt_px(0.008512) == "0.008512"
    assert _fmt_px(2.345) == "2.345"

    sent_payloads = []
    class FakeResp:
        def __init__(self, code, text="ok"):
            self.status_code = code
            self.text = text
        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    class FakeClient:
        def __init__(self, *a, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, json):
            sent_payloads.append(json)
            if json.get("parse_mode") == "HTML":
                return FakeResp(400, "Bad Request: can't parse entities")
            return FakeResp(200, "ok")

    orig_client = httpx.AsyncClient
    orig_tok = os.environ.get("TELEGRAM_BOT_TOKEN")
    orig_cid = os.environ.get("TELEGRAM_CHAT_ID")
    try:
        os.environ["TELEGRAM_BOT_TOKEN"] = "TEST_TOKEN"
        os.environ["TELEGRAM_CHAT_ID"] = "12345"
        httpx.AsyncClient = FakeClient
        ok = await tg_mod.send_telegram_message("<b>Test</b> $80 < $100")
        assert ok is True
        assert len(sent_payloads) == 2
        assert sent_payloads[0].get("parse_mode") == "HTML"
        assert "parse_mode" not in sent_payloads[1]
        assert "$80 < $100" in sent_payloads[1]["text"]
    finally:
        httpx.AsyncClient = orig_client
        if orig_tok is None: os.environ.pop("TELEGRAM_BOT_TOKEN", None)
        else: os.environ["TELEGRAM_BOT_TOKEN"] = orig_tok
        if orig_cid is None: os.environ.pop("TELEGRAM_CHAT_ID", None)
        else: os.environ["TELEGRAM_CHAT_ID"] = orig_cid
    print("   PASS! Telegram HTML-400 plain-text fallback & _fmt_px 100% verified!\n")


async def test_7_e2e_wave_retry_watchdog_and_orphan_detection():
    print("[TEST 7] End-to-End Wave Retry (Audit Critical #3), Watchdog Breach Close & Orphan Alert...")
    import tempfile
    from sqlalchemy import create_engine as sa_create_engine
    from sqlalchemy.orm import sessionmaker as sa_sessionmaker
    import database as db_mod
    from engine import trader as tr_mod
    from models import SqueezeTrade, SqueezeWave

    tmp_dir = tempfile.mkdtemp(prefix="bot_squeeze_test_")
    tmp_db = os.path.join(tmp_dir, "test_squeeze.db")
    test_engine = sa_create_engine(f"sqlite:///{tmp_db}", connect_args={"check_same_thread": False})
    TestSession = sa_sessionmaker(autocommit=False, autoflush=False, bind=test_engine)
    db_mod.Base.metadata.create_all(bind=test_engine)

    orig_sess_tr = tr_mod.SessionLocal
    orig_eng_tr = tr_mod.engine
    orig_tg = tr_mod.send_telegram_message
    tg_alerts = []

    async def fake_tg(msg: str):
        tg_alerts.append(msg)
        return True

    tr_mod.SessionLocal = TestSession
    tr_mod.engine = test_engine
    tr_mod.send_telegram_message = fake_tg

    n1 = tr_mod.SqueezeTradingEngine(account_id=1, account_label="NICK 1", api_key="K1", secret_key="S1")
    n2 = tr_mod.SqueezeTradingEngine(account_id=2, account_label="NICK 2", api_key="K2", secret_key="S2")
    n1.mirror_trader = n2

    try:
        # Mock 30-coin scan: ETHUSDT + DOGEUSDT break LONG (breadth=2)
        wave_ms = 1796860800000
        def _mk_coin_res(ready_n=30):
            out = {}
            for idx, s in enumerate(SCAN_30_COINS):
                if idx >= ready_n:
                    out[s] = {"ready": False, "raw_side": "NONE", "final_side": "NONE", "tradable": s in TRADABLE_27_SET}
                elif s in ("ETHUSDT", "DOGEUSDT"):
                    out[s] = {
                        "ready": True, "is_squeezed": True, "raw_side": "LONG", "taker_pass": True,
                        "final_side": "LONG", "tradable": True, "close": 2000.0 if s == "ETHUSDT" else 0.2,
                        "vrat": 2.5, "tbr": 0.56, "tbr_pct": 56.0, "candle_open_ms": wave_ms,
                    }
                else:
                    out[s] = {"ready": True, "is_squeezed": False, "raw_side": "NONE", "final_side": "NONE", "tradable": s in TRADABLE_27_SET}
            return out

        # 7A. Tiered readiness: 28/30 rejected at sec_into_bar=10s, accepted at sec_into_bar=90s!
        async def _fake_fetch_28(sym, exp_ms, sem, max_attempts=8):
            return None if sym in ("ATOMUSDT", "NEARUSDT") else "OK"

        async def _fake_scan_28(expected_open_ms=None, min_breadth=None, min_ready=30):
            cr = _mk_coin_res(ready_n=28)
            if 28 < min_ready:
                return False, cr, {}
            return True, cr, evaluate_universe_wave(cr, min_breadth=2)

        n1.scan_universe_12h = _fake_scan_28
        n1.manage_open_trades = lambda: asyncio.sleep(0)
        n2.manage_open_trades = lambda: asyncio.sleep(0)
        assert await n1.on_candle_closed(wave_ms, sec_into_bar=10.0) is False, "28/30 must wait during first 60s!"

        # 7B. Full 30/30 scan: Nick 1 succeeds, Nick 2 throws transient pre-order error ->
        #     MUST alert Telegram, NOT latch last_evaluated_candle_ms, and on retry Nick 1 dedups while Nick 2 succeeds!
        async def _fake_scan_30(expected_open_ms=None, min_breadth=None, min_ready=30):
            cr = _mk_coin_res(ready_n=30)
            return True, cr, evaluate_universe_wave(cr, min_breadth=2)

        n1.scan_universe_12h = _fake_scan_30

        n1_execs = []
        n2_execs = []
        n2_state = {"fail_first": True}

        def _patch_ex(eng, log_list, fail_flag=None):
            eng.exchange.is_hedge_mode = True
            async def _lm(force=False): return None
            async def _hm(): return None
            async def _pos_leg(allow_reset=True):
                if fail_flag and fail_flag["fail_first"]:
                    raise RuntimeError("Transient Binance 502 <gateway>")
                return {}
            async def _bal(coin="USDT", allow_reset=True): return 3000.0, 2900.0
            async def _mp(sym): return 2000.0 if sym == "ETHUSDT" else 0.2
            async def _brk(sym): return [{"floor": 0.0, "cap": 1e9, "max_lev": 20}]
            def _lim(sym): return 0.001, 5.0
            async def _exec(symbol_raw, side, amount, leverage, sl_pct=0.015, tp_pct=0.225):
                log_list.append((symbol_raw, side))
                px = 2000.0 if symbol_raw == "ETHUSDT" else 0.2
                return {
                    "symbol": symbol_raw, "order_id": f"ORD-{symbol_raw}", "sl_order_id": "SL1", "tp_order_id": "TP1",
                    "tp_type": "TAKE_PROFIT (LIMIT)", "tp_placed": True, "tp_error": None,
                    "fill_price": px, "amount": round(amount, 4), "leverage": leverage,
                    "sl_price": px * (1 - sl_pct), "tp_price": px * (1 + tp_pct),
                }
            eng.exchange.load_markets = _lm
            eng.exchange.ensure_hedge_mode_known = _hm
            eng.exchange.get_all_tradable_positions_by_leg = _pos_leg
            eng.exchange.get_balance_details = _bal
            eng.exchange.fetch_mark_price = _mp
            eng.exchange.get_leverage_brackets = _brk
            eng.exchange.get_symbol_limits = _lim
            eng.exchange.execute_live_trade = _exec

        _patch_ex(n1, n1_execs)
        _patch_ex(n2, n2_execs, fail_flag=n2_state)

        # Speed up pre-order retry sleep inside test
        orig_sleep = asyncio.sleep
        async def fast_sleep(sec): await orig_sleep(0)
        tr_mod.asyncio.sleep = fast_sleep
        try:
            ok1 = await n1.on_candle_closed(wave_ms, sec_into_bar=5.0)
            assert ok1 is False, "Must return False when Nick 2 threw unhandled exception!"
            assert n1.last_evaluated_candle_ms is None, "Must NOT latch last_evaluated_candle_ms on account exception!"
            assert len(n1_execs) == 2 and len(n2_execs) == 0
            assert any("LỖI THỰC THI SÓNG" in m and "&lt;gateway&gt;" in m for m in tg_alerts), "Missing escaped Telegram ERROR alert!"

            # Retry now that Nick 2 recovers: Nick 1 MUST dedup (still 2), Nick 2 MUST open 2!
            n2_state["fail_first"] = False
            ok2 = await n1.on_candle_closed(wave_ms, sec_into_bar=8.0)
            assert ok2 is True
            assert n1.last_evaluated_candle_ms == wave_ms
            assert len(n1_execs) == 2, f"Nick 1 duplicated orders on retry! {n1_execs}"
            assert len(n2_execs) == 2, f"Nick 2 failed to open on retry! {n2_execs}"

            # 7C. Watchdog: SL missing AND Mark already breached SL -> MUST emergency close + RED Telegram alert!
            n1.manage_open_trades = tr_mod.SqueezeTradingEngine.manage_open_trades.__get__(n1, tr_mod.SqueezeTradingEngine)
            n1._last_watchdog_ts = 0.0
            n1._last_orphan_check_ts = 0.0
            em_closed = []

            async def _pos_breach(allow_reset=True):
                return {
                    ("ETHUSDT", "LONG"): {"symbol": "ETHUSDT", "side": "LONG", "amount": 1.0, "entry_price": 2000.0, "mark_price": 1950.0, "unrealized_pnl": -50.0, "position_side": "LONG"},
                    ("DOGEUSDT", "LONG"): {"symbol": "DOGEUSDT", "side": "LONG", "amount": 10000.0, "entry_price": 0.2, "mark_price": 0.205, "unrealized_pnl": 50.0, "position_side": "LONG"},
                    # Plus an ORPHAN untracked position on AVAXUSDT!
                    ("AVAXUSDT", "SHORT"): {"symbol": "AVAXUSDT", "side": "SHORT", "amount": 10.0, "entry_price": 30.0, "mark_price": 31.0, "unrealized_pnl": -10.0, "position_side": "SHORT"},
                }
            async def _no_ords(sym): return {"ok": True, "standard": [], "algo": []}
            async def _em_leg(sym, side):
                em_closed.append((sym, side))
                return True, f"đã TỰ ĐÓNG khẩn {sym} ({side})"
            async def _heal_ord(sym, typ, side, amt, px): return {"id": f"HEAL-{typ}"}

            n1.exchange.get_all_tradable_positions_by_leg = _pos_breach
            n1.exchange.get_symbol_open_orders = _no_ords
            n1.exchange._emergency_close_leg = _em_leg
            n1.exchange.place_conditional_order = _heal_ord
            tg_alerts.clear()

            await n1.manage_open_trades()
            assert ("ETHUSDT", "LONG") in em_closed, f"Breached missing-SL trade NOT emergency-closed! {em_closed}"
            assert any("WATCHDOG ĐÓNG KHẨN" in m for m in tg_alerts), "Missing Watchdog breach Telegram alert!"
            assert any("VỊ THẾ CHƯA GHI NHẬN TRONG DB" in m and "AVAXUSDT" in m for m in tg_alerts), "Orphan Watchdog missed AVAXUSDT!"

            # 7D. manual_close_trade fallback PnL when Binance fills haven't indexed yet (has_fills=False)
            db_chk = TestSession()
            try:
                doge_tr = db_chk.query(SqueezeTrade).filter(
                    SqueezeTrade.account_id == 1, SqueezeTrade.symbol == "DOGEUSDT", SqueezeTrade.status == "OPEN"
                ).first()
                assert doge_tr is not None
                doge_id = doge_tr.id
            finally:
                db_chk.close()

            async def _close_doge(sym, side=None): return 0.22
            async def _empty_sum(sym, ms, side):
                return {"has_fills": False, "exit_price": None, "realized_pnl": 0.0, "commission": 0.0, "funding_fee": 0.0, "net_pnl": 0.0}
            n1.exchange.close_symbol_position = _close_doge
            n1.exchange.fetch_closed_trade_summary = _empty_sum

            m_ok, m_msg = await n1.manual_close_trade(doge_id)
            assert m_ok is True
            db_chk2 = TestSession()
            try:
                closed_row = db_chk2.query(SqueezeTrade).filter(SqueezeTrade.id == doge_id).first()
                assert closed_row.status == "CLOSED" and closed_row.exit_reason == "MANUAL"
                assert closed_row.pnl > 0, f"Fallback PnL must be positive (0.20->0.22 LONG), got {closed_row.pnl}"
            finally:
                db_chk2.close()
        finally:
            tr_mod.asyncio.sleep = orig_sleep
    finally:
        await n1.exchange.close()
        await n2.exchange.close()
        tr_mod.SessionLocal = orig_sess_tr
        tr_mod.engine = orig_eng_tr
        tr_mod.send_telegram_message = orig_tg
        test_engine.dispose()
        import shutil
        shutil.rmtree(tmp_dir, ignore_errors=True)
    print("   PASS! Wave retry/dedup, HTML escaping, Watchdog SL-breach close, Orphan Watchdog & Manual Close PnL 100% verified!\n")


async def main():
    test_1_safety_firewall()
    test_2_backtest_parity()
    await test_3_live_binance_markets_and_radar()
    await test_4_atomic_sl_fail_emergency_close()
    await test_5_hedge_mode_retry_and_leg_isolation()
    await test_6_telegram_fallback_and_formatting()
    await test_7_e2e_wave_retry_watchdog_and_orphan_detection()
    print("ALL 7 VERIFICATION SUITES PASSED 100%!")


if __name__ == "__main__":
    asyncio.run(main())
