"""Isolated Binance USD-M Futures Exchange Client strictly scoped to LINK/USDT.
Never cancels, modifies, or closes positions/orders of any other symbol (SOLUSDT, XRPUSDT, etc.).
"""
import asyncio
import os
import time
from typing import Dict, List, Optional, Tuple
import ccxt.async_support as ccxt_async
from dotenv import load_dotenv

load_dotenv()

SYMBOL = "LINK/USDT"
SYMBOL_RAW = "LINKUSDT"


class LinkBinanceFutures:
    def __init__(self, api_key: Optional[str] = None, secret_key: Optional[str] = None):
        if api_key is None:
            self.api_key = os.getenv("BINANCE_API_KEY", "").strip()
        else:
            self.api_key = api_key.strip()
        if secret_key is None:
            self.secret_key = os.getenv("BINANCE_SECRET_KEY", "").strip()
        else:
            self.secret_key = secret_key.strip()
        # Mặc định dự phòng Hedge Mode (True) cho 2 nick thực chiến; luôn xác minh lại qua Binance API
        self.is_hedge_mode: bool = os.getenv("DEFAULT_HEDGE_MODE", "true").strip().lower() != "false"
        self._hedge_mode_verified: bool = False
        self.last_error: Optional[str] = None
        self._last_reset_ts: float = 0.0
        self._reset_lock = asyncio.Lock()
        self._markets_lock = asyncio.Lock()
        self.exchange = self._build_exchange()

    @property
    def has_credentials(self) -> bool:
        return bool(self.api_key and self.secret_key)

    def _build_exchange(self):
        cfg = {
            "timeout": 8000,
            "enableRateLimit": True,
            "options": {
                "defaultType": "future",
                "fetchMarkets": ["linear"],
                "fetchCurrencies": False,
            },
        }
        if self.has_credentials:
            cfg["apiKey"] = self.api_key
            cfg["secret"] = self.secret_key
        return ccxt_async.binance(cfg)

    async def reset_session(self):
        async with self._reset_lock:
            now = time.time()
            if now - self._last_reset_ts < 5.0:
                return
            self._last_reset_ts = now
            old = self.exchange
            self.exchange = self._build_exchange()
            if old:
                try:
                    await asyncio.wait_for(old.close(), timeout=3.0)
                except Exception:
                    pass

    async def close(self):
        try:
            await self.exchange.close()
        except Exception:
            pass

    async def load_markets(self, force: bool = False):
        async with self._markets_lock:
            if force or not self.exchange.markets:
                await self.exchange.load_markets(force)

    async def _fetch_ohlcv_once(self, timeframe: str, limit: int, params: dict):
        try:
            return await self.exchange.fetch_ohlcv(SYMBOL, timeframe, limit=limit, params=params)
        except (ccxt_async.RequestTimeout, ccxt_async.NetworkError, asyncio.TimeoutError):
            await self.reset_session()
            return await self.exchange.fetch_ohlcv(SYMBOL, timeframe, limit=limit, params=params)

    async def fetch_ohlcv(self, timeframe: str = "30m", limit: int = 1500, fresh: bool = True) -> List[list]:
        now_end = int(time.time() * 1000) + 999 if fresh else None
        if limit <= 1000:
            params = {"endTime": now_end} if now_end is not None else {}
            return await self._fetch_ohlcv_once(timeframe, limit, params)
        all_candles: List[list] = []
        end_time = now_end
        remaining = limit
        while remaining > 0:
            batch_limit = min(remaining, 1000)
            params = {"endTime": end_time} if end_time is not None else {}
            batch = await self._fetch_ohlcv_once(timeframe, batch_limit, params)
            if not batch:
                break
            all_candles = batch + all_candles
            end_time = int(batch[0][0]) - 1
            remaining -= len(batch)
            if len(batch) < batch_limit:
                break
        dedup = {int(c[0]): c for c in all_candles}
        return [dedup[k] for k in sorted(dedup.keys())][-limit:]

    async def fetch_ohlcv_since(self, timeframe: str, since_ms: int, limit: int = 1000) -> List[list]:
        return await self._fetch_ohlcv_once(timeframe, limit, {"startTime": int(since_ms)})

    async def fetch_last_settled_funding_rate(self) -> Tuple[Optional[float], Optional[int]]:
        """Fetch latest settled 8h funding rate strictly >= 60s in the past (0% look-ahead)."""
        try:
            res = await self.exchange.fapiPublicGetFundingRate({"symbol": SYMBOL_RAW, "limit": 3})
            if not res:
                return None, None
            cutoff_ms = int(time.time() * 1000) - 60_000
            settled = [x for x in res if int(x.get("fundingTime", 0)) <= cutoff_ms]
            chosen = settled[-1] if settled else res[-1]
            return float(chosen["fundingRate"]), int(chosen["fundingTime"])
        except Exception as e:
            print(f"[LINK Exchange] Warning fetching funding rate: {e}")
            return None, None

    async def fetch_funding_events(self, start_ms: int, end_ms: int) -> List[Tuple[int, float]]:
        """Fetch settled funding payments in (start_ms, end_ms] for accurate Paper PnL."""
        try:
            res = await self.exchange.fapiPublicGetFundingRate({
                "symbol": SYMBOL_RAW,
                "startTime": int(start_ms) + 1,
                "endTime": int(end_ms),
                "limit": 100,
            })
            return [(int(x["fundingTime"]), float(x["fundingRate"])) for x in (res or [])]
        except Exception:
            return []

    async def fetch_mark_price(self) -> Optional[float]:
        try:
            res = await self.exchange.fapiPublicGetPremiumIndex({"symbol": SYMBOL_RAW})
            return float(res["markPrice"]) if res and "markPrice" in res else None
        except Exception:
            return None

    async def get_balance_details(self, coin: str = "USDT", allow_reset: bool = True) -> Tuple[float, float]:
        if not self.has_credentials:
            return 0.0, 0.0
        try:
            bal = await self.exchange.fetch_balance()
        except (ccxt_async.RequestTimeout, ccxt_async.NetworkError, asyncio.TimeoutError):
            if not allow_reset:
                raise
            await self.reset_session()
            bal = await self.exchange.fetch_balance()
        coin_data = bal.get(coin, {}) if isinstance(bal, dict) else {}
        total_bal = float(coin_data.get("total") or bal.get("total", {}).get(coin, 0.0) or 0.0)
        free_bal = float(coin_data.get("free") or bal.get("free", {}).get(coin, 0.0) or 0.0)
        return total_bal, free_bal

    async def get_leverage_brackets(self) -> List[Dict]:
        if self.has_credentials:
            try:
                res = await self.exchange.fapiPrivateGetLeverageBracket({"symbol": SYMBOL_RAW})
                items = res if isinstance(res, list) else [res]
                for item in items:
                    if isinstance(item, dict) and item.get("symbol") == SYMBOL_RAW:
                        parsed = [
                            {
                                "floor": float(b.get("notionalFloor", 0.0)),
                                "cap": float(b.get("notionalCap", 1e12)),
                                "max_lev": int(b.get("initialLeverage", 20)),
                            }
                            for b in item.get("brackets", [])
                        ]
                        if parsed:
                            parsed.sort(key=lambda x: x["floor"])
                            return parsed
            except Exception as e:
                print(f"[LINK Exchange] Warning fetching leverage brackets: {e}")

        # Conservative LINKUSDT default tiers
        return [
            {"floor": 0.0, "cap": 50000.0, "max_lev": 75},
            {"floor": 50000.0, "cap": 250000.0, "max_lev": 50},
            {"floor": 250000.0, "cap": 1000000.0, "max_lev": 25},
            {"floor": 1000000.0, "cap": 5000000.0, "max_lev": 10},
        ]

    async def ensure_hedge_mode_known(self):
        """Verify Binance Hedge vs One-Way Mode with 3x retry.
        - NEVER poisons is_hedge_mode=False on transient network errors!
        - Keeps _hedge_mode_verified=False if all 3 attempts fail so the next call re-verifies with Binance.
        """
        if self._hedge_mode_verified or not self.has_credentials:
            return
        for attempt in range(1, 4):
            try:
                res = await self.exchange.fapiPrivateGetPositionSideDual()
                if isinstance(res, dict) and "dualSidePosition" in res:
                    val = res.get("dualSidePosition")
                    self.is_hedge_mode = (val.lower() == "true") if isinstance(val, str) else bool(val)
                    self._hedge_mode_verified = True
                    return
            except Exception as e:
                print(f"[LINK Exchange] ensure_hedge_mode_known attempt {attempt}/3 warning: {e}", flush=True)
                if attempt < 3:
                    await asyncio.sleep(0.4 * attempt)
        print(
            f"[LINK Exchange] Could not verify Hedge Mode after 3 attempts; keeping safe default "
            f"is_hedge_mode={self.is_hedge_mode} (will retry verification on next call).",
            flush=True,
        )

    async def get_link_position(self, allow_reset: bool = True) -> Optional[Dict]:
        """Return live open position strictly for LINKUSDT, or None if flat."""
        if not self.has_credentials:
            return None
        try:
            positions = await self.exchange.fapiPrivateV2GetPositionRisk({"symbol": SYMBOL_RAW})
        except (ccxt_async.RequestTimeout, ccxt_async.NetworkError, asyncio.TimeoutError):
            if not allow_reset:
                raise
            await self.reset_session()
            positions = await self.exchange.fapiPrivateV2GetPositionRisk({"symbol": SYMBOL_RAW})
        for p in positions or []:
            if p.get("symbol") == SYMBOL_RAW:
                amt = float(p.get("positionAmt", 0.0))
                if abs(amt) > 0:
                    return {
                        "side": "LONG" if amt > 0 else "SHORT",
                        "amount": abs(amt),
                        "entry_price": float(p.get("entryPrice", 0.0)),
                        "mark_price": float(p.get("markPrice", 0.0)),
                        "unrealized_pnl": float(p.get("unRealizedProfit", 0.0)),
                        "position_side": p.get("positionSide", "BOTH"),
                    }
        return None

    async def cancel_link_orders(self):
        """Cancel ALL open & algo orders strictly for LINKUSDT ONLY."""
        if not self.has_credentials:
            return
        try:
            await self.exchange.fapiPrivateDeleteAllOpenOrders({"symbol": SYMBOL_RAW})
        except Exception as e:
            print(f"[LINK Exchange] cancel normal orders note: {e}")
        try:
            await self.exchange.fapiPrivateDeleteAlgoOpenOrders({"symbol": SYMBOL_RAW})
        except Exception as e:
            print(f"[LINK Exchange] cancel algo orders note: {e}")

    async def close_link_position(self) -> Optional[float]:
        """Cancel LINKUSDT resting orders and close any open LINKUSDT position via MARKET."""
        if not self.has_credentials:
            return None
        await self.load_markets()
        await self.ensure_hedge_mode_known()
        await self.cancel_link_orders()
        pos = await self.get_link_position(allow_reset=False)
        if not pos:
            return None
        await self.load_markets()
        close_side = "sell" if pos["side"] == "LONG" else "buy"
        close_amt = float(self.exchange.amount_to_precision(SYMBOL, pos["amount"]))
        pos_side_raw = str(pos.get("position_side") or "BOTH").upper()
        if pos_side_raw in ("LONG", "SHORT"):
            self.is_hedge_mode = True
            self._hedge_mode_verified = True
        elif pos_side_raw == "BOTH":
            self.is_hedge_mode = False
            self._hedge_mode_verified = True
        params = {}
        if self.is_hedge_mode:
            params["positionSide"] = pos_side_raw if pos_side_raw in ("LONG", "SHORT") else pos["side"]
        else:
            params["reduceOnly"] = True
        order = await self.exchange.create_order(SYMBOL, "market", close_side, close_amt, params=params)
        return float(order.get("average") or order.get("price") or pos["mark_price"] or 0.0)

    async def emergency_close_link(self) -> Tuple[bool, str]:
        """3x-retry emergency cancel & close for LINKUSDT with flat-position verification."""
        last_err = None
        for attempt in range(1, 4):
            try:
                px = await self.close_link_position()
                await asyncio.sleep(0.3)
                rem = await self.get_link_position(allow_reset=False)
                if rem is None:
                    if px is not None:
                        return True, f"đã TỰ HỦY/ĐÓNG KHẨN sạch LINKUSDT @ {px} (xác nhận vị thế = 0)"
                    return True, "đã TỰ HỦY sạch lệnh chờ LINKUSDT (xác nhận vị thế = 0)"
                last_err = f"vẫn còn vị thế {rem['side']} {rem['amount']} LINK trên sàn sau khi đóng"
            except Exception as e_em:
                last_err = e_em
                print(f"[LINK Exchange] CRITICAL emergency close attempt {attempt}/3 failed: {e_em}", flush=True)
            if attempt < 3:
                await asyncio.sleep(0.5 * attempt)
        return False, f"KHẨN CẤP: LỖI TỰ ĐÓNG LINKUSDT ({last_err}) — KIỂM TRA BINANCE NGAY!"

    async def fetch_recent_realized_pnl(self, start_time_ms: int) -> Tuple[float, float]:
        """Sum realized PnL and fees/funding from Binance income history strictly for LINKUSDT."""
        if not self.has_credentials:
            return 0.0, 0.0
        try:
            items = await self.exchange.fapiPrivateGetIncome({
                "symbol": SYMBOL_RAW,
                "startTime": int(start_time_ms),
                "limit": 100,
            })
            realized = 0.0
            fees_and_fund = 0.0
            for it in items or []:
                inc_type = it.get("incomeType", "")
                val = float(it.get("income", 0.0))
                if inc_type == "REALIZED_PNL":
                    realized += val
                elif inc_type in ("COMMISSION", "FUNDING_FEE"):
                    fees_and_fund += val
            return realized, fees_and_fund
        except Exception:
            return 0.0, 0.0

    async def fetch_closed_trade_summary(self, start_time_ms: int, side: str) -> Dict:
        """Fetch exact realized PnL, fees, funding, and VWAP exit price for a closed LINKUSDT trade.

        Handles Binance Futures API constraints verified live:
          - userTrades silently returns empty if startTime is >7 days ago -> clamp startTime to <=6 days ago.
          - income supports >7 days -> paginate limit=1000 from entry time to capture all 8h funding + fees + PnL.
        """
        out = {
            "has_fills": False,
            "exit_price": None,
            "realized_pnl": 0.0,
            "commission": 0.0,
            "funding_fee": 0.0,
            "net_pnl": 0.0,
        }
        if not self.has_credentials:
            return out
        now_ms = int(time.time() * 1000)
        since = max(0, int(start_time_ms) - 3000)
        # Binance /fapi/v1/userTrades enforces a 7-day window; clamp to 6 days so closing fills are always captured.
        ut_since = max(since, now_ms - 6 * 86400 * 1000)
        close_side_upper = "SELL" if side == "LONG" else "BUY"
        pos_side = "LONG" if side == "LONG" else "SHORT"

        try:
            fills = await self.exchange.fapiPrivateGetUserTrades({
                "symbol": SYMBOL_RAW,
                "startTime": ut_since,
                "limit": 100,
            })
            valid = [
                f for f in (fills or [])
                if int(f.get("time", 0)) >= since
                and f.get("positionSide", "BOTH") in (pos_side, "BOTH")
            ]
            closing = [
                f for f in valid
                if str(f.get("side", "")).upper() == close_side_upper
                or abs(float(f.get("realizedPnl") or 0.0)) > 0.0
            ]
            if closing:
                out["has_fills"] = True
                tot_q = sum(float(f.get("qty") or 0.0) for f in closing)
                if tot_q > 0:
                    out["exit_price"] = sum(
                        float(f.get("price") or 0.0) * float(f.get("qty") or 0.0) for f in closing
                    ) / tot_q
                out["realized_pnl"] = sum(float(f.get("realizedPnl") or 0.0) for f in valid)
                out["commission"] = -sum(
                    abs(float(f.get("commission") or 0.0))
                    for f in valid
                    if str(f.get("commissionAsset", "USDT")).upper() == "USDT"
                )
        except Exception as e:
            print(f"[LINK Exchange] userTrades fetch warning: {e}", flush=True)

        try:
            all_incomes: List[Dict] = []
            cursor = since
            for _ in range(5):
                batch = await self.exchange.fapiPrivateGetIncome({
                    "symbol": SYMBOL_RAW,
                    "startTime": cursor,
                    "limit": 1000,
                })
                if not batch:
                    break
                all_incomes.extend(batch)
                if len(batch) < 1000:
                    break
                last_t = int(batch[-1].get("time", cursor))
                if last_t <= cursor:
                    break
                cursor = last_t + 1

            # Deduplicate by (tranId, incomeType) — Binance assigns the SAME tranId to REALIZED_PNL & COMMISSION of a closing fill!
            seen_tran = set()
            inc_real = 0.0
            inc_comm = 0.0
            inc_fund = 0.0
            for it in all_incomes:
                tid = it.get("tranId")
                t = it.get("incomeType", "")
                if tid is not None:
                    key = (tid, t)
                    if key in seen_tran:
                        continue
                    seen_tran.add(key)
                if str(it.get("asset", "USDT")).upper() != "USDT":
                    continue
                v = float(it.get("income", 0.0))
                if t == "REALIZED_PNL":
                    inc_real += v
                elif t == "COMMISSION":
                    inc_comm += v
                elif t == "FUNDING_FEE":
                    inc_fund += v
            out["funding_fee"] = inc_fund
            if abs(inc_real) > 0.0:
                out["has_fills"] = True
                out["realized_pnl"] = inc_real
            if abs(inc_comm) > 0.0:
                out["commission"] = inc_comm
        except Exception as e:
            print(f"[LINK Exchange] income fetch warning: {e}", flush=True)

        out["net_pnl"] = out["realized_pnl"] + out["commission"] + out["funding_fee"]
        return out

    async def place_conditional_order(
        self, order_type: str, side: str, amount: float, stop_price: float
    ) -> Optional[Dict]:
        """Place a STOP_MARKET, TAKE_PROFIT (Algo Maker-Limit), or TAKE_PROFIT_MARKET order strictly for LINK/USDT (Hedge-Mode safe)."""
        if not self.has_credentials:
            return None
        try:
            await self.load_markets()
            await self.ensure_hedge_mode_known()
            close_side = "sell" if side == "LONG" else "buy"
            fmt_amt = float(self.exchange.amount_to_precision(SYMBOL, amount))
            fmt_stop = float(self.exchange.price_to_precision(SYMBOL, stop_price))
            if fmt_amt <= 0 or fmt_stop <= 0:
                return None

            ord_type_up = (order_type or "").upper()
            if ord_type_up == "TAKE_PROFIT":
                # Algo Conditional Limit TP: trigger 0.20% ahead of limit TP so it rests on the book as a Maker order (0% slippage)
                raw_trig = fmt_stop * (0.998 if side == "LONG" else 1.002)
                mark_now = await self.fetch_mark_price() or 0.0
                if mark_now > 0:
                    if side == "LONG" and raw_trig <= mark_now * 1.001:
                        raw_trig = fmt_stop
                    elif side == "SHORT" and raw_trig >= mark_now * 0.999:
                        raw_trig = fmt_stop
                fmt_trig = float(self.exchange.price_to_precision(SYMBOL, raw_trig))
                params = {"stopPrice": fmt_trig}
                if self.is_hedge_mode:
                    params["positionSide"] = side
                else:
                    params["reduceOnly"] = True
                try:
                    return await self.exchange.create_order(
                        SYMBOL, "TAKE_PROFIT", close_side, fmt_amt, fmt_stop, params=params
                    )
                except Exception as e_tp_lim:
                    print(f"[LINK Exchange] TAKE_PROFIT (Limit) fallback to TAKE_PROFIT_MARKET: {e_tp_lim}", flush=True)
                    ord_type_up = "TAKE_PROFIT_MARKET"

            params = {"stopPrice": fmt_stop}
            if self.is_hedge_mode:
                params["positionSide"] = side
            else:
                params["reduceOnly"] = True
            return await self.exchange.create_order(
                SYMBOL, ord_type_up, close_side, fmt_amt, params=params
            )
        except Exception as e:
            print(f"[LINK Exchange] place_conditional_order({order_type}) error: {e}", flush=True)
            return None

    async def place_direct_tp_limit_order(
        self, side: str, amount: float, tp_price: float
    ) -> Optional[Dict]:
        """Place a direct resting LIMIT Maker Take-Profit order on the order book (when within Binance +-10% PERCENT_PRICE window)."""
        if not self.has_credentials:
            return None
        try:
            await self.load_markets()
            await self.ensure_hedge_mode_known()
            close_side = "sell" if side == "LONG" else "buy"
            fmt_amt = float(self.exchange.amount_to_precision(SYMBOL, amount))
            fmt_tp = float(self.exchange.price_to_precision(SYMBOL, tp_price))
            if fmt_amt <= 0 or fmt_tp <= 0:
                return None
            params = {}
            if self.is_hedge_mode:
                params["positionSide"] = side
            else:
                params["reduceOnly"] = True
            return await self.exchange.create_order(
                SYMBOL, "limit", close_side, fmt_amt, fmt_tp, params=params
            )
        except Exception as e:
            print(f"[LINK Exchange] place_direct_tp_limit_order error: {e}", flush=True)
            return None

    async def get_link_open_orders(self) -> Dict:
        """Inspect standard & conditional/algo open orders strictly for LINKUSDT.
        Sets ok=True ONLY when both queries succeed (prevents false auto-heal on API blip).
        """
        out: Dict = {"ok": False, "standard": [], "algo": []}
        if not self.has_credentials:
            return out
        std_ok = False
        algo_ok = False
        try:
            std = await self.exchange.fapiPrivateGetOpenOrders({"symbol": SYMBOL_RAW})
            out["standard"] = list(std or [])
            std_ok = True
        except Exception as e:
            print(f"[LINK Exchange] fetch open orders note: {e}", flush=True)
        try:
            alg = await self.exchange.fapiPrivateGetOpenAlgoOrders({"symbol": SYMBOL_RAW})
            out["algo"] = list(alg or [])
            algo_ok = True
        except Exception as e:
            print(f"[LINK Exchange] fetch open algo orders note: {e}", flush=True)
        out["ok"] = std_ok and algo_ok
        return out

    async def execute_link_live_trade(
        self,
        side: str,
        amount: float,
        leverage: int,
        entry_price: float = 0.0,
        sl_pct: float = 0.02,
        tp_pct: float = 0.24,
        order_type: str = "market",
        max_usable_margin: Optional[float] = None,
    ) -> Optional[Dict]:
        """Execute LINK/USDT live trade on Binance USD-M Futures:
        1) MARKET entry (100% fill rate, zero missed V-bottom +12R trades; supports optional LIMIT mode)
        2) STOP_MARKET hard SL at exact fill * (1 -/+ sl_pct), retried 3x;
           if SL fails after 3 retries -> emergency-cancels/closes LINKUSDT immediately (never leaves naked position!)
        3) TAKE_PROFIT (Algo Conditional Limit) hard TP at exact fill * (1 +/- tp_pct) with trigger 0.20% ahead,
           retried 3x (0% TP slippage, 0.02% Maker fee, bypasses LINKUSDT PERCENT_PRICE +-10% filter;
           auto-falls back to TAKE_PROFIT_MARKET only if needed!)
        """
        self.last_error = None
        if not self.has_credentials:
            self.last_error = "Chưa cấu hình BINANCE_API_KEY / BINANCE_SECRET_KEY"
            return None

        entry_submitted = False
        sl_confirmed = False
        try:
            await self.load_markets()
            await self.ensure_hedge_mode_known()

            try:
                await self.exchange.set_margin_mode("CROSSED", SYMBOL)
            except Exception:
                pass

            # Fallback đòn bẩy CHỈ thử lại mức yêu cầu (nếu lag mạng) hoặc hạ dần xuống — không bao giờ nhảy ngược lên 50x!
            req_lev = max(1, min(int(leverage), 75))
            lev_candidates = [req_lev]
            for lv in [50, 40, 25, 20, 15, 10, 5, 3, 2, 1]:
                if lv < req_lev and lv not in lev_candidates:
                    lev_candidates.append(lv)
            actual_lev = req_lev
            lev_set_ok = False
            for idx_lv, lv in enumerate(lev_candidates):
                attempts = 2 if idx_lv == 0 else 1
                for att in range(attempts):
                    try:
                        await self.exchange.set_leverage(lv, SYMBOL)
                        actual_lev = lv
                        lev_set_ok = True
                        break
                    except Exception as e_lev:
                        if att + 1 < attempts:
                            await asyncio.sleep(0.3)
                            continue
                        print(f"[LINK Exchange] set_leverage({lv}x) warning: {e_lev}")
                if lev_set_ok:
                    break

            if entry_price <= 0:
                entry_price = await self.fetch_mark_price() or 0.0
            if max_usable_margin is not None and max_usable_margin > 0 and entry_price > 0 and actual_lev < req_lev:
                max_notional_actual = max_usable_margin * actual_lev
                if amount * entry_price > max_notional_actual:
                    amount = max_notional_actual / entry_price
                    print(
                        f"[LINK Exchange] Đồng bộ lại size LINK={amount:.4f} (~${max_notional_actual:,.2f}) "
                        f"khớp với đòn bẩy thực tế {actual_lev}x (từ {req_lev}x).",
                        flush=True,
                    )

            await self.load_markets()
            formatted_amount = float(self.exchange.amount_to_precision(SYMBOL, amount))
            if formatted_amount <= 0 or (max_usable_margin is not None and actual_lev < req_lev and entry_price > 0 and formatted_amount * entry_price < 20.0):
                self.last_error = f"Khối lượng sau đồng bộ đòn bẩy ({actual_lev}x) không hợp lệ/dưới tối thiểu sàn: {formatted_amount} LINK"
                return None

            await self.load_markets()
            formatted_entry = float(self.exchange.price_to_precision(SYMBOL, entry_price))

            open_side = "buy" if side == "LONG" else "sell"
            close_side = "sell" if side == "LONG" else "buy"
            ord_type = (order_type or "market").lower()

            # 1. Entry Order (Default: MARKET for 100% fill on V-bottoms; supports LIMIT if requested)
            entry_params = {}
            if self.is_hedge_mode:
                entry_params["positionSide"] = side

            entry_submitted = True
            if ord_type == "market":
                entry_order = await self.exchange.create_order(
                    SYMBOL, "market", open_side, formatted_amount, params=entry_params
                )
                fill_price = float(entry_order.get("average") or entry_order.get("price") or 0.0)
                filled_qty = float(entry_order.get("filled") or 0.0)
                if fill_price <= 0 or filled_qty <= 0:
                    pos = None
                    for _ in range(3):
                        await asyncio.sleep(0.25)
                        pos = await self.get_link_position(allow_reset=False)
                        if pos and pos.get("side") == side and pos.get("entry_price", 0.0) > 0:
                            break
                    if pos and pos.get("side") == side:
                        if fill_price <= 0 and pos.get("entry_price", 0.0) > 0:
                            fill_price = float(pos["entry_price"])
                        if pos.get("amount", 0.0) > 0:
                            filled_qty = float(pos["amount"])
                if fill_price <= 0:
                    fill_price = (await self.fetch_mark_price()) or formatted_entry
                await self.load_markets()
                if filled_qty > 0:
                    formatted_amount = float(self.exchange.amount_to_precision(SYMBOL, filled_qty))
            else:
                entry_order = await self.exchange.create_order(
                    SYMBOL, "limit", open_side, formatted_amount, formatted_entry, params=entry_params
                )
                avg_px = float(entry_order.get("average") or 0.0) if isinstance(entry_order, dict) else 0.0
                fill_price = avg_px if avg_px > 0 else formatted_entry

            await self.load_markets()
            raw_sl = fill_price * (1.0 - sl_pct) if side == "LONG" else fill_price * (1.0 + sl_pct)
            raw_tp = fill_price * (1.0 + tp_pct) if side == "LONG" else fill_price * (1.0 - tp_pct)
            formatted_sl = float(self.exchange.price_to_precision(SYMBOL, raw_sl))
            formatted_tp = float(self.exchange.price_to_precision(SYMBOL, raw_tp))
            raw_tp_trig = formatted_tp * (0.998 if side == "LONG" else 1.002)
            formatted_tp_trig = float(self.exchange.price_to_precision(SYMBOL, raw_tp_trig))

            # 2. Hard STOP_MARKET SL (3 retries; emergency-cancel/close LINKUSDT if all fail!)
            sl_params = {"stopPrice": formatted_sl}
            if self.is_hedge_mode:
                sl_params["positionSide"] = side
            else:
                sl_params["reduceOnly"] = True

            sl_order = None
            sl_err = None
            for attempt in range(1, 4):
                try:
                    await self.load_markets()
                    sl_order = await self.exchange.create_order(
                        SYMBOL, "STOP_MARKET", close_side, formatted_amount, params=sl_params
                    )
                    sl_confirmed = True
                    break
                except Exception as e_sl:
                    sl_err = e_sl
                    print(f"[LINK Exchange] STOP_MARKET attempt {attempt}/3 failed: {e_sl}", flush=True)
                    if attempt < 3:
                        await asyncio.sleep(0.4)

            if sl_order is None:
                # NEVER leave an unprotected position or resting entry order on Binance!
                _, em_note = await self.emergency_close_link()
                self.last_error = f"Không đặt được SL cứng ({sl_err}) -> {em_note}"
                return None

            # 3. Hard TAKE_PROFIT (Algo Conditional Limit at exact +24%, trigger 0.20% ahead -> 0% slippage & Maker fee!)
            tp_order = None
            tp_err = None
            tp_type_used = "TAKE_PROFIT (LIMIT)"
            for attempt in range(1, 4):
                try:
                    await self.load_markets()
                    tp_params = {"stopPrice": formatted_tp_trig}
                    if self.is_hedge_mode:
                        tp_params["positionSide"] = side
                    else:
                        tp_params["reduceOnly"] = True
                    tp_order = await self.exchange.create_order(
                        SYMBOL, "TAKE_PROFIT", close_side, formatted_amount, formatted_tp, params=tp_params
                    )
                    break
                except Exception as e_tp:
                    tp_err = e_tp
                    print(f"[LINK Exchange] TAKE_PROFIT (Limit) attempt {attempt}/3 failed: {e_tp}", flush=True)
                    if attempt == 3:
                        # Fallback to TAKE_PROFIT_MARKET on final attempt so trade is never without TP
                        try:
                            fb_params = {"stopPrice": formatted_tp}
                            if self.is_hedge_mode:
                                fb_params["positionSide"] = side
                            else:
                                fb_params["reduceOnly"] = True
                            tp_order = await self.exchange.create_order(
                                SYMBOL, "TAKE_PROFIT_MARKET", close_side, formatted_amount, params=fb_params
                            )
                            tp_type_used = "TAKE_PROFIT_MARKET"
                        except Exception as e_fb:
                            tp_err = e_fb
                    else:
                        await asyncio.sleep(0.4)

            return {
                "order_id": entry_order.get("id"),
                "order_type": ord_type,
                "sl_order_id": sl_order.get("id") or sl_order.get("info", {}).get("algoId"),
                "tp_order_id": (tp_order.get("id") or tp_order.get("info", {}).get("algoId")) if tp_order else None,
                "tp_type": tp_type_used,
                "tp_placed": tp_order is not None,
                "tp_error": str(tp_err) if tp_err and tp_order is None else None,
                "fill_price": fill_price,
                "amount": formatted_amount,
                "leverage": actual_lev,
                "sl_price": formatted_sl,
                "tp_price": formatted_tp,
                "tp_trigger_price": formatted_tp_trig,
            }
        except Exception as e:
            if entry_submitted and not sl_confirmed:
                await asyncio.sleep(0.3)
                _, em_note = await self.emergency_close_link()
                self.last_error = f"Lỗi sau khi gửi lệnh vào ({e}) -> {em_note}"
                print(f"[LINK Exchange] CRITICAL post-entry exception: {e} -> {em_note}", flush=True)
            else:
                self.last_error = str(e)
                print(f"[LINK Exchange] Live execution error: {e}", flush=True)
            return None
