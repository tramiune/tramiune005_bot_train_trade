import asyncio
import ccxt.async_support as ccxt_async
import os
import time
from dotenv import load_dotenv

load_dotenv()

class BinanceFutures:
    def __init__(self, api_key: str = None, secret_key: str = None):
        if api_key is None:
            self.api_key = (os.getenv("BINANCE_API_KEY") or "").strip()
        else:
            self.api_key = api_key.strip()
        if secret_key is None:
            self.secret_key = (os.getenv("BINANCE_SECRET_KEY") or "").strip()
        else:
            self.secret_key = secret_key.strip()
        self.testnet = os.getenv("TESTNET", "true").lower() == "true"
        # Mặc định dự phòng Hedge Mode (True) cho 2 nick thực chiến; luôn xác minh lại qua Binance API
        self.is_hedge_mode = os.getenv("DEFAULT_HEDGE_MODE", "true").strip().lower() != "false"
        self._hedge_mode_verified = False
        self.last_error = None
        self._last_reset_ts = 0.0
        self._reset_lock = asyncio.Lock()
        self._markets_lock = asyncio.Lock()
        self.exchange = self._build_exchange()

    def _build_exchange(self):
        return ccxt_async.binance({
            'apiKey': self.api_key,
            'secret': self.secret_key,
            'timeout': 7000,
            'enableRateLimit': True,
            'options': {
                'defaultType': 'future',
                'fetchMarkets': ['linear'],
                'fetchCurrencies': False,
            }
        })

    async def reset_session(self):
        async with self._reset_lock:
            now = time.time()
            if now - self._last_reset_ts < 5.0:
                return
            self._last_reset_ts = now
            old = self.exchange
            self.exchange = self._build_exchange()
            print("[BinanceFutures] Rebuilt HTTP session (fresh CloudFront DNS & TCP pool).")
            if old:
                try:
                    await asyncio.wait_for(old.close(), timeout=3.0)
                except Exception:
                    pass
            
    async def close(self):
        await self.exchange.close()

    async def _fetch_ohlcv_once(self, symbol: str, timeframe: str, limit: int, params: dict):
        try:
            return await self.exchange.fetch_ohlcv(symbol, timeframe, limit=limit, params=params)
        except (ccxt_async.RequestTimeout, ccxt_async.NetworkError, asyncio.TimeoutError):
            await self.reset_session()
            return await self.exchange.fetch_ohlcv(symbol, timeframe, limit=limit, params=params)
        
    async def fetch_ohlcv(self, symbol: str, timeframe: str = '1h', limit: int = 250, fresh: bool = False):
        now_end = int(time.time() * 1000) + 999 if fresh else None
        if limit <= 1000:
            params = {'endTime': now_end} if now_end is not None else {}
            return await self._fetch_ohlcv_once(symbol, timeframe, limit, params)
        all_candles = []
        end_time = now_end
        remaining = limit
        while remaining > 0:
            batch_limit = min(remaining, 1000)
            params = {'endTime': end_time} if end_time is not None else {}
            batch = await self._fetch_ohlcv_once(symbol, timeframe, batch_limit, params)
            if not batch:
                break
            all_candles = batch + all_candles
            end_time = int(batch[0][0]) - 1
            remaining -= len(batch)
            if len(batch) < batch_limit:
                break
        dedup = {int(c[0]): c for c in all_candles}
        sorted_candles = [dedup[k] for k in sorted(dedup.keys())]
        return sorted_candles[-limit:]
        
    async def get_balance(self, coin: str = 'USDT'):
        balance = await self.exchange.fetch_balance()
        if coin in balance['total']:
            return balance['total'][coin]
        return 0.0

    async def get_balance_details(self, coin: str = 'USDT', allow_reset: bool = True):
        try:
            balance = await self.exchange.fetch_balance()
        except (ccxt_async.RequestTimeout, ccxt_async.NetworkError, asyncio.TimeoutError):
            if not allow_reset:
                raise
            await self.reset_session()
            balance = await self.exchange.fetch_balance()
        coin_data = balance.get(coin, {}) if isinstance(balance, dict) else {}
        total_bal = float(coin_data.get('total') or balance.get('total', {}).get(coin, 0.0) or 0.0)
        free_bal = float(coin_data.get('free') or balance.get('free', {}).get(coin, 0.0) or 0.0)
        return total_bal, free_bal

    async def ensure_hedge_mode_known(self):
        """Verify Binance Hedge vs One-Way Mode with 3x retry.
        - NEVER poisons is_hedge_mode=False on transient network errors!
        - Keeps _hedge_mode_verified=False if all 3 attempts fail so the next call re-verifies with Binance.
        """
        if self._hedge_mode_verified or not (self.api_key and self.secret_key):
            return
        for attempt in range(1, 4):
            try:
                res = await self.exchange.fapiPrivateGetPositionSideDual()
                if isinstance(res, dict) and 'dualSidePosition' in res:
                    val = res.get('dualSidePosition')
                    self.is_hedge_mode = (val.lower() == 'true') if isinstance(val, str) else bool(val)
                    self._hedge_mode_verified = True
                    return
            except Exception as e:
                print(f"[BinanceFutures] ensure_hedge_mode_known attempt {attempt}/3 warning: {e}", flush=True)
                if attempt < 3:
                    await asyncio.sleep(0.4 * attempt)
        print(
            f"[BinanceFutures] Could not verify Hedge Mode after 3 attempts; keeping safe default "
            f"is_hedge_mode={self.is_hedge_mode} (will retry verification on next call).",
            flush=True,
        )

    async def get_symbol_position(self, symbol: str, allow_reset: bool = True):
        """Return live open position strictly for `symbol`, or None if flat (retries 1x on network blip)."""
        if not (self.api_key and self.secret_key):
            return None
        symbol_raw = symbol.replace('/', '')
        try:
            positions = await self.exchange.fapiPrivateV2GetPositionRisk({'symbol': symbol_raw})
        except (ccxt_async.RequestTimeout, ccxt_async.NetworkError, asyncio.TimeoutError):
            if not allow_reset:
                raise
            await self.reset_session()
            positions = await self.exchange.fapiPrivateV2GetPositionRisk({'symbol': symbol_raw})
        for p in (positions or []):
            if p.get('symbol') == symbol_raw:
                amt = float(p.get('positionAmt', 0.0))
                if abs(amt) > 0:
                    return {
                        'side': 'LONG' if amt > 0 else 'SHORT',
                        'amount': abs(amt),
                        'entry_price': float(p.get('entryPrice', 0.0)),
                        'mark_price': float(p.get('markPrice', 0.0)),
                        'unrealized_pnl': float(p.get('unRealizedProfit', 0.0)),
                        'position_side': p.get('positionSide', 'BOTH'),
                    }
        return None

    async def get_symbol_open_orders(self, symbol: str):
        """Inspect standard & algo open orders strictly for `symbol`.
        Sets ok=True ONLY when both queries succeed (prevents false Watchdog auto-heal on API blip).
        """
        out = {'ok': False, 'standard': [], 'algo': []}
        if not (self.api_key and self.secret_key):
            return out
        symbol_raw = symbol.replace('/', '')
        std_ok = False
        algo_ok = False
        try:
            std = await self.exchange.fapiPrivateGetOpenOrders({'symbol': symbol_raw})
            out['standard'] = list(std or [])
            std_ok = True
        except Exception as e:
            print(f"[{symbol}] fetch open orders note: {e}", flush=True)
        try:
            alg = await self.exchange.fapiPrivateGetOpenAlgoOrders({'symbol': symbol_raw})
            out['algo'] = list(alg or [])
            algo_ok = True
        except Exception as e:
            print(f"[{symbol}] fetch open algo orders note: {e}", flush=True)
        out['ok'] = std_ok and algo_ok
        return out

    async def place_conditional_order(self, symbol: str, order_type: str, side: str, amount: float, stop_price: float):
        """Place STOP_MARKET or TAKE_PROFIT_MARKET strictly for `symbol` (Hedge-Mode safe)."""
        if not (self.api_key and self.secret_key):
            return None
        try:
            await self.load_markets()
            await self.ensure_hedge_mode_known()
            close_side = 'sell' if side == 'LONG' else 'buy'
            fmt_amt = float(self.exchange.amount_to_precision(symbol, amount))
            fmt_stop = float(self.exchange.price_to_precision(symbol, stop_price))
            if fmt_amt <= 0 or fmt_stop <= 0:
                return None
            params = {'stopPrice': fmt_stop}
            if self.is_hedge_mode:
                params['positionSide'] = side
            else:
                params['reduceOnly'] = True
            return await self.exchange.create_order(symbol, order_type, close_side, fmt_amt, params=params)
        except Exception as e:
            print(f"[{symbol}] place_conditional_order({order_type}) error: {e}", flush=True)
            return None

    async def fetch_closed_trade_summary(self, symbol: str, start_time_ms: int, side: str):
        """Fetch exact Binance realized PnL, commission, funding, and VWAP exit price for a closed trade.
        Clamps userTrades to <=6 days (Binance 7d window) and paginates income limit=1000 with (tranId, incomeType) dedup.
        """
        out = {
            'has_fills': False,
            'exit_price': None,
            'realized_pnl': 0.0,
            'commission': 0.0,
            'funding_fee': 0.0,
            'net_pnl': 0.0,
            'fill_count': 0,
        }
        if not (self.api_key and self.secret_key):
            return out
        symbol_raw = symbol.replace('/', '')
        now_ms = int(time.time() * 1000)
        since = max(0, int(start_time_ms) - 5000)
        ut_since = max(since, now_ms - 6 * 86400 * 1000)
        close_side_upper = 'SELL' if side == 'LONG' else 'BUY'
        pos_side = 'LONG' if side == 'LONG' else 'SHORT'

        try:
            fills = await self.exchange.fapiPrivateGetUserTrades({
                'symbol': symbol_raw,
                'startTime': ut_since,
                'limit': 200,
            })
            valid = [
                f for f in (fills or [])
                if int(f.get('time', 0)) >= since
                and f.get('positionSide', 'BOTH') in (pos_side, 'BOTH')
            ]
            closing = [
                f for f in valid
                if str(f.get('side', '')).upper() == close_side_upper
                or abs(float(f.get('realizedPnl') or 0.0)) > 0.0
            ]
            if closing:
                out['has_fills'] = True
                out['fill_count'] = len(valid)
                tot_q = sum(float(f.get('qty') or 0.0) for f in closing)
                if tot_q > 0:
                    out['exit_price'] = sum(
                        float(f.get('price') or 0.0) * float(f.get('qty') or 0.0) for f in closing
                    ) / tot_q
                out['realized_pnl'] = sum(float(f.get('realizedPnl') or 0.0) for f in valid)
                out['commission'] = -sum(
                    abs(float(f.get('commission') or 0.0))
                    for f in valid
                    if str(f.get('commissionAsset', 'USDT')).upper() == 'USDT'
                )
        except Exception as e:
            print(f"[{symbol}] userTrades fetch warning: {e}", flush=True)

        try:
            all_incomes = []
            cursor = since
            for _ in range(10):
                batch = await self.exchange.fapiPrivateGetIncome({
                    'symbol': symbol_raw,
                    'startTime': cursor,
                    'limit': 1000,
                })
                if not batch:
                    break
                all_incomes.extend(batch)
                if len(batch) < 1000:
                    break
                last_t = int(batch[-1].get('time', cursor))
                if last_t <= cursor:
                    break
                cursor = last_t + 1

            seen_tran = set()
            inc_real = 0.0
            inc_comm = 0.0
            inc_fund = 0.0
            for it in all_incomes:
                tid = it.get('tranId')
                t = it.get('incomeType', '')
                if tid is not None:
                    key = (tid, t)
                    if key in seen_tran:
                        continue
                    seen_tran.add(key)
                if str(it.get('asset', 'USDT')).upper() != 'USDT':
                    continue
                v = float(it.get('income', 0.0))
                if t == 'REALIZED_PNL':
                    inc_real += v
                elif t == 'COMMISSION':
                    inc_comm += v
                elif t == 'FUNDING_FEE':
                    inc_fund += v
            out['funding_fee'] = inc_fund
            if abs(inc_real) > 0.0:
                out['has_fills'] = True
                out['realized_pnl'] = inc_real
            if abs(inc_comm) > 0.0:
                out['commission'] = inc_comm
        except Exception as e:
            print(f"[{symbol}] income fetch warning: {e}", flush=True)

        out['net_pnl'] = out['realized_pnl'] + out['commission'] + out['funding_fee']
        return out

    async def get_leverage_brackets(self, symbol: str):
        symbol_raw = symbol.replace('/', '')
        try:
            res = await self.exchange.fapiPrivateGetLeverageBracket({'symbol': symbol_raw})
            items = res if isinstance(res, list) else [res]
            for item in items:
                if isinstance(item, dict) and item.get('symbol') == symbol_raw:
                    raw_brackets = item.get('brackets', [])
                    parsed = []
                    for b in raw_brackets:
                        parsed.append({
                            'floor': float(b.get('notionalFloor', 0.0)),
                            'cap': float(b.get('notionalCap', 1e12)),
                            'max_lev': int(b.get('initialLeverage', 20)),
                        })
                    if parsed:
                        parsed.sort(key=lambda x: x['floor'])
                        return parsed
        except Exception as e:
            print(f"[{symbol}] Warning fetching live leverage brackets: {e}")

        if symbol_raw == 'XRPUSDT':
            return [
                {'floor': 0.0, 'cap': 40000.0, 'max_lev': 100},
                {'floor': 40000.0, 'cap': 80000.0, 'max_lev': 75},
                {'floor': 80000.0, 'cap': 150000.0, 'max_lev': 50},
                {'floor': 150000.0, 'cap': 400000.0, 'max_lev': 40},
                {'floor': 400000.0, 'cap': 1000000.0, 'max_lev': 25},
                {'floor': 1000000.0, 'cap': 2000000.0, 'max_lev': 20},
                {'floor': 2000000.0, 'cap': 10000000.0, 'max_lev': 10},
            ]
        return [{'floor': 0.0, 'cap': 1000000.0, 'max_lev': 50}]
        
    async def create_market_order(self, symbol: str, side: str, amount: float):
        try:
            order = await self.exchange.create_order(symbol, 'market', side, amount)
            return order
        except Exception as e:
            print(f"Error creating order: {e}")
            return None
            
    async def set_leverage(self, symbol: str, leverage: int):
        try:
            await self.exchange.set_leverage(leverage, symbol)
            return True
        except Exception as e:
            print(f"Error setting leverage: {e}")
            return False

    async def load_markets(self, force: bool = False):
        async with self._markets_lock:
            if force or not self.exchange.markets:
                await self.exchange.load_markets(force)

    async def close_position(self, symbol: str, raise_on_error: bool = False) -> bool:
        """Cancels all open orders and closes any open position for the symbol with a MARKET order.
        Returns True if closed cleanly (or already flat), False on failure (or re-raises if raise_on_error=True).
        """
        try:
            await self.load_markets()
            symbol_raw = symbol.replace('/', '')
            await self.ensure_hedge_mode_known()

            # 1. Cancel all resting orders (independent try blocks so std error never skips algo cancel!)
            try:
                await self.exchange.fapiPrivateDeleteAllOpenOrders({'symbol': symbol_raw})
            except Exception as e_std:
                print(f"[{symbol}] cancel std orders note: {e_std}", flush=True)
            try:
                await self.exchange.fapiPrivateDeleteAlgoOpenOrders({'symbol': symbol_raw})
            except Exception as e_alg:
                print(f"[{symbol}] cancel algo orders note: {e_alg}", flush=True)

            # 2. Check position & close via MARKET
            positions = await self.exchange.fapiPrivateV2GetPositionRisk({'symbol': symbol_raw})
            for p in (positions or []):
                if p.get('symbol') == symbol_raw:
                    amt = float(p.get('positionAmt') or 0.0)
                    if abs(amt) > 0:
                        await self.load_markets()
                        close_side = 'sell' if amt > 0 else 'buy'
                        close_amt = float(self.exchange.amount_to_precision(symbol, abs(amt)))
                        pos_side_raw = str(p.get('positionSide') or 'BOTH').upper()
                        if pos_side_raw in ('LONG', 'SHORT'):
                            self.is_hedge_mode = True
                            self._hedge_mode_verified = True
                        elif pos_side_raw == 'BOTH':
                            self.is_hedge_mode = False
                            self._hedge_mode_verified = True
                        params = {}
                        if self.is_hedge_mode:
                            params['positionSide'] = pos_side_raw if pos_side_raw in ('LONG', 'SHORT') else ('LONG' if amt > 0 else 'SHORT')
                        else:
                            params['reduceOnly'] = True
                        print(f"[{symbol}] Closing open {pos_side_raw} position of {close_amt} via MARKET {close_side}...", flush=True)
                        await self.exchange.create_order(symbol, 'market', close_side, close_amt, params=params)
            return True
        except Exception as e:
            print(f"[{symbol}] Error closing position: {e}", flush=True)
            if raise_on_error:
                raise
            return False

    async def emergency_close_symbol(self, symbol: str):
        """3x-retry emergency cancel & close with live flat-position verification (NEVER lies on failure!)."""
        last_err = None
        for attempt in range(1, 4):
            try:
                await self.close_position(symbol, raise_on_error=True)
                await asyncio.sleep(0.3)
                rem = await self.get_symbol_position(symbol, allow_reset=False)
                if rem is None:
                    return True, f"đã TỰ HỦY/ĐÓNG KHẨN sạch {symbol} (xác nhận vị thế = 0 trên sàn)"
                last_err = f"vẫn còn vị thế {rem['side']} {rem['amount']} trên sàn sau khi đóng"
            except Exception as e_em:
                last_err = e_em
                print(f"[{symbol}] CRITICAL emergency close attempt {attempt}/3 failed: {e_em}", flush=True)
            if attempt < 3:
                await asyncio.sleep(0.5 * attempt)
        return False, f"KHẨN CẤP: LỖI TỰ ĐÓNG {symbol} ({last_err}) — KIỂM TRA BINANCE NGAY!"

    async def execute_full_trade(self, symbol: str, side: str, amount: float, entry_price: float, sl_price: float, tp_price: float, tp2_price: float = 0.0, order_type: str = "limit"):
        """Armored execution strictly scoped to `symbol` (Zero Naked Position guarantee):
        1) Entry order: MARKET (for SOL 4H trend-following: zero missed waves) or LIMIT (for XRP 5m)
        2) Hard STOP_MARKET SL retried 3x; ANY exception or failure after entry submission before SL is
           confirmed IMMEDIATELY cancels resting entry & emergency-closes any filled position on `symbol`!
        3) TAKE_PROFIT_MARKET TP (single or 50/50 split) retried 3x; if TP fails while SL is safely placed,
           still returns entry_order with tp_placed=False so DB tracks the live trade & 60s Watchdog heals TP!
        """
        self.last_error = None
        entry_submitted = False
        sl_confirmed = False
        try:
            await self.load_markets()
            await self.ensure_hedge_mode_known()

            # 1. Format precisions
            formatted_amount = float(self.exchange.amount_to_precision(symbol, amount))
            if formatted_amount <= 0:
                self.last_error = f"Khối lượng sau làm tròn không hợp lệ: {formatted_amount}"
                return None
            formatted_sl = float(self.exchange.price_to_precision(symbol, sl_price))
            formatted_tp = float(self.exchange.price_to_precision(symbol, tp_price)) if tp_price > 0 else 0.0
            formatted_tp2 = float(self.exchange.price_to_precision(symbol, tp2_price)) if tp2_price > 0 else 0.0
            formatted_entry = float(self.exchange.price_to_precision(symbol, entry_price))

            pos_side = 'LONG' if side == 'buy' else 'SHORT'
            close_side = 'sell' if side == 'buy' else 'buy'

            # 2. Entry Order (MARKET for SOL trend reversal; LIMIT for XRP mean reversion)
            ord_type = (order_type or "limit").lower()
            entry_params = {}
            if self.is_hedge_mode:
                entry_params['positionSide'] = pos_side
            entry_submitted = True
            if ord_type == "market":
                print(f"Placing ENTRY Market {side} for {formatted_amount} {symbol} (ref {formatted_entry})", flush=True)
                entry_order = await self.exchange.create_order(symbol, 'market', side, formatted_amount, params=entry_params)
                fill_px = float(entry_order.get('average') or entry_order.get('price') or 0.0) if isinstance(entry_order, dict) else 0.0
                if fill_px <= 0:
                    await asyncio.sleep(0.25)
                    pos_chk = await self.get_symbol_position(symbol, allow_reset=False)
                    if pos_chk and pos_chk.get('entry_price', 0.0) > 0:
                        fill_px = float(pos_chk['entry_price'])
                actual_fill_price = fill_px if fill_px > 0 else formatted_entry
            else:
                print(f"Placing ENTRY Limit {side} for {formatted_amount} {symbol} at {formatted_entry}", flush=True)
                entry_order = await self.exchange.create_order(symbol, 'limit', side, formatted_amount, formatted_entry, params=entry_params)
                actual_fill_price = formatted_entry

            # 3. Hard STOP_MARKET SL (3 retries; emergency cancel+close on total failure!)
            sl_params = {'stopPrice': formatted_sl}
            if self.is_hedge_mode:
                sl_params['positionSide'] = pos_side
            else:
                sl_params['reduceOnly'] = True

            sl_order = None
            sl_err = None
            for attempt in range(1, 4):
                try:
                    await self.load_markets()
                    print(f"Placing STOP_MARKET {close_side} at {formatted_sl} (attempt {attempt}/3)", flush=True)
                    sl_order = await self.exchange.create_order(symbol, 'STOP_MARKET', close_side, formatted_amount, params=sl_params)
                    sl_confirmed = True
                    break
                except Exception as e_sl:
                    sl_err = e_sl
                    print(f"[{symbol}] STOP_MARKET attempt {attempt}/3 failed: {e_sl}", flush=True)
                    if attempt < 3:
                        await asyncio.sleep(0.4)

            if sl_order is None:
                # ZERO NAKED POSITION: cancel unfilled entry AND market-close any filled amount with verification!
                _, em_note = await self.emergency_close_symbol(symbol)
                self.last_error = f"Không đặt được SL cứng sau 3 lần thử ({sl_err}) -> {em_note}"
                return None

            # 4. Take Profit Order(s) (3 retries each; never drop trade tracking if SL is already active!)
            tp_placed = True
            tp_error = None
            if tp_price > 0 and abs(tp_price - entry_price) / entry_price < 2.0:
                await self.load_markets()
                tp_legs = []
                if formatted_tp2 > 0 and abs(tp2_price - entry_price) / entry_price < 2.0:
                    amt_tp1 = float(self.exchange.amount_to_precision(symbol, formatted_amount * 0.5))
                    amt_tp2 = float(self.exchange.amount_to_precision(symbol, formatted_amount - amt_tp1))
                    if amt_tp1 > 0 and amt_tp2 > 0:
                        tp_legs = [(amt_tp1, formatted_tp, "TP1 (50%)"), (amt_tp2, formatted_tp2, "TP2 (50%)")]
                    else:
                        tp_legs = [(formatted_amount, formatted_tp, "TP (100%)")]
                else:
                    tp_legs = [(formatted_amount, formatted_tp, "TP (100%)")]

                for leg_amt, leg_px, leg_lbl in tp_legs:
                    tp_params = {'stopPrice': leg_px}
                    if self.is_hedge_mode:
                        tp_params['positionSide'] = pos_side
                    else:
                        tp_params['reduceOnly'] = True
                    leg_ok = False
                    last_tp_err = None
                    for attempt in range(1, 4):
                        try:
                            await self.load_markets()
                            print(f"Placing TAKE_PROFIT_MARKET {leg_lbl} ({leg_amt}) {close_side} at {leg_px} (attempt {attempt}/3)", flush=True)
                            await self.exchange.create_order(symbol, 'TAKE_PROFIT_MARKET', close_side, leg_amt, params=tp_params)
                            leg_ok = True
                            break
                        except Exception as e_tp:
                            last_tp_err = e_tp
                            print(f"[{symbol}] TAKE_PROFIT_MARKET {leg_lbl} attempt {attempt}/3 failed: {e_tp}", flush=True)
                            if attempt < 3:
                                await asyncio.sleep(0.4)
                    if not leg_ok:
                        tp_placed = False
                        tp_error = str(last_tp_err)

            if isinstance(entry_order, dict):
                entry_order['_tp_placed'] = tp_placed
                entry_order['_tp_error'] = tp_error
                entry_order['_formatted_amount'] = formatted_amount
                entry_order['_formatted_sl'] = formatted_sl
                entry_order['_formatted_tp'] = formatted_tp
                entry_order['_formatted_tp2'] = formatted_tp2
                entry_order['_fill_price'] = actual_fill_price
                entry_order['_order_type'] = ord_type
            return entry_order
        except Exception as e:
            if entry_submitted and not sl_confirmed:
                await asyncio.sleep(0.3)
                _, em_note = await self.emergency_close_symbol(symbol)
                self.last_error = f"Lỗi sau khi gửi lệnh vào ({e}) -> {em_note}"
                print(f"[{symbol}] CRITICAL post-entry exception: {e} -> {em_note}", flush=True)
            else:
                self.last_error = str(e)
                print(f"Error executing full trade on Binance: {e}", flush=True)
            return None
