"""Armored Multi-Coin Binance USD-M Futures Exchange Client for bot-squeeze (27 Coins).

SAFETY INVARIANT:
  - Read-only market data (`fetch_12h_klines_raw`) may scan all 30 coins to compute Macro Breadth.
  - EVERY trading/order/position method enforces `assert_tradable_symbol(symbol_raw)` which
    HARD-BLOCKS SOLUSDT, LINKUSDT, XRPUSDT and any symbol outside TRADABLE_27_SET!
"""
import asyncio
import os
import time
from typing import Dict, List, Optional, Tuple
import ccxt.async_support as ccxt_async
from dotenv import load_dotenv

from engine.strategy_squeeze_12h import (
    EXCLUDED_LIVE_COINS,
    SCAN_30_COINS,
    TRADABLE_27_SET,
    assert_tradable_symbol,
)

load_dotenv()


class SqueezeBinanceFutures:
    def __init__(self, api_key: Optional[str] = None, secret_key: Optional[str] = None):
        if api_key is None:
            self.api_key = os.getenv("BINANCE_API_KEY", "").strip()
        else:
            self.api_key = api_key.strip()
        if secret_key is None:
            self.secret_key = os.getenv("BINANCE_SECRET_KEY", "").strip()
        else:
            self.secret_key = secret_key.strip()
        self.is_hedge_mode: Optional[bool] = None
        self.last_error: Optional[str] = None
        self._last_reset_ts: float = 0.0
        self._last_pub_reset_ts: float = 0.0
        self._reset_lock = asyncio.Lock()
        self._pub_reset_lock = asyncio.Lock()
        self._markets_lock = asyncio.Lock()
        self._markets_loaded: bool = False
        self._id_to_ccxt: Dict[str, str] = {}
        self.exchange = self._build_exchange(with_auth=True)
        # Dedicated public-only client for 12H klines / mark prices / clock sync so a
        # transient public timeout NEVER resets or wipes markets on the live trading client!
        self.public_exchange = self._build_exchange(with_auth=False)

    @property
    def has_credentials(self) -> bool:
        return bool(self.api_key and self.secret_key)

    def _build_exchange(self, with_auth: bool = True):
        cfg = {
            "timeout": 12000,
            "enableRateLimit": True,
            "options": {
                "defaultType": "future",
                "fetchMarkets": ["linear"],
                "fetchCurrencies": False,
            },
        }
        if with_auth and self.has_credentials:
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
            self._markets_loaded = False
            self._id_to_ccxt = {}
            self.exchange = self._build_exchange(with_auth=True)
            if old:
                try:
                    await asyncio.wait_for(old.close(), timeout=3.0)
                except Exception:
                    pass

    async def reset_public_session(self):
        async with self._pub_reset_lock:
            now = time.time()
            if now - self._last_pub_reset_ts < 5.0:
                return
            self._last_pub_reset_ts = now
            old = self.public_exchange
            self.public_exchange = self._build_exchange(with_auth=False)
            if old:
                try:
                    await asyncio.wait_for(old.close(), timeout=3.0)
                except Exception:
                    pass

    async def close(self):
        for ex_obj in (self.exchange, self.public_exchange):
            try:
                await ex_obj.close()
            except Exception:
                pass

    async def load_markets(self, force: bool = False):
        async with self._markets_lock:
            if not self._markets_loaded or force or not self.exchange.markets:
                await self.exchange.load_markets(force)
                id_map: Dict[str, str] = {}
                for sym_ccxt, m in (self.exchange.markets or {}).items():
                    if m.get("linear") and m.get("swap"):
                        mid = str(m.get("id") or "").upper()
                        if mid:
                            id_map[mid] = sym_ccxt
                self._id_to_ccxt = id_map
                self._markets_loaded = True

    def resolve_ccxt_symbol(self, symbol_raw: str) -> str:
        """Map raw Binance symbol e.g. '1000SHIBUSDT' -> CCXT linear swap symbol e.g. '1000SHIB/USDT:USDT'."""
        sym_up = str(symbol_raw or "").upper().replace("/", "").replace(":USDT", "").strip()
        if sym_up in self._id_to_ccxt:
            return self._id_to_ccxt[sym_up]
        # Fallback lookup in markets_by_id
        by_id = getattr(self.exchange, "markets_by_id", None) or {}
        if sym_up in by_id:
            entry = by_id[sym_up]
            if isinstance(entry, list):
                for m in entry:
                    if m.get("linear") and m.get("swap"):
                        return m["symbol"]
                if entry:
                    return entry[0]["symbol"]
            elif isinstance(entry, dict) and "symbol" in entry:
                return entry["symbol"]
        if sym_up.endswith("USDT"):
            return f"{sym_up[:-4]}/USDT:USDT"
        return sym_up

    def get_symbol_limits(self, symbol_raw: str) -> Tuple[float, float]:
        """Return (min_amount, min_notional_usd) from loaded CCXT market metadata."""
        ccxt_sym = self.resolve_ccxt_symbol(symbol_raw)
        m = (self.exchange.markets or {}).get(ccxt_sym, {})
        limits = m.get("limits") or {}
        min_amt = float((limits.get("amount") or {}).get("min") or 0.0)
        min_cost = float((limits.get("cost") or {}).get("min") or 5.0)
        # Check Binance raw MIN_NOTIONAL filter too
        for flt in (m.get("info") or {}).get("filters", []):
            if flt.get("filterType") in ("MIN_NOTIONAL", "NOTIONAL"):
                mn = float(flt.get("notional") or flt.get("minNotional") or 0.0)
                if mn > min_cost:
                    min_cost = mn
        return min_amt, max(5.0, min_cost)

    async def ensure_hedge_mode_known(self):
        """Verify Hedge vs One-Way Mode with 3x retry.
        NEVER silently defaults to False on transient API error (would break 100% of orders on Hedge accounts!).
        """
        if self.is_hedge_mode is not None or not self.has_credentials:
            return
        last_err: Optional[Exception] = None
        for attempt in range(1, 4):
            try:
                res = await self.exchange.fapiPrivateGetPositionSideDual()
                if not isinstance(res, dict) or "dualSidePosition" not in res:
                    raise RuntimeError(f"Unexpected positionSide/dual response: {res}")
                val = res.get("dualSidePosition")
                if isinstance(val, str):
                    self.is_hedge_mode = val.lower() == "true"
                else:
                    self.is_hedge_mode = bool(val)
                return
            except Exception as e:
                last_err = e
                print(
                    f"[SQUEEZE Exchange] ensure_hedge_mode_known attempt {attempt}/3 failed: {e}",
                    flush=True,
                )
                if attempt < 3:
                    await asyncio.sleep(0.4 * attempt)
        # Leave self.is_hedge_mode = None so next call retries; refuse to guess!
        raise RuntimeError(f"Không xác minh được chế độ Hedge Mode Binance sau 3 lần thử: {last_err}")

    async def fetch_server_time_ms(self) -> int:
        srv = await self.public_exchange.fapiPublicGetTime()
        return int(srv.get("serverTime", int(time.time() * 1000)))

    async def fetch_12h_klines_raw(self, symbol_raw: str, limit: int = 200) -> List[list]:
        """Fetch raw Binance USD-M Futures 12H klines INCLUDING native field[9] taker_buy_base_asset_volume.
        Read-only; allowed for all SCAN_30_COINS. Uses isolated public_exchange!
        """
        sym_up = str(symbol_raw).upper().strip()
        params = {"symbol": sym_up, "interval": "12h", "limit": int(limit)}
        for attempt in range(3):
            try:
                return await self.public_exchange.fapiPublicGetKlines(params)
            except (ccxt_async.RequestTimeout, ccxt_async.NetworkError, asyncio.TimeoutError):
                if attempt == 0:
                    await self.reset_public_session()
                await asyncio.sleep(0.4 * (attempt + 1))
            except Exception:
                if attempt == 2:
                    raise
                await asyncio.sleep(0.5 * (attempt + 1))
        return []

    async def fetch_mark_price(self, symbol_raw: str) -> Optional[float]:
        try:
            res = await self.public_exchange.fapiPublicGetPremiumIndex({"symbol": str(symbol_raw).upper()})
            return float(res["markPrice"]) if res and "markPrice" in res else None
        except Exception:
            return None

    async def fetch_all_mark_prices(self) -> Dict[str, float]:
        """Single lightweight call fetching mark prices for all futures symbols."""
        try:
            res = await self.public_exchange.fapiPublicGetPremiumIndex()
            out = {}
            for item in res or []:
                s = str(item.get("symbol") or "").upper()
                mp = float(item.get("markPrice") or 0.0)
                if s and mp > 0:
                    out[s] = mp
            return out
        except Exception:
            return {}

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

    async def get_leverage_brackets(self, symbol_raw: str) -> List[Dict]:
        sym = assert_tradable_symbol(symbol_raw)
        if self.has_credentials:
            try:
                res = await self.exchange.fapiPrivateGetLeverageBracket({"symbol": sym})
                items = res if isinstance(res, list) else [res]
                for item in items:
                    if isinstance(item, dict) and item.get("symbol") == sym:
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
                print(f"[SQUEEZE Exchange] Warning fetching leverage brackets for {sym}: {e}", flush=True)

        return [
            {"floor": 0.0, "cap": 50000.0, "max_lev": 50},
            {"floor": 50000.0, "cap": 250000.0, "max_lev": 25},
            {"floor": 250000.0, "cap": 1000000.0, "max_lev": 20},
            {"floor": 1000000.0, "cap": 5000000.0, "max_lev": 10},
        ]

    async def get_all_tradable_positions_by_leg(self, allow_reset: bool = True) -> Dict[Tuple[str, str], Dict]:
        """Return live open positions keyed by (symbol, side) strictly filtered to TRADABLE_27_SET.
        Hedge-mode safe: preserves BOTH LONG and SHORT legs if they ever coexist on the same coin!
        NEVER returns SOLUSDT, LINKUSDT, or XRPUSDT.
        """
        if not self.has_credentials:
            return {}
        try:
            positions = await self.exchange.fapiPrivateV2GetPositionRisk()
        except (ccxt_async.RequestTimeout, ccxt_async.NetworkError, asyncio.TimeoutError):
            if not allow_reset:
                raise
            await self.reset_session()
            positions = await self.exchange.fapiPrivateV2GetPositionRisk()
        out: Dict[Tuple[str, str], Dict] = {}
        for p in positions or []:
            sym = str(p.get("symbol") or "").upper()
            if sym not in TRADABLE_27_SET or sym in EXCLUDED_LIVE_COINS:
                continue
            amt = float(p.get("positionAmt") or 0.0)
            if abs(amt) > 0:
                leg_side = "LONG" if amt > 0 else "SHORT"
                out[(sym, leg_side)] = {
                    "symbol": sym,
                    "side": leg_side,
                    "amount": abs(amt),
                    "entry_price": float(p.get("entryPrice") or 0.0),
                    "mark_price": float(p.get("markPrice") or 0.0),
                    "unrealized_pnl": float(p.get("unRealizedProfit") or 0.0),
                    "position_side": str(p.get("positionSide") or "BOTH").upper(),
                }
        return out

    async def get_all_tradable_positions(self, allow_reset: bool = True) -> Dict[str, Dict]:
        """JSON-safe view of live open positions strictly filtered to TRADABLE_27_SET."""
        by_leg = await self.get_all_tradable_positions_by_leg(allow_reset=allow_reset)
        out: Dict[str, Dict] = {}
        for (sym, leg_side), pos in by_leg.items():
            key = sym if sym not in out else f"{sym}_{leg_side}"
            out[key] = pos
        return out

    async def get_symbol_position(
        self, symbol_raw: str, side: Optional[str] = None, allow_reset: bool = True
    ) -> Optional[Dict]:
        """Inspect open position for ONE whitelisted symbol, optionally restricted to a specific leg ('LONG'/'SHORT')."""
        sym = assert_tradable_symbol(symbol_raw)
        if not self.has_credentials:
            return None
        side_up = side.upper() if side else None
        try:
            positions = await self.exchange.fapiPrivateV2GetPositionRisk({"symbol": sym})
        except (ccxt_async.RequestTimeout, ccxt_async.NetworkError, asyncio.TimeoutError):
            if not allow_reset:
                raise
            await self.reset_session()
            positions = await self.exchange.fapiPrivateV2GetPositionRisk({"symbol": sym})
        for p in positions or []:
            if str(p.get("symbol") or "").upper() == sym:
                amt = float(p.get("positionAmt") or 0.0)
                if abs(amt) > 0:
                    leg_side = "LONG" if amt > 0 else "SHORT"
                    if side_up and leg_side != side_up:
                        continue
                    return {
                        "symbol": sym,
                        "side": leg_side,
                        "amount": abs(amt),
                        "entry_price": float(p.get("entryPrice") or 0.0),
                        "mark_price": float(p.get("markPrice") or 0.0),
                        "unrealized_pnl": float(p.get("unRealizedProfit") or 0.0),
                        "position_side": str(p.get("positionSide") or "BOTH").upper(),
                    }
        return None

    async def get_symbol_open_orders(self, symbol_raw: str) -> Dict:
        """Inspect standard & algo open orders strictly for ONE whitelisted symbol."""
        sym = assert_tradable_symbol(symbol_raw)
        out: Dict = {"ok": False, "standard": [], "algo": []}
        if not self.has_credentials:
            return out
        std_ok = False
        algo_ok = False
        try:
            std = await self.exchange.fapiPrivateGetOpenOrders({"symbol": sym})
            out["standard"] = list(std or [])
            std_ok = True
        except Exception as e:
            print(f"[SQUEEZE Exchange] fetch open orders ({sym}) note: {e}", flush=True)
        try:
            alg = await self.exchange.fapiPrivateGetOpenAlgoOrders({"symbol": sym})
            out["algo"] = list(alg or [])
            algo_ok = True
        except Exception as e:
            print(f"[SQUEEZE Exchange] fetch open algo orders ({sym}) note: {e}", flush=True)
        out["ok"] = std_ok and algo_ok
        return out

    async def cancel_symbol_orders(self, symbol_raw: str, side: Optional[str] = None):
        """Cancel standard & algo open orders strictly for ONE whitelisted symbol.
        In Hedge Mode, if `side` ('LONG'/'SHORT') is provided, cancels ONLY orders belonging
        to that `positionSide` leg so an opposite leg's SL/TP is NEVER touched!
        """
        sym = assert_tradable_symbol(symbol_raw)
        if not self.has_credentials:
            return
        side_up = side.upper() if side else None
        if side_up and self.is_hedge_mode:
            ords = await self.get_symbol_open_orders(sym)
            for o in ords.get("standard", []):
                ps = str(o.get("positionSide") or "BOTH").upper()
                if ps in (side_up, "BOTH") and o.get("orderId") is not None:
                    try:
                        await self.exchange.fapiPrivateDeleteOrder({"symbol": sym, "orderId": o["orderId"]})
                    except Exception as e:
                        print(f"[SQUEEZE Exchange] cancel std order ({sym} {side_up} id={o.get('orderId')}) note: {e}", flush=True)
            for o in ords.get("algo", []):
                ps = str(o.get("positionSide") or "BOTH").upper()
                if ps in (side_up, "BOTH") and o.get("algoId") is not None:
                    try:
                        await self.exchange.fapiPrivateDeleteAlgoOrder({"symbol": sym, "algoId": o["algoId"]})
                    except Exception as e:
                        print(f"[SQUEEZE Exchange] cancel algo order ({sym} {side_up} id={o.get('algoId')}) note: {e}", flush=True)
            return

        try:
            await self.exchange.fapiPrivateDeleteAllOpenOrders({"symbol": sym})
        except Exception as e:
            print(f"[SQUEEZE Exchange] cancel std orders ({sym}) note: {e}", flush=True)
        try:
            await self.exchange.fapiPrivateDeleteAlgoOpenOrders({"symbol": sym})
        except Exception as e:
            print(f"[SQUEEZE Exchange] cancel algo orders ({sym}) note: {e}", flush=True)

    async def close_symbol_position(self, symbol_raw: str, side: Optional[str] = None) -> Optional[float]:
        """Cancel resting orders and close any open position strictly for ONE whitelisted symbol (and leg if given) via MARKET."""
        sym = assert_tradable_symbol(symbol_raw)
        if not self.has_credentials:
            return None
        await self.load_markets()
        await self.ensure_hedge_mode_known()
        await self.cancel_symbol_orders(sym, side=side)
        pos = await self.get_symbol_position(sym, side=side, allow_reset=False)
        if not pos:
            return None
        await self.load_markets()
        ccxt_sym = self.resolve_ccxt_symbol(sym)
        close_side = "sell" if pos["side"] == "LONG" else "buy"
        close_amt = float(self.exchange.amount_to_precision(ccxt_sym, pos["amount"]))
        params = {}
        if self.is_hedge_mode:
            params["positionSide"] = pos["position_side"] if pos["position_side"] in ("LONG", "SHORT") else pos["side"]
        else:
            params["reduceOnly"] = True
        order = await self.exchange.create_order(ccxt_sym, "market", close_side, close_amt, params=params)
        return float(order.get("average") or order.get("price") or pos["mark_price"] or 0.0)

    async def _emergency_close_leg(self, sym: str, side: str) -> Tuple[bool, str]:
        """Best-effort 3x-retry emergency close for ONE (sym, side) leg if SL could not be confirmed."""
        last_em_err: Optional[Exception] = None
        for attempt in range(1, 4):
            try:
                px = await self.close_symbol_position(sym, side=side)
                if px is not None:
                    return True, f"đã TỰ ĐÓNG khẩn vị thế {sym} ({side}) @ {px}"
                return True, f"không còn vị thế {sym} ({side}) mở trên sàn (đã dọn lệnh chờ)"
            except Exception as e_em:
                last_em_err = e_em
                print(
                    f"[SQUEEZE Exchange] CRITICAL {sym} ({side}) emergency close attempt {attempt}/3 failed: {e_em}",
                    flush=True,
                )
                if attempt < 3:
                    await asyncio.sleep(0.5 * attempt)
        return False, f"KHẨN CẤP: LỖI TỰ ĐÓNG {sym} ({side}) ({last_em_err}) — CẦN KIỂM TRA SÀN NGAY!"

    async def place_conditional_order(
        self, symbol_raw: str, order_type: str, side: str, amount: float, stop_price: float
    ) -> Optional[Dict]:
        """Place STOP_MARKET, TAKE_PROFIT (Algo Conditional Limit), or TAKE_PROFIT_MARKET for ONE whitelisted symbol."""
        sym = assert_tradable_symbol(symbol_raw)
        if not self.has_credentials:
            return None
        try:
            await self.load_markets()
            await self.ensure_hedge_mode_known()
            ccxt_sym = self.resolve_ccxt_symbol(sym)
            close_side = "sell" if side == "LONG" else "buy"
            fmt_amt = float(self.exchange.amount_to_precision(ccxt_sym, amount))
            fmt_stop = float(self.exchange.price_to_precision(ccxt_sym, stop_price))
            if fmt_amt <= 0 or fmt_stop <= 0:
                return None

            ord_type_up = (order_type or "").upper()
            if ord_type_up == "TAKE_PROFIT":
                # Algo Conditional Limit TP: trigger 0.20% ahead of limit TP so it fills as Maker (0.02%)
                raw_trig = fmt_stop * (0.998 if side == "LONG" else 1.002)
                mark_now = await self.fetch_mark_price(sym) or 0.0
                if mark_now > 0:
                    if side == "LONG" and raw_trig <= mark_now * 1.001:
                        raw_trig = fmt_stop
                    elif side == "SHORT" and raw_trig >= mark_now * 0.999:
                        raw_trig = fmt_stop
                await self.load_markets()
                fmt_trig = float(self.exchange.price_to_precision(ccxt_sym, raw_trig))
                params = {"stopPrice": fmt_trig}
                if self.is_hedge_mode:
                    params["positionSide"] = side
                else:
                    params["reduceOnly"] = True
                try:
                    return await self.exchange.create_order(
                        ccxt_sym, "TAKE_PROFIT", close_side, fmt_amt, fmt_stop, params=params
                    )
                except Exception as e_tp_lim:
                    print(f"[SQUEEZE Exchange] {sym} TAKE_PROFIT (Limit) fallback to TAKE_PROFIT_MARKET: {e_tp_lim}", flush=True)
                    ord_type_up = "TAKE_PROFIT_MARKET"

            params = {"stopPrice": fmt_stop}
            if self.is_hedge_mode:
                params["positionSide"] = side
            else:
                params["reduceOnly"] = True
            return await self.exchange.create_order(
                ccxt_sym, ord_type_up, close_side, fmt_amt, params=params
            )
        except Exception as e:
            print(f"[SQUEEZE Exchange] place_conditional_order({sym}, {order_type}) error: {e}", flush=True)
            return None

    async def execute_live_trade(
        self,
        symbol_raw: str,
        side: str,
        amount: float,
        leverage: int,
        sl_pct: float = 0.015,
        tp_pct: float = 0.225,
    ) -> Optional[Dict]:
        """Execute ONE whitelisted 27-coin live trade on Binance USD-M Futures:
        1) MARKET entry (verified optimal vs Limit which had adverse selection).
        2) Hard STOP_MARKET SL at fill * (1 -/+ sl_pct), retried 3x;
           ANY exception after MARKET submission before SL is confirmed IMMEDIATELY triggers
           emergency close of ONLY this (symbol, side) leg (never leaves a naked position!).
        3) Hard TAKE_PROFIT (Algo Conditional Limit) at fill * (1 +/- tp_pct), trigger 0.20% ahead,
           retried 3x with auto-fallback to TAKE_PROFIT_MARKET on final attempt.
        """
        sym = assert_tradable_symbol(symbol_raw)
        self.last_error = None
        if not self.has_credentials:
            self.last_error = "Chưa cấu hình BINANCE_API_KEY / BINANCE_SECRET_KEY"
            return None

        entry_submitted = False
        sl_confirmed = False
        try:
            await self.load_markets()
            await self.ensure_hedge_mode_known()
            ccxt_sym = self.resolve_ccxt_symbol(sym)

            try:
                await self.exchange.set_margin_mode("CROSSED", ccxt_sym)
            except Exception as e_mm:
                if "-4046" not in str(e_mm) and "No need to change margin type" not in str(e_mm):
                    print(f"[SQUEEZE Exchange] {sym} set_margin_mode(CROSSED) note: {e_mm}", flush=True)

            lev_used = max(1, int(leverage))
            lev_candidates = []
            for lv in [lev_used, 25, 20, 15, 10, 5, 3, 1]:
                if 1 <= lv <= lev_used and lv not in lev_candidates:
                    lev_candidates.append(lv)
            for lv in lev_candidates:
                try:
                    await self.exchange.set_leverage(lv, ccxt_sym)
                    lev_used = lv
                    break
                except Exception as e_lev:
                    print(f"[SQUEEZE Exchange] {sym} set_leverage({lv}x) warning: {e_lev}", flush=True)

            await self.load_markets()
            formatted_amount = float(self.exchange.amount_to_precision(ccxt_sym, amount))
            min_amt, min_cost = self.get_symbol_limits(sym)
            mark_px = await self.fetch_mark_price(sym) or 0.0
            if formatted_amount <= 0 or (min_amt > 0 and formatted_amount < min_amt):
                self.last_error = f"{sym}: Khối lượng {formatted_amount} < tối thiểu {min_amt}"
                return None
            if mark_px > 0 and formatted_amount * mark_px < min_cost:
                self.last_error = f"{sym}: Notional ${formatted_amount * mark_px:.2f} < tối thiểu ${min_cost:.2f}"
                return None

            open_side = "buy" if side == "LONG" else "sell"
            close_side = "sell" if side == "LONG" else "buy"

            # 1. MARKET Entry
            entry_params = {}
            if self.is_hedge_mode:
                entry_params["positionSide"] = side

            entry_submitted = True
            entry_order = await self.exchange.create_order(
                ccxt_sym, "market", open_side, formatted_amount, params=entry_params
            )
            fill_price = float(entry_order.get("average") or entry_order.get("price") or 0.0)
            if fill_price <= 0:
                await asyncio.sleep(0.25)
                pos = await self.get_symbol_position(sym, side=side, allow_reset=False)
                fill_price = pos["entry_price"] if pos else (mark_px or 0.0)
            if fill_price <= 0:
                _, em_note = await self._emergency_close_leg(sym, side)
                self.last_error = f"{sym}: Không đọc được giá khớp fill_price -> {em_note}"
                return None

            await self.load_markets()
            raw_sl = fill_price * (1.0 - sl_pct) if side == "LONG" else fill_price * (1.0 + sl_pct)
            raw_tp = fill_price * (1.0 + tp_pct) if side == "LONG" else fill_price * (1.0 - tp_pct)
            formatted_sl = float(self.exchange.price_to_precision(ccxt_sym, raw_sl))
            formatted_tp = float(self.exchange.price_to_precision(ccxt_sym, raw_tp))
            raw_tp_trig = formatted_tp * (0.998 if side == "LONG" else 1.002)
            formatted_tp_trig = float(self.exchange.price_to_precision(ccxt_sym, raw_tp_trig))

            # 2. Hard STOP_MARKET SL (3 retries; emergency-close ONLY this (symbol, side) leg if all fail!)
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
                        ccxt_sym, "STOP_MARKET", close_side, formatted_amount, params=sl_params
                    )
                    sl_confirmed = True
                    break
                except Exception as e_sl:
                    sl_err = e_sl
                    print(f"[SQUEEZE Exchange] {sym} STOP_MARKET attempt {attempt}/3 failed: {e_sl}", flush=True)
                    if attempt < 3:
                        await asyncio.sleep(0.4)

            if sl_order is None:
                _, em_note = await self._emergency_close_leg(sym, side)
                self.last_error = f"{sym}: Không đặt được SL cứng ({sl_err}) -> {em_note}"
                return None

            # 3. Hard TAKE_PROFIT (Algo Conditional Limit at exact +22.5%, trigger 0.20% ahead; fallback MARKET on try 3)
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
                        ccxt_sym, "TAKE_PROFIT", close_side, formatted_amount, formatted_tp, params=tp_params
                    )
                    break
                except Exception as e_tp:
                    tp_err = e_tp
                    print(f"[SQUEEZE Exchange] {sym} TAKE_PROFIT (Limit) attempt {attempt}/3 failed: {e_tp}", flush=True)
                    if attempt == 3:
                        try:
                            fb_params = {"stopPrice": formatted_tp}
                            if self.is_hedge_mode:
                                fb_params["positionSide"] = side
                            else:
                                fb_params["reduceOnly"] = True
                            tp_order = await self.exchange.create_order(
                                ccxt_sym, "TAKE_PROFIT_MARKET", close_side, formatted_amount, params=fb_params
                            )
                            tp_type_used = "TAKE_PROFIT_MARKET"
                        except Exception as e_fb:
                            tp_err = e_fb
                    else:
                        await asyncio.sleep(0.4)

            return {
                "symbol": sym,
                "order_id": str(entry_order.get("id") or ""),
                "sl_order_id": str(sl_order.get("id") or sl_order.get("info", {}).get("algoId") or ""),
                "tp_order_id": str(tp_order.get("id") or tp_order.get("info", {}).get("algoId") or "") if tp_order else None,
                "tp_type": tp_type_used,
                "tp_placed": tp_order is not None,
                "tp_error": str(tp_err) if tp_err and tp_order is None else None,
                "fill_price": fill_price,
                "amount": formatted_amount,
                "leverage": lev_used,
                "sl_price": formatted_sl,
                "tp_price": formatted_tp,
                "tp_trigger_price": formatted_tp_trig,
            }
        except Exception as e:
            if entry_submitted and not sl_confirmed:
                await asyncio.sleep(0.3)
                _, em_note = await self._emergency_close_leg(sym, side)
                self.last_error = f"{sym}: Lỗi sau lệnh MARKET ({e}) -> {em_note}"
                print(f"[SQUEEZE Exchange] CRITICAL post-entry exception ({sym} {side}): {e} -> {em_note}", flush=True)
            else:
                self.last_error = f"{sym}: {e}"
                print(f"[SQUEEZE Exchange] Live execution error ({sym}): {e}", flush=True)
            return None

    async def fetch_closed_trade_summary(self, symbol_raw: str, start_time_ms: int, side: str) -> Dict:
        """Fetch exact realized PnL, fees, funding, and VWAP exit price for a closed whitelisted symbol."""
        sym = assert_tradable_symbol(symbol_raw)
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
        since = max(0, int(start_time_ms) - 15_000)
        ut_since = max(since, now_ms - 6 * 86400 * 1000)
        close_side_upper = "SELL" if side == "LONG" else "BUY"
        pos_side = "LONG" if side == "LONG" else "SHORT"

        try:
            fills = await self.exchange.fapiPrivateGetUserTrades({
                "symbol": sym,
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
            print(f"[SQUEEZE Exchange] userTrades ({sym}) warning: {e}", flush=True)

        try:
            all_incomes: List[Dict] = []
            cursor = since
            for _ in range(5):
                batch = await self.exchange.fapiPrivateGetIncome({
                    "symbol": sym,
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
            print(f"[SQUEEZE Exchange] income ({sym}) warning: {e}", flush=True)

        out["net_pnl"] = out["realized_pnl"] + out["commission"] + out["funding_fee"]
        return out
