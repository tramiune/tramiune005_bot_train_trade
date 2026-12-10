# Bot #4 — 12H Volatility Compression Squeeze Breakout (27 Coins · Gói B)

Standalone, zero-overlap production bot running on port `8003` (Nginx `:84` / `/api/squeeze/`).

## Strategy Rules (Audited `C4_B2` on 30 coins 09/2022–12/2026)
- **Scan Universe**: 30 liquid >4y Binance USD-M Futures coins (closed `12H` candles at `00:00` & `12:00` UTC = `07:00` & `19:00` VN) to measure Macro `RawDon30 Breadth >= 2`.
- **Tradable Universe**: Strictly **27 coins** — hard-excludes `SOLUSDT`, `LINKUSDT`, `XRPUSDT` at the exchange firewall layer so it can **never** interfere with `bot-sol`, `bot-link`, or `bot-xrp`.
- **Filters**: `BBW(20)_prev <= 15th percentile (100 bars)` + `Donchian(30)` breakout + `Vol >= 1.5x SMA20` + `TakerFlow >= 52% (LONG) / <= 48% (SHORT)` from native Binance kline field `[9]`.
- **Execution & Risk (Gói B)**: `MARKET` Entry | `STOP_MARKET` Hard SL `-1.5%` (3x retry + emergency-close on failure) | `TAKE_PROFIT` Conditional Limit `+22.5%` (RR 1:15) | `3.0%` equity/wave split equally across entering coins (capped `1.8%/coin`), keeping `>=20%` total balance free margin buffer for the 3 live bots.
- **Dual Account**: Mirrors Nick 1 & Nick 2 independently with 20s Watchdog + auto-heal SL/TP.
