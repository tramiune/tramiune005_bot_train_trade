"""Standalone Strategy Module: LINKUSDT 30m Nadaraya-Watson + RSI + Volume + Funding Crowding Filter.

Audited parameters (09/2022 -> 11/2026, honest-backtest 1m + real 8h funding verified):
  - Pair / Timeframe : LINK/USDT Perpetual Futures, 30m closed candles
  - Nadaraya-Watson  : Causal (non-repainting) Gaussian kernel, h = 8.0, window = 500, MAE(499) * 3.0
  - Signal           : Close crosses strictly outside NW band + RSI(14) < 30 (LONG) or > 70 (SHORT)
                       + Volume <= 2.4 * SMA20(Volume)
  - Funding Filter   : (Toggleable) Using last settled 8h Binance funding rate:
                       LONG allowed iff funding_rate <= +0.0105% (+0.000105)
                       SHORT allowed iff funding_rate >= +0.0095% (+0.000095)
                       (Buffer around Binance's +0.0100% neutral rate prevents float-rounding flips)
  - Exits            : Hard SL = 2.0% (STOP_MARKET), Hard TP = 24.0% (LIMIT Maker 0.02%, RR 1:12)
"""
from typing import Dict, Optional, Tuple
import numpy as np
import pandas as pd

SYMBOL = "LINK/USDT"
SYMBOL_RAW = "LINKUSDT"
TIMEFRAME = "30m"
LOOP_INTERVAL_SEC = 1800

H_BW = 8.0
MULT = 3.0
NW_WINDOW = 500
MAE_WINDOW = 499
RSI_PERIOD = 14
RSI_OS = 30.0
RSI_OB = 70.0
VOL_SMA_PERIOD = 20
VOL_MULT = 2.4

SL_PCT = 0.02
TP_PCT = 0.24

# Buffer +/- 0.0005% around Binance neutral +0.0100% rate (0.0001)
FUNDING_LONG_MAX = 0.000105
FUNDING_SHORT_MIN = 0.000095

MIN_BARS_REQUIRED = 1000
RECOMMENDED_BARS = 1500


def pine_rsi(src: pd.Series, length: int = RSI_PERIOD) -> pd.Series:
    """Exact TradingView Pine Script Wilder RMA RSI implementation."""
    arr = src.to_numpy(dtype=np.float64)
    n = len(arr)
    out = np.full(n, np.nan, dtype=np.float64)
    if n <= length:
        return pd.Series(out, index=src.index)
    d = np.diff(arr, prepend=np.nan)
    up = np.clip(d, 0.0, None)
    dn = np.clip(-d, 0.0, None)
    au = float(np.nanmean(up[1 : length + 1]))
    ad = float(np.nanmean(dn[1 : length + 1]))
    out[length] = 100.0 if ad == 0.0 else 100.0 - 100.0 / (1.0 + au / ad)
    for i in range(length + 1, n):
        au = (au * (length - 1) + up[i]) / length
        ad = (ad * (length - 1) + dn[i]) / length
        out[i] = 100.0 if ad == 0.0 else 100.0 - 100.0 / (1.0 + au / ad)
    return pd.Series(out, index=src.index)


def compute_indicators(df: pd.DataFrame) -> Dict[str, np.ndarray]:
    """Compute causal Nadaraya-Watson envelope, Pine RSI(14), and Volume SMA20."""
    c = df["close"].to_numpy(dtype=np.float64)
    v = df["volume"].to_numpy(dtype=np.float64)
    n = len(c)

    w = np.exp(-(np.arange(NW_WINDOW, dtype=np.float64) ** 2) / (2.0 * H_BW * H_BW))
    nw = np.convolve(c, w)[:n] / w.sum()
    nw[: NW_WINDOW - 1] = np.nan

    mae = pd.Series(np.abs(c - nw)).rolling(MAE_WINDOW).mean().to_numpy(dtype=np.float64) * MULT
    upper = nw + mae
    lower = nw - mae

    rsi = pine_rsi(df["close"], RSI_PERIOD).to_numpy(dtype=np.float64)
    vol_sma = pd.Series(v).rolling(VOL_SMA_PERIOD).mean().to_numpy(dtype=np.float64)
    vol_ratio = np.where((vol_sma > 0) & (~np.isnan(vol_sma)), v / vol_sma, np.nan)

    return {
        "nw": nw,
        "upper": upper,
        "lower": lower,
        "rsi": rsi,
        "vol_sma": vol_sma,
        "vol_ratio": vol_ratio,
    }


def check_link_signal(
    df: pd.DataFrame,
    last_funding_rate: Optional[float] = None,
    use_funding_filter: bool = True,
    bar_index: int = -2,
) -> Tuple[str, Dict]:
    """Evaluate LINK 30m signal strictly on a closed candle (default bar_index = -2).

    Returns (final_signal, details_dict) where final_signal is "LONG", "SHORT", or "NONE".
    """
    n = len(df)
    idx = bar_index if bar_index >= 0 else n + bar_index

    if n < MIN_BARS_REQUIRED or idx < 1 or idx >= n:
        return "NONE", {
            "ready": False,
            "reason": f"Cần tối thiểu {MIN_BARS_REQUIRED} nến 30m (hiện có {n})",
            "raw_signal": "NONE",
            "final_signal": "NONE",
        }

    ind = compute_indicators(df)
    c = df["close"].to_numpy(dtype=np.float64)
    v = df["volume"].to_numpy(dtype=np.float64)
    ts = df["timestamp"].to_numpy() if "timestamp" in df.columns else None

    nw_i = float(ind["nw"][idx])
    up_i = float(ind["upper"][idx])
    lo_i = float(ind["lower"][idx])
    up_prev = float(ind["upper"][idx - 1])
    lo_prev = float(ind["lower"][idx - 1])
    rsi_i = float(ind["rsi"][idx])
    vol_sma_i = float(ind["vol_sma"][idx])
    vol_ratio_i = float(ind["vol_ratio"][idx])
    c_i = float(c[idx])
    c_prev = float(c[idx - 1])

    details = {
        "ready": True,
        "candle_time": int(ts[idx]) if ts is not None else None,
        "close": round(c_i, 4),
        "nw_mid": round(nw_i, 4) if not np.isnan(nw_i) else None,
        "nw_upper": round(up_i, 4) if not np.isnan(up_i) else None,
        "nw_lower": round(lo_i, 4) if not np.isnan(lo_i) else None,
        "rsi": round(rsi_i, 2) if not np.isnan(rsi_i) else None,
        "vol_ratio": round(vol_ratio_i, 2) if not np.isnan(vol_ratio_i) else None,
        "funding_rate": last_funding_rate,
        "funding_rate_pct": round(last_funding_rate * 100.0, 4) if last_funding_rate is not None else None,
        "use_funding_filter": use_funding_filter,
        "funding_long_ok": (
            True if (not use_funding_filter or last_funding_rate is None)
            else bool(last_funding_rate <= FUNDING_LONG_MAX)
        ),
        "funding_short_ok": (
            True if (not use_funding_filter or last_funding_rate is None)
            else bool(last_funding_rate >= FUNDING_SHORT_MIN)
        ),
        "raw_signal": "NONE",
        "final_signal": "NONE",
        "blocked_reason": None,
    }

    if any(np.isnan(x) for x in [up_i, lo_i, up_prev, lo_prev, rsi_i, vol_sma_i]):
        details["ready"] = False
        details["reason"] = "Chỉ báo chưa khởi tạo đủ"
        return "NONE", details

    cross_dn = (c_i < lo_i) and (c_prev >= lo_prev)
    cross_up = (c_i > up_i) and (c_prev <= up_prev)
    vol_ok = v[idx] <= vol_sma_i * VOL_MULT

    raw_signal = "NONE"
    if cross_dn and (rsi_i < RSI_OS) and vol_ok:
        raw_signal = "LONG"
    elif cross_up and (rsi_i > RSI_OB) and vol_ok:
        raw_signal = "SHORT"

    details["raw_signal"] = raw_signal
    final_signal = raw_signal

    if raw_signal == "LONG" and use_funding_filter and last_funding_rate is not None:
        if last_funding_rate > FUNDING_LONG_MAX:
            final_signal = "NONE"
            details["blocked_reason"] = (
                f"Bị chặn bởi Lọc Funding: FR={last_funding_rate*100:+.4f}% > +{FUNDING_LONG_MAX*100:.4f}% (đám đông quá FOMO Long)"
            )
    elif raw_signal == "SHORT" and use_funding_filter and last_funding_rate is not None:
        if last_funding_rate < FUNDING_SHORT_MIN:
            final_signal = "NONE"
            details["blocked_reason"] = (
                f"Bị chặn bởi Lọc Funding: FR={last_funding_rate*100:+.4f}% < +{FUNDING_SHORT_MIN*100:.4f}% (đám đông đã hoảng loạn Short)"
            )

    details["final_signal"] = final_signal
    return final_signal, details
