"""Dual-Account 12H Volatility Squeeze Wave Trading Engine + 20s Watchdog for bot-squeeze.

Strictly isolated to TRADABLE_27_COINS (NEVER touches SOLUSDT, LINKUSDT, XRPUSDT).
Supports Nick 1 + Mirror Nick 2 independently with atomic SL/TP protection & auto-heal Watchdog.
"""
import asyncio
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple
import pandas as pd

from database import Base, SessionLocal, engine
from engine.exchange import SqueezeBinanceFutures
from engine.strategy_squeeze_12h import (
    EXCLUDED_LIVE_COINS,
    FETCH_LIMIT_BARS,
    LOOP_INTERVAL_SEC,
    MAX_COIN_RISK_DEFAULT,
    MAX_OPEN_WAVES_DEFAULT,
    MIN_BREADTH_DEFAULT,
    SCAN_30_COINS,
    SL_PCT_DEFAULT,
    TP_PCT_DEFAULT,
    TRADABLE_27_COINS,
    TRADABLE_27_SET,
    WAVE_RISK_PCT_DEFAULT,
    assert_tradable_symbol,
    evaluate_coin_12h,
    evaluate_universe_wave,
)
from engine.telegram import send_telegram_message
from models import SqueezeLog, SqueezeSettings, SqueezeTrade, SqueezeWave

HARD_MAX_WAVE_RISK_PCT = 6.0
HARD_MAX_COIN_RISK_PCT = 3.0
MARGIN_RESERVE_PCT = 0.20   # Keep >=20% total balance untouched as buffer for SOL/LINK/XRP live bots
PREFERRED_LEVERAGE = 15     # Efficient margin usage; clamped strictly to live Binance bracket max_lev


def _raw_klines_to_df(raw: List[list]) -> pd.DataFrame:
    rows = []
    for k in raw or []:
        rows.append({
            "timestamp": int(k[0]),
            "open": float(k[1]),
            "high": float(k[2]),
            "low": float(k[3]),
            "close": float(k[4]),
            "volume": float(k[5]),
            "taker_buy_vol": float(k[9]),
        })
    if not rows:
        return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume", "taker_buy_vol"])
    df = pd.DataFrame(rows).drop_duplicates(subset=["timestamp"]).sort_values("timestamp").reset_index(drop=True)
    return df


class SqueezeTradingEngine:
    def __init__(
        self,
        account_id: int = 1,
        account_label: str = "NICK 1",
        api_key: Optional[str] = None,
        secret_key: Optional[str] = None,
    ):
        self.account_id = int(account_id)
        self.account_label = account_label
        self.exchange = SqueezeBinanceFutures(api_key=api_key, secret_key=secret_key)
        self.mirror_trader: Optional["SqueezeTradingEngine"] = None
        self._exec_lock = asyncio.Lock()
        self.last_evaluated_candle_ms: Optional[int] = None
        self.last_scan_snapshot: Dict = {
            "updated_at": None,
            "candle_open_ms": None,
            "summary": None,
            "coins": {},
        }
        self._last_watchdog_ts: float = 0.0
        self._ensure_default_settings()

    @property
    def tag(self) -> str:
        return f"[{self.account_label}]"

    def _ensure_default_settings(self):
        if self.account_id != 1:
            return
        Base.metadata.create_all(bind=engine)
        db = SessionLocal()
        try:
            s = db.query(SqueezeSettings).first()
            if s is None:
                s = SqueezeSettings(
                    execution_mode="LIVE",
                    allocation_pct=100.0,
                    wave_risk_pct=WAVE_RISK_PCT_DEFAULT,
                    max_coin_risk_pct=MAX_COIN_RISK_DEFAULT,
                    sl_pct=SL_PCT_DEFAULT * 100.0,
                    tp_pct=TP_PCT_DEFAULT * 100.0,
                    min_breadth=MIN_BREADTH_DEFAULT,
                    max_open_waves=MAX_OPEN_WAVES_DEFAULT,
                    paper_balance_usd=2500.0,
                    is_active=True,
                    account2_enabled=True,
                )
                db.add(s)
                db.commit()
        finally:
            db.close()

    def log(self, message: str, level: str = "INFO"):
        full_msg = f"{self.tag} {message}"
        print(f"[SQUEEZE 12H] [{level}] {full_msg}", flush=True)
        db = SessionLocal()
        try:
            db.add(SqueezeLog(level=level, message=full_msg))
            db.commit()
        except Exception:
            db.rollback()
        finally:
            db.close()

    def get_settings(self) -> SqueezeSettings:
        db = SessionLocal()
        try:
            s = db.query(SqueezeSettings).first()
            if s is None:
                self._ensure_default_settings()
                s = db.query(SqueezeSettings).first()
            db.expunge(s)
            return s
        finally:
            db.close()

    async def _fetch_verified_closed_12h(
        self, symbol_raw: str, expected_open_ms: Optional[int], sem: asyncio.Semaphore, max_attempts: int = 8
    ) -> Optional[pd.DataFrame]:
        interval_ms = LOOP_INTERVAL_SEC * 1000
        for attempt in range(1, max_attempts + 1):
            try:
                async with sem:
                    raw = await self.exchange.fetch_12h_klines_raw(symbol_raw, limit=FETCH_LIMIT_BARS)
                df = _raw_klines_to_df(raw)
                if len(df) < 140:
                    await asyncio.sleep(0.8)
                    continue
                latest_open = int(df["timestamp"].iloc[-1])
                if expected_open_ms is None:
                    # Drop currently forming last bar
                    return df.iloc[:-1].reset_index(drop=True)
                if latest_open >= expected_open_ms + interval_ms:
                    closed = df[df["timestamp"] <= expected_open_ms].reset_index(drop=True)
                    if len(closed) >= 135 and int(closed["timestamp"].iloc[-1]) == expected_open_ms:
                        return closed
            except Exception as e:
                if attempt == max_attempts:
                    self.log(f"Cảnh báo không lấy được nến 12H cho {symbol_raw}: {e}", "WARNING")
            if attempt < max_attempts:
                await asyncio.sleep(1.0)
        return None

    async def scan_universe_12h(
        self, expected_open_ms: Optional[int] = None, min_breadth: Optional[int] = None
    ) -> Tuple[bool, Dict[str, Dict], Dict]:
        """Scan all 30 coins on closed 12H candles (strictly read-only) and compute wave breadth."""
        s = self.get_settings()
        mb = int(min_breadth if min_breadth is not None else s.min_breadth)
        sem = asyncio.Semaphore(6)

        async def _eval_one(sym: str) -> Tuple[str, Dict]:
            df_closed = await self._fetch_verified_closed_12h(sym, expected_open_ms, sem)
            if df_closed is None:
                return sym, {"ready": False, "reason": "Fetch/finalization incomplete", "raw_side": "NONE", "final_side": "NONE"}
            res = evaluate_coin_12h(df_closed)
            res["tradable"] = sym in TRADABLE_27_SET
            return sym, res

        pairs = await asyncio.gather(*[_eval_one(sym) for sym in SCAN_30_COINS])
        coin_results = dict(pairs)
        ready_cnt = sum(1 for r in coin_results.values() if r.get("ready"))

        # Require at least 26/30 coins finalized on expected candle before making live wave decision
        if expected_open_ms is not None and ready_cnt < 26:
            return False, coin_results, {}

        wave_summary = evaluate_universe_wave(coin_results, min_breadth=mb)
        ref_open_ms = expected_open_ms
        if ref_open_ms is None:
            ts_list = [r["candle_open_ms"] for r in coin_results.values() if r.get("ready") and r.get("candle_open_ms")]
            ref_open_ms = max(ts_list) if ts_list else None

        self.last_scan_snapshot = {
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "candle_open_ms": ref_open_ms,
            "summary": wave_summary,
            "coins": coin_results,
        }
        return True, coin_results, wave_summary

    async def on_candle_closed(self, expected_open_ms: int) -> bool:
        """Triggered once every 12H candle close (00:00 UTC / 12:00 UTC = 07:00 VN / 19:00 VN)."""
        if self.last_evaluated_candle_ms == expected_open_ms:
            return True

        # First sync open trades on both accounts before scanning
        try:
            await self.manage_open_trades()
        except Exception as e:
            self.log(f"Cảnh báo manage_open_trades trước quét 12H: {e}", "WARNING")
        if self.mirror_trader and self.mirror_trader.exchange.has_credentials:
            try:
                await self.mirror_trader.manage_open_trades()
            except Exception as e:
                self.mirror_trader.log(f"Cảnh báo manage_open_trades trước quét 12H: {e}", "WARNING")

        s = self.get_settings()
        ok, coin_results, summary = await self.scan_universe_12h(
            expected_open_ms=expected_open_ms, min_breadth=s.min_breadth
        )
        if not ok:
            return False

        self.last_evaluated_candle_ms = expected_open_ms
        bar_vn = datetime.fromtimestamp((expected_open_ms + LOOP_INTERVAL_SEC * 1000) / 1000, tz=timezone.utc)
        bar_str = bar_vn.strftime("%Y-%m-%d %H:%M UTC")
        self.log(
            f"[Quét 12H {bar_str}] Ready {summary['scanned_ready']}/30 | "
            f"Đang nén BBW<=q15: {summary['squeezed_count']} coin | "
            f"Phá Don30: LONG={summary['raw_long_count']} ({','.join(summary['raw_long_coins']) or '-'}) / "
            f"SHORT={summary['raw_short_count']} ({','.join(summary['raw_short_coins']) or '-'})"
        )

        waves = summary.get("waves") or []
        if not waves:
            return True

        # Persist wave record(s)
        db = SessionLocal()
        try:
            for w in waves:
                exists = db.query(SqueezeWave).filter(
                    SqueezeWave.candle_open_ms == expected_open_ms,
                    SqueezeWave.side == w["side"],
                ).first()
                if not exists:
                    db.add(SqueezeWave(
                        candle_open_ms=expected_open_ms,
                        side=w["side"],
                        raw_breadth=w["raw_breadth"],
                        tbr_passed_count=len(w["tradable_symbols"]),
                        raw_symbols=",".join(w["raw_symbols"]),
                        entered_symbols=",".join(w["tradable_symbols"]),
                    ))
            db.commit()
        finally:
            db.close()

        if not s.is_active:
            self.log("Phát hiện sóng 12H nhưng bot đang TẠM DỪNG (is_active=False) -> chỉ ghi nhận, không vào lệnh.", "WARNING")
            return True

        for w in waves:
            if not w["tradable_symbols"]:
                self.log(
                    f"Sóng {w['side']} có Breadth={w['raw_breadth']} ({','.join(w['raw_symbols'])}), "
                    f"nhưng 0 coin thuộc 27 mã giao dịch đạt lọc TakerFlow 52%/48% -> bỏ qua.",
                    "INFO",
                )
                continue

            # Fan out in parallel to Nick 1 and Mirror Nick 2 (isolated error handling!)
            tasks = [self.execute_wave_for_account(w, coin_results, expected_open_ms, s)]
            if (
                self.account_id == 1
                and self.mirror_trader is not None
                and s.account2_enabled
                and (s.execution_mode == "PAPER" or self.mirror_trader.exchange.has_credentials)
            ):
                tasks.append(self.mirror_trader.execute_wave_for_account(w, coin_results, expected_open_ms, s))

            results = await asyncio.gather(*tasks, return_exceptions=True)
            for res in results:
                if isinstance(res, Exception):
                    self.log(f"Lỗi cô lập khi chạy sóng song song 2 Nick: {res}", "ERROR")

        return True

    async def execute_wave_for_account(
        self,
        wave: Dict,
        coin_results: Dict[str, Dict],
        candle_open_ms: int,
        settings: SqueezeSettings,
    ):
        """Execute ONE macro wave for this account strictly on whitelisted TRADABLE_27 coins."""
        async with self._exec_lock:
            side = wave["side"]
            mode = (settings.execution_mode or "LIVE").upper()
            wave_risk_pct = max(0.2, min(HARD_MAX_WAVE_RISK_PCT, float(settings.wave_risk_pct or WAVE_RISK_PCT_DEFAULT)))
            max_coin_risk = max(0.1, min(HARD_MAX_COIN_RISK_PCT, float(settings.max_coin_risk_pct or MAX_COIN_RISK_DEFAULT)))
            sl_pct = max(0.005, min(0.05, float(settings.sl_pct or 1.5) / 100.0))
            tp_pct = max(0.05, min(0.60, float(settings.tp_pct or 22.5) / 100.0))
            alloc_pct = max(5.0, min(100.0, float(settings.allocation_pct or 100.0)))
            max_waves = max(1, int(settings.max_open_waves or MAX_OPEN_WAVES_DEFAULT))

            # 1. Check DB dedup & active wave count & open symbols
            db = SessionLocal()
            try:
                open_db_trades = db.query(SqueezeTrade).filter(
                    SqueezeTrade.account_id == self.account_id,
                    SqueezeTrade.mode == mode,
                    SqueezeTrade.status == "OPEN",
                ).all()
                already_this_wave = db.query(SqueezeTrade).filter(
                    SqueezeTrade.account_id == self.account_id,
                    SqueezeTrade.mode == mode,
                    SqueezeTrade.wave_candle_ms == candle_open_ms,
                    SqueezeTrade.side == side,
                ).first()
                open_wave_ids = {t.wave_candle_ms for t in open_db_trades}
                open_db_syms = {t.symbol for t in open_db_trades}
            finally:
                db.close()

            if already_this_wave is not None:
                self.log(f"Bỏ qua sóng {side} (bar {candle_open_ms}): tài khoản đã khớp sóng này rồi.", "INFO")
                return

            if len(open_wave_ids) >= max_waves:
                self.log(
                    f"Bỏ qua sóng {side}: đang mở {len(open_wave_ids)}/{max_waves} sóng đồng thời (chạm trần an toàn).",
                    "WARNING",
                )
                return

            # 2. Check live Binance positions (strictly TRADABLE_27!) to avoid stacking on any coin
            live_pos_syms = set()
            total_bal = float(settings.paper_balance_usd or 2500.0)
            free_bal = total_bal
            if mode == "LIVE":
                if not self.exchange.has_credentials:
                    self.log("Chưa có Binance API Key -> không thể vào lệnh LIVE.", "ERROR")
                    return
                await self.exchange.load_markets()
                await self.exchange.ensure_hedge_mode_known()
                live_pos = await self.exchange.get_all_tradable_positions()
                live_pos_syms = set(live_pos.keys())
                total_bal, free_bal = await self.exchange.get_balance_details("USDT")

            # Filter eligible coins strictly within TRADABLE_27_SET
            eligible: List[str] = []
            for raw_sym in wave["tradable_symbols"]:
                if raw_sym in EXCLUDED_LIVE_COINS or raw_sym not in TRADABLE_27_SET:
                    continue
                if raw_sym in open_db_syms or raw_sym in live_pos_syms:
                    self.log(f"Bỏ qua {raw_sym} trong sóng {side}: đang có vị thế mở.", "INFO")
                    continue
                eligible.append(raw_sym)

            if not eligible:
                self.log(f"Sóng {side} không còn coin khả dụng mới để mở (đều đã có vị thế).", "INFO")
                return

            # 3. Wave Budget Split (Gói B: 3.0%/wave split equally across eligible coins, capped at 1.8%/coin)
            per_coin_risk_pct = min(max_coin_risk, wave_risk_pct / len(eligible))
            equity_base = max(0.0, total_bal * (alloc_pct / 100.0))
            risk_usd_each = equity_base * (per_coin_risk_pct / 100.0)
            desired_notional = risk_usd_each / sl_pct

            # Reserve >=20% of total account free margin untouched for bot-sol / bot-link / bot-xrp!
            usable_free_margin = max(0.0, free_bal - total_bal * MARGIN_RESERVE_PCT) if mode == "LIVE" else free_bal
            if mode == "LIVE" and usable_free_margin < 5.0:
                msg = (
                    f"⚠️ <b>{self.tag} [SQUEEZE 12H] TẠM BỎ QUA SÓNG {side} (THIẾU KÝ QUỸ ĐỆM)</b>\n"
                    f"Free Margin: ${free_bal:.2f} / Total: ${total_bal:.2f} (cần chừa tối thiểu 20% cho SOL/LINK/XRP)."
                )
                self.log(f"Bỏ qua sóng {side}: Free Margin ${free_bal:.2f} không đủ quỹ đệm 20%.", "WARNING")
                await send_telegram_message(msg)
                return

            opened_lines: List[str] = []
            failed_lines: List[str] = []

            for sym in eligible:
                sym = assert_tradable_symbol(sym)
                det = coin_results.get(sym, {})
                ref_px = float(det.get("close") or 0.0)
                if mode == "LIVE":
                    live_mp = await self.exchange.fetch_mark_price(sym)
                    if live_mp and live_mp > 0:
                        ref_px = live_mp
                if ref_px <= 0:
                    failed_lines.append(f"{sym}: không lấy được giá tham chiếu")
                    continue

                coin_notional = desired_notional
                chosen_lev = PREFERRED_LEVERAGE
                if mode == "LIVE":
                    brackets = await self.exchange.get_leverage_brackets(sym)
                    target_b = brackets[-1]
                    for b in brackets:
                        if b["floor"] <= coin_notional <= b["cap"]:
                            target_b = b
                            break
                    chosen_lev = max(1, min(PREFERRED_LEVERAGE, target_b["max_lev"], 25))
                    max_notional_by_margin = usable_free_margin * chosen_lev * 0.90
                    if coin_notional > max_notional_by_margin:
                        coin_notional = max_notional_by_margin
                    min_amt, min_cost = self.exchange.get_symbol_limits(sym)
                    if coin_notional < max(5.5, min_cost * 1.05):
                        failed_lines.append(f"{sym}: Notional ${coin_notional:.1f} < sàn tối thiểu ${min_cost:.1f}")
                        continue

                qty = coin_notional / ref_px

                if mode == "PAPER":
                    fill_px = ref_px
                    sl_px = fill_px * (1.0 - sl_pct) if side == "LONG" else fill_px * (1.0 + sl_pct)
                    tp_px = fill_px * (1.0 + tp_pct) if side == "LONG" else fill_px * (1.0 - tp_pct)
                    res = {
                        "order_id": f"PAPER-{candle_open_ms}-{sym}",
                        "sl_order_id": "PAPER-SL",
                        "tp_order_id": "PAPER-TP",
                        "tp_type": "PAPER_LIMIT",
                        "tp_placed": True,
                        "tp_error": None,
                        "fill_price": fill_px,
                        "amount": round(qty, 4),
                        "leverage": chosen_lev,
                        "sl_price": sl_px,
                        "tp_price": tp_px,
                    }
                else:
                    res = await self.exchange.execute_live_trade(
                        symbol_raw=sym,
                        side=side,
                        amount=qty,
                        leverage=chosen_lev,
                        sl_pct=sl_pct,
                        tp_pct=tp_pct,
                    )
                    if not res:
                        err = self.exchange.last_error or "Unknown execution error"
                        failed_lines.append(f"{sym}: {err}")
                        self.log(f"Mở lệnh {side} {sym} thất bại: {err}", "ERROR")
                        continue
                    # Deduct margin consumed by this position from remaining wave buffer
                    usable_free_margin = max(0.0, usable_free_margin - (res["amount"] * res["fill_price"]) / max(1, res["leverage"]))

                actual_notional = res["amount"] * res["fill_price"]
                actual_risk_pct = (actual_notional * sl_pct / max(1e-6, equity_base)) * 100.0

                db_w = SessionLocal()
                try:
                    db_w.add(SqueezeTrade(
                        account_id=self.account_id,
                        mode=mode,
                        wave_candle_ms=candle_open_ms,
                        symbol=sym,
                        side=side,
                        entry_time=datetime.utcnow(),
                        entry_price=res["fill_price"],
                        size=res["amount"],
                        notional_usd=actual_notional,
                        leverage=res["leverage"],
                        risk_pct_used=round(actual_risk_pct, 3),
                        stop_loss=res["sl_price"],
                        take_profit=res["tp_price"],
                        status="OPEN",
                        signal_vrat=float(det.get("vrat") or 0.0),
                        signal_tbr=float(det.get("tbr") or 0.0),
                        signal_breadth=int(wave["raw_breadth"]),
                        entry_order_id=res["order_id"],
                        sl_order_id=res["sl_order_id"],
                        tp_order_id=res["tp_order_id"],
                        tp_type=res["tp_type"],
                    ))
                    db_w.commit()
                finally:
                    db_w.close()

                tp_flag = "" if res.get("tp_placed") else " ⚠️(Chờ Watchdog bù TP)"
                opened_lines.append(
                    f"• <b>{sym}</b> @ <code>{res['fill_price']:.5g}</code> | SL <code>{res['sl_price']:.5g}</code> | "
                    f"TP <code>{res['tp_price']:.5g}</code> | Notional ${actual_notional:,.0f} ({res['leverage']}x, Risk {actual_risk_pct:.2f}%) "
                    f"[Vol {det.get('vrat', 0):.1f}x, TBR {det.get('tbr_pct', 0):.1f}%]{tp_flag}"
                )
                self.log(
                    f"🚀 ĐÃ MỞ [{mode}] {side} {sym} @ {res['fill_price']} | SL {res['sl_price']} | TP {res['tp_price']} "
                    f"| Notional ${actual_notional:,.1f} ({res['leverage']}x, Risk {actual_risk_pct:.2f}%)"
                )

            if opened_lines or failed_lines:
                icon = "🟢" if side == "LONG" else "🔴"
                body = (
                    f"{icon} <b>{self.tag} [SQUEEZE 12H — {mode}] KÍCH HOẠT SÓNG {side}</b>\n"
                    f"<b>Breadth vĩ mô (30 coin):</b> {wave['raw_breadth']} coin ({', '.join(wave['raw_symbols'])})\n"
                    f"<b>Ngân sách sóng:</b> {wave_risk_pct:.1f}% chia đều {len(eligible)} mã (trần {max_coin_risk:.1f}%/mã) | "
                    f"<b>SL/TP:</b> -{sl_pct*100:.1f}% / +{tp_pct*100:.1f}% (RR 1:{tp_pct/sl_pct:.0f})\n"
                    f"<b>Số dư tổng:</b> ${total_bal:,.2f} (Free trước lệnh: ${free_bal:,.2f})\n\n"
                )
                if opened_lines:
                    body += "<b>✅ Lệnh đã khớp:</b>\n" + "\n".join(opened_lines) + "\n"
                if failed_lines:
                    body += "\n<b>⚠️ Bỏ qua / Lỗi:</b>\n" + "\n".join(f"• {x}" for x in failed_lines)
                await send_telegram_message(body)

    async def manage_open_trades(self):
        """Sync open positions against Binance, close settled trades with exact PnL/fees/funding,
        and auto-heal any missing SL/TP strictly for TRADABLE_27 symbols."""
        db = SessionLocal()
        try:
            open_trades = db.query(SqueezeTrade).filter(
                SqueezeTrade.account_id == self.account_id,
                SqueezeTrade.status == "OPEN",
            ).all()
            if not open_trades:
                return
            s = db.query(SqueezeSettings).first()
            if not s:
                return

            live_trades = [t for t in open_trades if (t.mode or "LIVE").upper() == "LIVE"]
            paper_trades = [t for t in open_trades if (t.mode or "LIVE").upper() == "PAPER"]

            # --- A. Manage LIVE trades ---
            if live_trades and self.exchange.has_credentials:
                live_pos_map = await self.exchange.get_all_tradable_positions()
                now_ts = datetime.utcnow().timestamp()
                run_watchdog = (now_ts - self._last_watchdog_ts) >= 55.0
                if run_watchdog:
                    self._last_watchdog_ts = now_ts

                for tr in live_trades:
                    sym = assert_tradable_symbol(tr.symbol)
                    pos = live_pos_map.get(sym)
                    age_sec = (datetime.utcnow() - tr.entry_time).total_seconds() if tr.entry_time else 999.0

                    if pos is None:
                        # Double-check once if trade is very fresh (< 20s) to avoid API race
                        if age_sec < 20.0:
                            continue
                        recheck = await self.exchange.get_symbol_position(sym)
                        if recheck is not None:
                            continue

                        # Position is truly closed on Binance -> clean up any orphan orders on THIS symbol only
                        await self.exchange.cancel_symbol_orders(sym)
                        entry_ms = int(tr.entry_time.replace(tzinfo=timezone.utc).timestamp() * 1000) if tr.entry_time else int(now_ts * 1000) - 86400_000
                        summary = await self.exchange.fetch_closed_trade_summary(sym, entry_ms, tr.side)
                        exit_px = summary["exit_price"] or (await self.exchange.fetch_mark_price(sym)) or tr.entry_price
                        net_pnl = summary["net_pnl"]
                        fees_fund = summary["commission"] + summary["funding_fee"]
                        if not summary["has_fills"] and tr.size and tr.entry_price:
                            sgn = 1.0 if tr.side == "LONG" else -1.0
                            net_pnl = sgn * (exit_px - tr.entry_price) * tr.size

                        risk_usd = abs(tr.entry_price - tr.stop_loss) * tr.size if (tr.entry_price and tr.stop_loss and tr.size) else 0.0
                        r_mult = (net_pnl / risk_usd) if risk_usd > 0 else 0.0
                        if net_pnl > 0 and abs(exit_px - tr.take_profit) / max(1e-9, tr.entry_price) < 0.02:
                            reason = "TP"
                        elif net_pnl < 0:
                            reason = "SL"
                        else:
                            reason = "CLOSED"

                        tr.status = "CLOSED"
                        tr.exit_time = datetime.utcnow()
                        tr.exit_price = exit_px
                        tr.pnl = round(net_pnl, 4)
                        tr.fees_and_funding = round(fees_fund, 4)
                        tr.r_multiple = round(r_mult, 2)
                        tr.exit_reason = reason
                        db.commit()

                        icon = "💰" if net_pnl >= 0 else "🛑"
                        self.log(f"ĐÓNG LỆNH [LIVE] {sym} ({tr.side}) [{reason}] @ {exit_px} | Net PnL: {net_pnl:+.2f} USDT ({r_mult:+.2f}R)")
                        await send_telegram_message(
                            f"{icon} <b>{self.tag} [SQUEEZE 12H] ĐÓNG LỆNH {sym} ({tr.side}) — {reason}</b>\n"
                            f"<b>Entry → Exit:</b> <code>{tr.entry_price:.5g}</code> → <code>{exit_px:.5g}</code>\n"
                            f"<b>PnL ròng (đã trừ phí/funding):</b> <b>{net_pnl:+.2f} USDT</b> (<b>{r_mult:+.2f}R</b>)\n"
                            f"<b>Phí + Funding:</b> {fees_fund:+.2f} USDT"
                        )
                    elif run_watchdog:
                        # Position is OPEN -> verify BOTH SL and TP exist on Binance; auto-heal if missing!
                        ords = await self.exchange.get_symbol_open_orders(sym)
                        if not ords.get("ok"):
                            continue
                        pos_side = pos.get("position_side", "BOTH")
                        all_ords = ords["standard"] + ords["algo"]
                        has_sl = any(
                            str(o.get("type") or o.get("orderType") or "").upper() in ("STOP_MARKET", "STOP")
                            and o.get("positionSide", "BOTH") in (pos_side, "BOTH")
                            for o in all_ords
                        )
                        has_tp = any(
                            str(o.get("type") or o.get("orderType") or "").upper() in ("TAKE_PROFIT", "TAKE_PROFIT_MARKET", "LIMIT")
                            and o.get("positionSide", "BOTH") in (pos_side, "BOTH")
                            for o in all_ords
                        )
                        if not has_sl and tr.stop_loss:
                            healed = await self.exchange.place_conditional_order(sym, "STOP_MARKET", tr.side, pos["amount"], tr.stop_loss)
                            if healed:
                                tr.sl_order_id = str(healed.get("id") or healed.get("info", {}).get("algoId") or "")
                                db.commit()
                                self.log(f"🛡️ Watchdog đã tự khôi phục SL cứng {sym} @ {tr.stop_loss}", "WARNING")
                                await send_telegram_message(f"🛡️ <b>{self.tag} [SQUEEZE 12H] WATCHDOG TỰ KHÔI PHỤC SL {sym} @ {tr.stop_loss:.5g}</b>")
                        if not has_tp and tr.take_profit:
                            healed_tp = await self.exchange.place_conditional_order(sym, "TAKE_PROFIT", tr.side, pos["amount"], tr.take_profit)
                            if healed_tp:
                                tr.tp_order_id = str(healed_tp.get("id") or healed_tp.get("info", {}).get("algoId") or "")
                                db.commit()
                                self.log(f"🛡️ Watchdog đã tự khôi phục TP {sym} @ {tr.take_profit}", "WARNING")
                                await send_telegram_message(f"🛡️ <b>{self.tag} [SQUEEZE 12H] WATCHDOG TỰ KHÔI PHỤC TP {sym} @ {tr.take_profit:.5g}</b>")

            # --- B. Manage PAPER trades ---
            if paper_trades:
                marks = await self.exchange.fetch_all_mark_prices()
                for tr in paper_trades:
                    mp = marks.get(tr.symbol)
                    if not mp:
                        continue
                    hit_sl = (mp <= tr.stop_loss) if tr.side == "LONG" else (mp >= tr.stop_loss)
                    hit_tp = (mp >= tr.take_profit) if tr.side == "LONG" else (mp <= tr.take_profit)
                    if hit_sl or hit_tp:
                        reason = "SL" if hit_sl else "TP"
                        xp = tr.stop_loss if hit_sl else tr.take_profit
                        sgn = 1.0 if tr.side == "LONG" else -1.0
                        gross = sgn * (xp - tr.entry_price) * tr.size
                        fee_rate = 0.0014 if hit_sl else 0.0009
                        fee_usd = tr.notional_usd * fee_rate
                        net_pnl = gross - fee_usd
                        risk_usd = abs(tr.entry_price - tr.stop_loss) * tr.size
                        tr.status = "CLOSED"
                        tr.exit_time = datetime.utcnow()
                        tr.exit_price = xp
                        tr.pnl = round(net_pnl, 4)
                        tr.fees_and_funding = round(-fee_usd, 4)
                        tr.r_multiple = round(net_pnl / max(1e-6, risk_usd), 2)
                        tr.exit_reason = reason
                        if self.account_id == 1:
                            s.paper_balance_usd = max(10.0, float(s.paper_balance_usd or 2500.0) + net_pnl)
                        db.commit()
                        self.log(f"ĐÓNG LỆNH [PAPER] {tr.symbol} ({tr.side}) [{reason}] @ {xp} | Net: {net_pnl:+.2f} USDT")
        finally:
            db.close()

    async def manual_close_trade(self, trade_id: int) -> Tuple[bool, str]:
        """Safely close ONE tracked trade (strictly whitelisted symbol!) on request."""
        db = SessionLocal()
        try:
            tr = db.query(SqueezeTrade).filter(
                SqueezeTrade.id == trade_id,
                SqueezeTrade.account_id == self.account_id,
                SqueezeTrade.status == "OPEN",
            ).first()
            if not tr:
                return False, "Không tìm thấy lệnh đang mở."
            sym = assert_tradable_symbol(tr.symbol)
            if (tr.mode or "LIVE").upper() == "LIVE":
                exit_px = await self.exchange.close_symbol_position(sym)
                entry_ms = int(tr.entry_time.replace(tzinfo=timezone.utc).timestamp() * 1000) if tr.entry_time else 0
                summary = await self.exchange.fetch_closed_trade_summary(sym, entry_ms, tr.side)
                exit_px = summary["exit_price"] or exit_px or tr.entry_price
                net_pnl = summary["net_pnl"]
                fees_fund = summary["commission"] + summary["funding_fee"]
            else:
                exit_px = (await self.exchange.fetch_mark_price(sym)) or tr.entry_price
                sgn = 1.0 if tr.side == "LONG" else -1.0
                fees_fund = -(tr.notional_usd * 0.0014)
                net_pnl = sgn * (exit_px - tr.entry_price) * tr.size + fees_fund

            risk_usd = abs(tr.entry_price - tr.stop_loss) * tr.size if (tr.entry_price and tr.stop_loss and tr.size) else 1.0
            tr.status = "CLOSED"
            tr.exit_time = datetime.utcnow()
            tr.exit_price = exit_px
            tr.pnl = round(net_pnl, 4)
            tr.fees_and_funding = round(fees_fund, 4)
            tr.r_multiple = round(net_pnl / max(1e-6, risk_usd), 2)
            tr.exit_reason = "MANUAL"
            db.commit()
            self.log(f"Đóng tay lệnh #{trade_id} {sym} @ {exit_px} | Net PnL: {net_pnl:+.2f} USDT")
            return True, f"Đã đóng {sym} @ {exit_px:.5g} (PnL {net_pnl:+.2f} USDT)"
        finally:
            db.close()
