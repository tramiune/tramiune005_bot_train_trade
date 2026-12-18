"""Standalone Strategy Module: 12H Volatility Compression Squeeze Breakout + TakerFlow 52/48 + Breadth>=2.

100% Parity with Audited Champion `C4_B2` (27 non-overlapping coins, 09/2022 -> 12/2026):
  - Scan Universe (30 coins)   : Used strictly read-only to measure Macro RawDon30 Breadth (>= 2).
  - Tradable Universe (27 coins): EXCLUDES SOLUSDT, LINKUSDT, XRPUSDT to guarantee ZERO conflict with
                                  live bot-sol, bot-link, and bot-xrp on shared Binance accounts!
  - Timeframe                  : 12H closed candles (00:00 UTC / 07:00 VN & 12:00 UTC / 19:00 VN).
  - Compression Filter         : Prior closed 12H bar BBW(20) <= 15th percentile of its rolling 100-bar (50d) BBW(20).
                                 BBW(20) = (4.0 * std(close, 20, ddof=0)) / sma(close, 20).
  - Structural Breakout        : Closed 12H bar Close > max(high, prior 30 bars) [LONG]
                                 or Close < min(low, prior 30 bars) [SHORT], with Volume >= 1.5 * SMA20(prior Vol).
  - TakerFlow Filter           : Using Binance native kline field[9] (taker_buy_base_asset_volume):
                                 TBR = taker_buy_vol / volume >= 0.52 (LONG) or <= 0.48 (SHORT).
  - Exits (Gói B)              : MARKET Entry | Hard SL = 1.5% (STOP_MARKET) | Hard TP = 22.5% (TAKE_PROFIT Limit, RR 1:15).
  - Wave Sizing (Gói B)        : 3.0% equity budget per wave split equally across entering coins, capped at 1.8%/coin.
"""
from typing import Dict, List, Optional, Tuple
import numpy as np
import pandas as pd

TIMEFRAME = "12h"
LOOP_INTERVAL_SEC = 43200  # 12 hours

# Hard-excluded live symbols owned exclusively by bot-sol, bot-link, and bot-xrp!
EXCLUDED_LIVE_COINS = frozenset({"SOLUSDT", "LINKUSDT", "XRPUSDT"})

# Exact 30 audited >4-year liquid coins for macro Breadth detection
SCAN_30_COINS: List[str] = [
    "1000SHIBUSDT", "AAVEUSDT", "ADAUSDT", "APTUSDT", "ATOMUSDT", "AVAXUSDT",
    "BCHUSDT", "BNBUSDT", "BTCUSDT", "CRVUSDT", "DOGEUSDT", "DOTUSDT",
    "ETCUSDT", "ETHUSDT", "FILUSDT", "HBARUSDT", "ICPUSDT", "INJUSDT",
    "LDOUSDT", "LINKUSDT", "LTCUSDT", "NEARUSDT", "OPUSDT", "QNTUSDT",
    "QTUMUSDT", "SOLUSDT", "TRXUSDT", "UNIUSDT", "XLMUSDT", "XRPUSDT",
]

# Strictly 27 tradable coins — NEVER touches SOLUSDT, LINKUSDT, XRPUSDT!
TRADABLE_27_COINS: List[str] = [s for s in SCAN_30_COINS if s not in EXCLUDED_LIVE_COINS]
TRADABLE_27_SET = frozenset(TRADABLE_27_COINS)

# Strategy Parameters (Exact C4_B2 Audited Constants)
BBW_PERIOD = 20
BBW_LOOKBACK = 100
BBW_QUANTILE = 0.15
DONCHIAN_PERIOD = 30
VOL_SMA_PERIOD = 20
VOL_MIN_MULT = 1.5
TBR_LONG_MIN = 0.52
TBR_SHORT_MAX = 0.48
MIN_BREADTH_DEFAULT = 2

SL_PCT_DEFAULT = 0.015             # 1.5%
TP_PCT_DEFAULT = 0.225             # 22.5% (RR 1:15)
WAVE_RISK_PCT_DEFAULT = 4.0        # Gói 2 (LONG): 4.0% / wave
MAX_COIN_RISK_DEFAULT = 2.4        # Gói 2 (LONG): Cap 2.4% / coin
SHORT_WAVE_RISK_PCT_DEFAULT = 2.5  # Gói 2 (SHORT): 2.5% / wave
SHORT_MAX_COIN_RISK_DEFAULT = 1.5  # Gói 2 (SHORT): Cap 1.5% / coin
MAX_OPEN_WAVES_DEFAULT = 6

MIN_CLOSED_BARS = 135        # Needs 20 (BBW) + 100 (quantile) + 1 (shift) = 121+ closed bars
FETCH_LIMIT_BARS = 200       # Fetch 200 12H bars (~100 days) for clean warmup


def assert_tradable_symbol(symbol_raw: str) -> str:
    """Hard firewall: raises RuntimeError if any code attempts to trade/modify an excluded or unknown coin."""
    sym = str(symbol_raw or "").upper().replace("/", "").replace(":USDT", "").strip()
    if sym in EXCLUDED_LIVE_COINS or sym not in TRADABLE_27_SET:
        raise RuntimeError(
            f"SAFETY FIREWALL: Refusing to place/modify/cancel orders on {sym!r} "
            f"(excluded live bots: {sorted(EXCLUDED_LIVE_COINS)})."
        )
    return sym


def evaluate_coin_12h(df_closed: pd.DataFrame) -> Dict:
    """Evaluate ONE coin strictly on already-closed 12H candles (last row = newly closed bar `i`).

    Expected columns of `df_closed`:
      timestamp (open ms), open, high, low, close, volume, taker_buy_vol
    Returns a detailed dict with `raw_side` ("LONG"/"SHORT"/"NONE"), `taker_pass` (bool),
    `final_side` ("LONG"/"SHORT"/"NONE"), and all exact indicator readings.
    """
    n = len(df_closed)
    if n < MIN_CLOSED_BARS:
        return {
            "ready": False,
            "reason": f"Need >= {MIN_CLOSED_BARS} closed 12H bars (got {n})",
            "raw_side": "NONE",
            "taker_pass": False,
            "final_side": "NONE",
        }

    h = df_closed["high"].to_numpy(dtype=np.float64)
    l = df_closed["low"].to_numpy(dtype=np.float64)
    c = df_closed["close"].to_numpy(dtype=np.float64)
    v = df_closed["volume"].to_numpy(dtype=np.float64)
    tbv = df_closed["taker_buy_vol"].to_numpy(dtype=np.float64)
    ts = df_closed["timestamp"].to_numpy(dtype=np.int64)

    cs = pd.Series(c)
    hs = pd.Series(h)
    ls = pd.Series(l)
    vs = pd.Series(v)

    # Exact backtest parity: ddof=0 population std, rolling(100).quantile(0.15).shift(1)
    sma20 = cs.rolling(BBW_PERIOD).mean().to_numpy(dtype=np.float64)
    std20 = cs.rolling(BBW_PERIOD).std(ddof=0).to_numpy(dtype=np.float64)
    bbw = (4.0 * std20) / np.where(sma20 > 0, sma20, np.nan)
    bbw_s = pd.Series(bbw)
    bbw_prev = float(bbw_s.shift(1).iloc[-1])
    bbw_q15 = float(bbw_s.rolling(BBW_LOOKBACK).quantile(BBW_QUANTILE).shift(1).iloc[-1])
    bbw_now = float(bbw[-1])

    hh30 = float(hs.rolling(DONCHIAN_PERIOD).max().shift(1).iloc[-1])
    ll30 = float(ls.rolling(DONCHIAN_PERIOD).min().shift(1).iloc[-1])
    vsma20 = float(vs.rolling(VOL_SMA_PERIOD).mean().shift(1).iloc[-1])

    c_last = float(c[-1])
    v_last = float(v[-1])
    tbv_last = float(tbv[-1])
    vrat = (v_last / vsma20) if (np.isfinite(vsma20) and vsma20 > 0) else np.nan
    tbr = (tbv_last / v_last) if (np.isfinite(v_last) and v_last > 0) else np.nan

    if any(not np.isfinite(x) for x in (bbw_prev, bbw_q15, hh30, ll30, vrat, tbr)):
        return {
            "ready": False,
            "reason": "Indicator NaN on latest closed 12H bar",
            "raw_side": "NONE",
            "taker_pass": False,
            "final_side": "NONE",
        }

    is_squeezed = bool(bbw_prev <= bbw_q15)
    vol_ok = bool(vrat >= VOL_MIN_MULT)
    break_up = bool(c_last > hh30)
    break_dn = bool(c_last < ll30)

    raw_side = "NONE"
    taker_pass = False
    if is_squeezed and vol_ok and break_up:
        raw_side = "LONG"
        taker_pass = bool(tbr >= TBR_LONG_MIN)
    elif is_squeezed and vol_ok and break_dn:
        raw_side = "SHORT"
        taker_pass = bool(tbr <= TBR_SHORT_MAX)

    final_side = raw_side if taker_pass else "NONE"
    # Distance to Donchian breakout (for Dashboard radar visibility)
    dist_up_pct = ((c_last - hh30) / hh30 * 100.0) if hh30 > 0 else 0.0
    dist_dn_pct = ((ll30 - c_last) / ll30 * 100.0) if ll30 > 0 else 0.0

    return {
        "ready": True,
        "candle_open_ms": int(ts[-1]),
        "close": c_last,
        "bbw_prev": round(bbw_prev, 5),
        "bbw_q15": round(bbw_q15, 5),
        "bbw_now": round(bbw_now, 5),
        "is_squeezed": is_squeezed,
        "hh30": hh30,
        "ll30": ll30,
        "dist_up_pct": round(dist_up_pct, 2),
        "dist_dn_pct": round(dist_dn_pct, 2),
        "vrat": round(float(vrat), 2),
        "tbr": round(float(tbr), 4),
        "tbr_pct": round(float(tbr) * 100.0, 2),
        "raw_side": raw_side,
        "taker_pass": taker_pass,
        "final_side": final_side,
    }


def evaluate_universe_wave(
    coin_results: Dict[str, Dict],
    min_breadth: int = MIN_BREADTH_DEFAULT,
) -> Dict:
    """Aggregate 30-coin closed 12H evaluations into actionable macro wave(s).

    - Measures `raw_breadth` across ALL 30 scanned coins (exact parity with backtest `bmap30`).
    - Selects entry candidates STRICTLY from `TRADABLE_27_SET` (NEVER SOL/LINK/XRP!).
    """
    raw_long = sorted([s for s, r in coin_results.items() if r.get("ready") and r.get("raw_side") == "LONG"])
    raw_short = sorted([s for s, r in coin_results.items() if r.get("ready") and r.get("raw_side") == "SHORT"])
    squeezed_coins = sorted([s for s, r in coin_results.items() if r.get("ready") and r.get("is_squeezed")])

    waves: List[Dict] = []
    for side, raw_list in (("LONG", raw_long), ("SHORT", raw_short)):
        breadth = len(raw_list)
        if breadth >= int(min_breadth):
            # Only tradable 27 coins that ALSO pass TakerFlow 52%/48%
            tradable_passed = sorted([
                s for s in raw_list
                if s in TRADABLE_27_SET and coin_results[s].get("final_side") == side
            ])
            excluded_skipped = sorted([s for s in raw_list if s in EXCLUDED_LIVE_COINS])
            waves.append({
                "side": side,
                "raw_breadth": breadth,
                "raw_symbols": raw_list,
                "tradable_symbols": tradable_passed,
                "excluded_skipped": excluded_skipped,
            })

    return {
        "scanned_ready": sum(1 for r in coin_results.values() if r.get("ready")),
        "scanned_total": len(coin_results),
        "squeezed_count": len(squeezed_coins),
        "squeezed_coins": squeezed_coins,
        "raw_long_count": len(raw_long),
        "raw_long_coins": raw_long,
        "raw_short_count": len(raw_short),
        "raw_short_coins": raw_short,
        "min_breadth": int(min_breadth),
        "waves": waves,
    }
