"""Dual-Account 12H Volatility Squeeze Wave Trading Engine + 20s Watchdog for bot-squeeze.

Strictly isolated to TRADABLE_27_COINS (NEVER touches SOLUSDT, LINKUSDT, XRPUSDT).
Supports Nick 1 + Mirror Nick 2 independently with atomic SL/TP protection & auto-heal Watchdog.
"""
import asyncio
from datetime import datetime, timezone
import html
import time
from typing import Dict, List, Optional, Tuple
import pandas as pd
from sqlalchemy import text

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
    SHORT_MAX_COIN_RISK_DEFAULT,
    SHORT_WAVE_RISK_PCT_DEFAULT,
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


def ensure_squeeze_schema_migrations(db_engine):
    """Idempotent SQLite migration adding asymmetric SHORT risk columns without touching existing rows."""
    with db_engine.begin() as conn:
        cols = {row[1] for row in conn.execute(text("PRAGMA table_info(squeeze_settings)")).fetchall()}
        if cols:
            if "short_wave_risk_pct" not in cols:
                conn.execute(text("ALTER TABLE squeeze_settings ADD COLUMN short_wave_risk_pct FLOAT"))
            if "short_max_coin_risk_pct" not in cols:
                conn.execute(text("ALTER TABLE squeeze_settings ADD COLUMN short_max_coin_risk_pct FLOAT"))


def get_effective_wave_risk(settings: SqueezeSettings, side: str) -> Tuple[float, float]:
    """Resolve effective (wave_risk_pct, max_coin_risk_pct) for LONG or SHORT with full backward compatibility."""
    long_w = max(0.2, min(HARD_MAX_WAVE_RISK_PCT, float(getattr(settings, "wave_risk_pct", None) or WAVE_RISK_PCT_DEFAULT)))
    long_c = max(0.1, min(HARD_MAX_COIN_RISK_PCT, float(getattr(settings, "max_coin_risk_pct", None) or MAX_COIN_RISK_DEFAULT)))
    if str(side or "").upper() == "SHORT":
        sw = getattr(settings, "short_wave_risk_pct", None)
        sc = getattr(settings, "short_max_coin_risk_pct", None)
        if sw is not None and float(sw) > 0:
            short_w = max(0.2, min(HARD_MAX_WAVE_RISK_PCT, float(sw)))
            if sc is not None and float(sc) > 0:
                short_c = max(0.1, min(HARD_MAX_COIN_RISK_PCT, float(sc)))
            else:
                short_c = max(0.1, min(HARD_MAX_COIN_RISK_PCT, round(short_w * 0.6, 2)))
            return short_w, short_c
    return long_w, long_c


def _utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _naive_utc_to_ms(dt: Optional[datetime], fallback_ms: int) -> int:
    if dt is None:
        return fallback_ms
    if dt.tzinfo is None:
        return int(dt.replace(tzinfo=timezone.utc).timestamp() * 1000)
    return int(dt.astimezone(timezone.utc).timestamp() * 1000)


def _fmt_px(px: Optional[float]) -> str:
    """Format crypto prices cleanly without scientific notation (e.g. 105,420.50 or 0.008512)."""
    if px is None:
        return "0"
    val = float(px)
    a = abs(val)
    if a >= 1000.0:
        return f"{val:,.2f}"
    if a >= 1.0:
        return f"{val:.4f}".rstrip("0").rstrip(".")
    if a >= 0.01:
        return f"{val:.5f}".rstrip("0").rstrip(".")
    return f"{val:.7f}".rstrip("0").rstrip(".")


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
        self._last_orphan_check_ts: float = 0.0
        self._orphan_alerted_ts: Dict[Tuple[str, str], float] = {}
        self._ensure_default_settings()

    @property
    def tag(self) -> str:
        return f"[{self.account_label}]"

    def _ensure_default_settings(self):
        if self.account_id != 1:
            return
        Base.metadata.create_all(bind=engine)
        ensure_squeeze_schema_migrations(engine)
        db = SessionLocal()
        try:
            s = db.query(SqueezeSettings).first()
            if s is None:
                s = SqueezeSettings(
                    execution_mode="LIVE",
                    allocation_pct=100.0,
                    wave_risk_pct=WAVE_RISK_PCT_DEFAULT,
                    max_coin_risk_pct=MAX_COIN_RISK_DEFAULT,
                    short_wave_risk_pct=SHORT_WAVE_RISK_PCT_DEFAULT,
                    short_max_coin_risk_pct=SHORT_MAX_COIN_RISK_DEFAULT,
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
        self,
        expected_open_ms: Optional[int] = None,
        min_breadth: Optional[int] = None,
        min_ready: int = 30,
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

        # Strict tiered readiness: require 30/30 initially so a lagging coin never lowers Breadth!
        req = max(26, min(len(SCAN_30_COINS), int(min_ready)))
        if expected_open_ms is not None and ready_cnt < req:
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

    async def on_candle_closed(self, expected_open_ms: int, sec_into_bar: float = 0.0) -> bool:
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

        # Require 30/30 finalized during first 60s, relaxing to 28/30 (60-180s) and 26/30 (>180s)
        if sec_into_bar < 60.0:
            req_ready = 30
        elif sec_into_bar < 180.0:
            req_ready = 28
        else:
            req_ready = 26

        s = self.get_settings()
        ok, coin_results, summary = await self.scan_universe_12h(
            expected_open_ms=expected_open_ms, min_breadth=s.min_breadth, min_ready=req_ready
        )
        if not ok:
            return False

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
            self.last_evaluated_candle_ms = expected_open_ms
            return True

        # Persist wave record(s) BEFORE latching last_evaluated_candle_ms so DB error retries cleanly!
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
        except Exception as e_db:
            db.rollback()
            self.log(f"Lỗi lưu SqueezeWave vào DB (sẽ thử lại): {e_db}", "ERROR")
            return False
        finally:
            db.close()

        if not s.is_active:
            self.last_evaluated_candle_ms = expected_open_ms
            self.log("Phát hiện sóng 12H nhưng bot đang TẠM DỪNG (is_active=False) -> chỉ ghi nhận, không vào lệnh.", "WARNING")
            return True

        had_account_exception = False
        for w in waves:
            if not w["tradable_symbols"]:
                self.log(
                    f"Sóng {w['side']} có Breadth={w['raw_breadth']} ({','.join(w['raw_symbols'])}), "
                    f"nhưng 0 coin thuộc 27 mã giao dịch đạt lọc TakerFlow 52%/48% -> bỏ qua.",
                    "INFO",
                )
                continue

            # Fan out in parallel to Nick 1 and Mirror Nick 2 (isolated error handling + Telegram alert!)
            dispatched: List[Tuple[str, asyncio.Future]] = [
                (self.account_label, self.execute_wave_for_account(w, coin_results, expected_open_ms, s))
            ]
            if (
                self.account_id == 1
                and self.mirror_trader is not None
                and s.account2_enabled
                and (s.execution_mode == "PAPER" or self.mirror_trader.exchange.has_credentials)
            ):
                dispatched.append(
                    (
                        self.mirror_trader.account_label,
                        self.mirror_trader.execute_wave_for_account(w, coin_results, expected_open_ms, s),
                    )
                )

            results = await asyncio.gather(*[coro for _, coro in dispatched], return_exceptions=True)
            for (acc_lbl, _), res in zip(dispatched, results):
                if isinstance(res, Exception):
                    had_account_exception = True
                    err_str = str(res)
                    self.log(f"Lỗi cô lập khi chạy sóng {w['side']} trên {acc_lbl}: {err_str}", "ERROR")
                    await send_telegram_message(
                        f"🚨 <b>[{html.escape(acc_lbl)}] [SQUEEZE 12H] LỖI THỰC THI SÓNG {html.escape(w['side'])}</b>\n"
                        f"Chi tiết: <code>{html.escape(err_str[:400])}</code>\n"
                        f"Bot sẽ tự thử lại trong khung 5 phút (tài khoản đã khớp sẽ tự chống trùng lệnh)."
                    )

        # Only latch last_evaluated_candle_ms if all accounts dispatched without unhandled exceptions!
        if had_account_exception:
            return False

        self.last_evaluated_candle_ms = expected_open_ms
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
            wave_risk_pct, max_coin_risk = get_effective_wave_risk(settings, side)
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

            # 2. Check live Binance positions (strictly TRADABLE_27!) with 3x retry on pre-order fetches
            live_pos_syms = set()
            total_bal = float(settings.paper_balance_usd or 2500.0)
            free_bal = total_bal
            if mode == "LIVE":
                if not self.exchange.has_credentials:
                    self.log("Chưa có Binance API Key -> không thể vào lệnh LIVE.", "ERROR")
                    return
                last_pre_err: Optional[Exception] = None
                for pre_attempt in range(1, 4):
                    try:
                        await self.exchange.load_markets()
                        await self.exchange.ensure_hedge_mode_known()
                        live_pos_by_leg = await self.exchange.get_all_tradable_positions_by_leg()
                        live_pos_syms = {sym for (sym, _leg) in live_pos_by_leg.keys()}
                        total_bal, free_bal = await self.exchange.get_balance_details("USDT")
                        last_pre_err = None
                        break
                    except Exception as e_pre:
                        last_pre_err = e_pre
                        self.log(
                            f"Lỗi tải trạng thái sàn trước sóng {side} (lần {pre_attempt}/3): {e_pre}",
                            "WARNING",
                        )
                        if pre_attempt < 3:
                            await asyncio.sleep(1.0 * pre_attempt)
                if last_pre_err is not None:
                    raise last_pre_err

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
                    f"⚠️ <b>{html.escape(self.tag)} [SQUEEZE 12H] TẠM BỎ QUA SÓNG {html.escape(side)} (THIẾU KÝ QUỸ ĐỆM)</b>\n"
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
                    await self.exchange.load_markets()
                    min_amt, min_cost = self.exchange.get_symbol_limits(sym)
                    if coin_notional < max(5.5, min_cost * 1.05):
                        failed_lines.append(f"{sym}: Notional ${coin_notional:.1f} nhỏ hơn sàn tối thiểu ${min_cost:.1f}")
                        continue

                qty = coin_notional / ref_px
                # Stamp entry_time BEFORE sending MARKET order so fill lookup window never misses entry fills!
                entry_started_at = _utc_now_naive()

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
                        entry_time=entry_started_at,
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
                    f"• <b>{html.escape(sym)}</b> @ <code>{_fmt_px(res['fill_price'])}</code> | "
                    f"SL <code>{_fmt_px(res['sl_price'])}</code> | TP <code>{_fmt_px(res['tp_price'])}</code> | "
                    f"Notional ${actual_notional:,.0f} ({res['leverage']}x, Risk {actual_risk_pct:.2f}%) "
                    f"[Vol {det.get('vrat', 0):.1f}x, TBR {det.get('tbr_pct', 0):.1f}%]{tp_flag}"
                )
                self.log(
                    f"🚀 ĐÃ MỞ [{mode}] {side} {sym} @ {_fmt_px(res['fill_price'])} | "
                    f"SL {_fmt_px(res['sl_price'])} | TP {_fmt_px(res['tp_price'])} "
                    f"| Notional ${actual_notional:,.1f} ({res['leverage']}x, Risk {actual_risk_pct:.2f}%)"
                )

            if opened_lines or failed_lines:
                icon = "🟢" if side == "LONG" else "🔴"
                body = (
                    f"{icon} <b>{html.escape(self.tag)} [SQUEEZE 12H — {html.escape(mode)}] KÍCH HOẠT SÓNG {html.escape(side)}</b>\n"
                    f"<b>Breadth vĩ mô (30 coin):</b> {wave['raw_breadth']} coin ({html.escape(', '.join(wave['raw_symbols']))})\n"
                    f"<b>Ngân sách sóng:</b> {wave_risk_pct:.1f}% chia đều {len(eligible)} mã (trần {max_coin_risk:.1f}%/mã) | "
                    f"<b>SL/TP:</b> -{sl_pct*100:.1f}% / +{tp_pct*100:.1f}% (RR 1:{tp_pct/sl_pct:.0f})\n"
                    f"<b>Số dư tổng:</b> ${total_bal:,.2f} (Free trước lệnh: ${free_bal:,.2f})\n\n"
                )
                if opened_lines:
                    body += "<b>✅ Lệnh đã khớp:</b>\n" + "\n".join(opened_lines) + "\n"
                if failed_lines:
                    body += "\n<b>⚠️ Bỏ qua / Lỗi:</b>\n" + "\n".join(f"• {html.escape(str(x))}" for x in failed_lines)
                await send_telegram_message(body)

    async def manage_open_trades(self):
        """Sync open positions against Binance, close settled trades with exact PnL/fees/funding,
        auto-heal any missing SL/TP strictly for TRADABLE_27 symbols, and run a 60s orphan-position
        watchdog even when DB open_trades is empty.
        """
        async with self._exec_lock:
            # 1. Read lightweight snapshot from DB (NEVER hold DB session open across network awaits!)
            db = SessionLocal()
            try:
                open_rows = db.query(SqueezeTrade).filter(
                    SqueezeTrade.account_id == self.account_id,
                    SqueezeTrade.status == "OPEN",
                ).all()
                snapshots = [
                    {
                        "id": t.id,
                        "mode": (t.mode or "LIVE").upper(),
                        "symbol": t.symbol,
                        "side": t.side,
                        "entry_time": t.entry_time,
                        "entry_price": float(t.entry_price or 0.0),
                        "size": float(t.size or 0.0),
                        "notional_usd": float(t.notional_usd or 0.0),
                        "stop_loss": float(t.stop_loss or 0.0),
                        "take_profit": float(t.take_profit or 0.0),
                    }
                    for t in open_rows
                ]
            finally:
                db.close()

            live_trades = [t for t in snapshots if t["mode"] == "LIVE"]
            paper_trades = [t for t in snapshots if t["mode"] == "PAPER"]
            now_ts = time.time()
            run_watchdog = (now_ts - self._last_watchdog_ts) >= 55.0
            run_orphan_check = (now_ts - self._last_orphan_check_ts) >= 60.0

            # --- A. Manage LIVE trades + 60s Orphan-Position Watchdog ---
            if self.exchange.has_credentials and (live_trades or run_orphan_check):
                live_pos_by_leg = await self.exchange.get_all_tradable_positions_by_leg()

                if run_orphan_check:
                    self._last_orphan_check_ts = now_ts
                    tracked_live_legs = {(t["symbol"], t["side"]) for t in live_trades}
                    for (o_sym, o_side), o_pos in live_pos_by_leg.items():
                        if (o_sym, o_side) not in tracked_live_legs:
                            last_al = self._orphan_alerted_ts.get((o_sym, o_side), 0.0)
                            if now_ts - last_al >= 600.0:
                                self._orphan_alerted_ts[(o_sym, o_side)] = now_ts
                                self.log(
                                    f"🚨 PHÁT HIỆN VỊ THẾ MỒ CÔI / NGOÀI DB: {o_sym} ({o_side}) "
                                    f"qty={o_pos['amount']} @ {_fmt_px(o_pos['entry_price'])} "
                                    f"(uPnL {o_pos['unrealized_pnl']:+.2f} USDT)!",
                                    "ERROR",
                                )
                                await send_telegram_message(
                                    f"🚨 <b>{html.escape(self.tag)} [SQUEEZE 12H] CẢNH BÁO VỊ THẾ CHƯA GHI NHẬN TRONG DB</b>\n"
                                    f"<b>Coin:</b> <b>{html.escape(o_sym)}</b> ({html.escape(o_side)})\n"
                                    f"<b>Khối lượng:</b> <code>{o_pos['amount']}</code> @ <code>{_fmt_px(o_pos['entry_price'])}</code>\n"
                                    f"<b>uPnL hiện tại:</b> {o_pos['unrealized_pnl']:+.2f} USDT\n"
                                    f"Hãy kiểm tra ngay trên Binance (nếu không phải bạn mở tay, hãy kiểm tra SL/TP!)."
                                )
                    # Clean resolved legs from alert throttle cache
                    for leg_k in list(self._orphan_alerted_ts.keys()):
                        if leg_k not in live_pos_by_leg:
                            self._orphan_alerted_ts.pop(leg_k, None)

                if live_trades:
                    if self.exchange.is_hedge_mode is None:
                        try:
                            await self.exchange.ensure_hedge_mode_known()
                        except Exception as e_hm:
                            self.log(f"Cảnh báo xác minh Hedge Mode trong manage_open_trades: {e_hm}", "WARNING")
                    if run_watchdog:
                        self._last_watchdog_ts = now_ts

                    for tr in live_trades:
                        sym = assert_tradable_symbol(tr["symbol"])
                        tr_side = tr["side"]
                        pos = live_pos_by_leg.get((sym, tr_side))
                        entry_ms = _naive_utc_to_ms(tr["entry_time"], int(now_ts * 1000) - 86400_000)
                        age_sec = max(0.0, now_ts - (entry_ms / 1000.0))

                        if pos is None:
                            # Double-check once if trade is very fresh (< 20s) to avoid API race
                            if age_sec < 20.0:
                                continue
                            recheck = await self.exchange.get_symbol_position(sym, side=tr_side, allow_reset=False)
                            if recheck is not None:
                                continue

                            # Position is truly closed on Binance -> clean up any orphan orders on THIS leg only
                            await self.exchange.cancel_symbol_orders(sym, side=tr_side)
                            summary = await self.exchange.fetch_closed_trade_summary(sym, entry_ms, tr_side)
                            if not summary["has_fills"]:
                                await asyncio.sleep(2.0)
                                summary = await self.exchange.fetch_closed_trade_summary(sym, entry_ms, tr_side)

                            exit_px = summary["exit_price"] or (await self.exchange.fetch_mark_price(sym)) or tr["entry_price"]
                            net_pnl = summary["net_pnl"]
                            fees_fund = summary["commission"] + summary["funding_fee"]
                            if not summary["has_fills"] and tr["size"] and tr["entry_price"]:
                                sgn = 1.0 if tr_side == "LONG" else -1.0
                                net_pnl = sgn * (exit_px - tr["entry_price"]) * tr["size"]

                            risk_usd = abs(tr["entry_price"] - tr["stop_loss"]) * tr["size"] if (tr["entry_price"] and tr["stop_loss"] and tr["size"]) else 0.0
                            r_mult = (net_pnl / risk_usd) if risk_usd > 0 else 0.0
                            if net_pnl > 0 and tr["take_profit"] and abs(exit_px - tr["take_profit"]) / max(1e-9, tr["entry_price"]) < 0.02:
                                reason = "TP"
                            elif net_pnl < 0:
                                reason = "SL"
                            else:
                                reason = "CLOSED"

                            db_u = SessionLocal()
                            try:
                                row = db_u.query(SqueezeTrade).filter(
                                    SqueezeTrade.id == tr["id"], SqueezeTrade.status == "OPEN"
                                ).first()
                                if row:
                                    row.status = "CLOSED"
                                    row.exit_time = _utc_now_naive()
                                    row.exit_price = exit_px
                                    row.pnl = round(net_pnl, 4)
                                    row.fees_and_funding = round(fees_fund, 4)
                                    row.r_multiple = round(r_mult, 2)
                                    row.exit_reason = reason
                                    db_u.commit()
                            finally:
                                db_u.close()

                            icon = "💰" if net_pnl >= 0 else "🛑"
                            self.log(
                                f"ĐÓNG LỆNH [LIVE] {sym} ({tr_side}) [{reason}] @ {_fmt_px(exit_px)} "
                                f"| Net PnL: {net_pnl:+.2f} USDT ({r_mult:+.2f}R)"
                            )
                            await send_telegram_message(
                                f"{icon} <b>{html.escape(self.tag)} [SQUEEZE 12H] ĐÓNG LỆNH {html.escape(sym)} ({html.escape(tr_side)}) — {html.escape(reason)}</b>\n"
                                f"<b>Entry → Exit:</b> <code>{_fmt_px(tr['entry_price'])}</code> → <code>{_fmt_px(exit_px)}</code>\n"
                                f"<b>PnL ròng (đã trừ phí/funding):</b> <b>{net_pnl:+.2f} USDT</b> (<b>{r_mult:+.2f}R</b>)\n"
                                f"<b>Phí + Funding:</b> {fees_fund:+.2f} USDT"
                            )
                        elif run_watchdog:
                            # Position is OPEN -> verify BOTH SL and TP exist for THIS leg; auto-heal or emergency-close!
                            ords = await self.exchange.get_symbol_open_orders(sym)
                            if not ords.get("ok"):
                                continue
                            pos_side = pos.get("position_side", "BOTH")
                            close_side_upper = "SELL" if tr_side == "LONG" else "BUY"
                            all_ords = ords["standard"] + ords["algo"]

                            def _matches_leg(o: Dict) -> bool:
                                ops = str(o.get("positionSide") or "BOTH").upper()
                                if self.exchange.is_hedge_mode and pos_side in ("LONG", "SHORT"):
                                    return ops == pos_side
                                return ops in (pos_side, "BOTH")

                            has_sl = any(
                                str(o.get("type") or o.get("orderType") or "").upper() in ("STOP_MARKET", "STOP")
                                and _matches_leg(o)
                                for o in all_ords
                            )
                            has_tp = any(
                                (
                                    str(o.get("type") or o.get("orderType") or "").upper() in ("TAKE_PROFIT", "TAKE_PROFIT_MARKET")
                                    or (
                                        str(o.get("type") or o.get("orderType") or "").upper() == "LIMIT"
                                        and str(o.get("side") or "").upper() == close_side_upper
                                    )
                                )
                                and _matches_leg(o)
                                for o in all_ords
                            )

                            if not has_sl and tr["stop_loss"]:
                                mark_now = float(pos.get("mark_price") or 0.0) or (await self.exchange.fetch_mark_price(sym)) or 0.0
                                sl_breached = (
                                    mark_now > 0
                                    and (
                                        (tr_side == "LONG" and mark_now <= tr["stop_loss"])
                                        or (tr_side == "SHORT" and mark_now >= tr["stop_loss"])
                                    )
                                )
                                if sl_breached:
                                    # Stop already breached while SL was missing -> emergency MARKET close immediately!
                                    _, em_note = await self.exchange._emergency_close_leg(sym, tr_side)
                                    self.log(
                                        f"🚨 Watchdog: {sym} ({tr_side}) mất SL & Mark {_fmt_px(mark_now)} đã xuyên SL {_fmt_px(tr['stop_loss'])} -> {em_note}",
                                        "ERROR",
                                    )
                                    await send_telegram_message(
                                        f"🚨 <b>{html.escape(self.tag)} [SQUEEZE 12H] WATCHDOG ĐÓNG KHẨN {html.escape(sym)} ({html.escape(tr_side)})</b>\n"
                                        f"SL cứng bị mất và giá Mark <code>{_fmt_px(mark_now)}</code> đã xuyên SL <code>{_fmt_px(tr['stop_loss'])}</code>!\n"
                                        f"Kết quả: {html.escape(em_note)}"
                                    )
                                    continue

                                healed = await self.exchange.place_conditional_order(sym, "STOP_MARKET", tr_side, pos["amount"], tr["stop_loss"])
                                if healed:
                                    db_u = SessionLocal()
                                    try:
                                        row = db_u.query(SqueezeTrade).filter(SqueezeTrade.id == tr["id"]).first()
                                        if row:
                                            row.sl_order_id = str(healed.get("id") or healed.get("info", {}).get("algoId") or "")
                                            db_u.commit()
                                    finally:
                                        db_u.close()
                                    self.log(f"🛡️ Watchdog đã tự khôi phục SL cứng {sym} ({tr_side}) @ {_fmt_px(tr['stop_loss'])}", "WARNING")
                                    await send_telegram_message(
                                        f"🛡️ <b>{html.escape(self.tag)} [SQUEEZE 12H] WATCHDOG TỰ KHÔI PHỤC SL {html.escape(sym)} ({html.escape(tr_side)}) @ {_fmt_px(tr['stop_loss'])}</b>"
                                    )
                                else:
                                    self.log(
                                        f"🚨 Watchdog KHÔNG THỂ khôi phục SL cứng cho {sym} ({tr_side}) @ {_fmt_px(tr['stop_loss'])}!",
                                        "ERROR",
                                    )
                                    await send_telegram_message(
                                        f"🚨 <b>{html.escape(self.tag)} [SQUEEZE 12H] LỖI WATCHDOG: KHÔNG VÁ ĐƯỢC SL {html.escape(sym)} ({html.escape(tr_side)})</b>\n"
                                        f"SL mục tiêu: <code>{_fmt_px(tr['stop_loss'])}</code> — vui lòng kiểm tra sàn ngay!"
                                    )

                            if not has_tp and tr["take_profit"]:
                                healed_tp = await self.exchange.place_conditional_order(sym, "TAKE_PROFIT", tr_side, pos["amount"], tr["take_profit"])
                                if healed_tp:
                                    db_u = SessionLocal()
                                    try:
                                        row = db_u.query(SqueezeTrade).filter(SqueezeTrade.id == tr["id"]).first()
                                        if row:
                                            row.tp_order_id = str(healed_tp.get("id") or healed_tp.get("info", {}).get("algoId") or "")
                                            db_u.commit()
                                    finally:
                                        db_u.close()
                                    self.log(f"🛡️ Watchdog đã tự khôi phục TP {sym} ({tr_side}) @ {_fmt_px(tr['take_profit'])}", "WARNING")
                                    await send_telegram_message(
                                        f"🛡️ <b>{html.escape(self.tag)} [SQUEEZE 12H] WATCHDOG TỰ KHÔI PHỤC TP {html.escape(sym)} ({html.escape(tr_side)}) @ {_fmt_px(tr['take_profit'])}</b>"
                                    )
                                else:
                                    self.log(
                                        f"⚠️ Watchdog chưa khôi phục được TP cho {sym} ({tr_side}) @ {_fmt_px(tr['take_profit'])}",
                                        "WARNING",
                                    )
                                    await send_telegram_message(
                                        f"⚠️ <b>{html.escape(self.tag)} [SQUEEZE 12H] WATCHDOG CHƯA VÁ ĐƯỢC TP {html.escape(sym)} ({html.escape(tr_side)}) @ {_fmt_px(tr['take_profit'])}</b>"
                                    )

            # --- B. Manage PAPER trades ---
            if paper_trades:
                marks = await self.exchange.fetch_all_mark_prices()
                for tr in paper_trades:
                    mp = marks.get(tr["symbol"])
                    if not mp:
                        continue
                    hit_sl = (mp <= tr["stop_loss"]) if tr["side"] == "LONG" else (mp >= tr["stop_loss"])
                    hit_tp = (mp >= tr["take_profit"]) if tr["side"] == "LONG" else (mp <= tr["take_profit"])
                    if hit_sl or hit_tp:
                        reason = "SL" if hit_sl else "TP"
                        xp = tr["stop_loss"] if hit_sl else tr["take_profit"]
                        sgn = 1.0 if tr["side"] == "LONG" else -1.0
                        gross = sgn * (xp - tr["entry_price"]) * tr["size"]
                        fee_rate = 0.0014 if hit_sl else 0.0009
                        fee_usd = tr["notional_usd"] * fee_rate
                        net_pnl = gross - fee_usd
                        risk_usd = abs(tr["entry_price"] - tr["stop_loss"]) * tr["size"]
                        db_p = SessionLocal()
                        try:
                            row = db_p.query(SqueezeTrade).filter(
                                SqueezeTrade.id == tr["id"], SqueezeTrade.status == "OPEN"
                            ).first()
                            if row:
                                row.status = "CLOSED"
                                row.exit_time = _utc_now_naive()
                                row.exit_price = xp
                                row.pnl = round(net_pnl, 4)
                                row.fees_and_funding = round(-fee_usd, 4)
                                row.r_multiple = round(net_pnl / max(1e-6, risk_usd), 2)
                                row.exit_reason = reason
                                if self.account_id == 1:
                                    s_row = db_p.query(SqueezeSettings).first()
                                    if s_row:
                                        s_row.paper_balance_usd = max(10.0, float(s_row.paper_balance_usd or 2500.0) + net_pnl)
                                db_p.commit()
                        finally:
                            db_p.close()
                        self.log(f"ĐÓNG LỆNH [PAPER] {tr['symbol']} ({tr['side']}) [{reason}] @ {_fmt_px(xp)} | Net: {net_pnl:+.2f} USDT")

    async def manual_close_trade(self, trade_id: int) -> Tuple[bool, str]:
        """Safely close ONE tracked trade (strictly whitelisted symbol & exact leg!) on request."""
        async with self._exec_lock:
            db = SessionLocal()
            try:
                tr = db.query(SqueezeTrade).filter(
                    SqueezeTrade.id == trade_id,
                    SqueezeTrade.account_id == self.account_id,
                    SqueezeTrade.status == "OPEN",
                ).first()
                if not tr:
                    return False, "Không tìm thấy lệnh đang mở."
                snap = {
                    "id": tr.id,
                    "symbol": tr.symbol,
                    "side": tr.side,
                    "mode": (tr.mode or "LIVE").upper(),
                    "entry_time": tr.entry_time,
                    "entry_price": float(tr.entry_price or 0.0),
                    "size": float(tr.size or 0.0),
                    "notional_usd": float(tr.notional_usd or 0.0),
                    "stop_loss": float(tr.stop_loss or 0.0),
                }
            finally:
                db.close()

            sym = assert_tradable_symbol(snap["symbol"])
            tr_side = snap["side"]
            if snap["mode"] == "LIVE":
                exit_px = await self.exchange.close_symbol_position(sym, side=tr_side)
                entry_ms = _naive_utc_to_ms(snap["entry_time"], 0)
                summary = await self.exchange.fetch_closed_trade_summary(sym, entry_ms, tr_side)
                if not summary["has_fills"]:
                    await asyncio.sleep(2.0)
                    summary = await self.exchange.fetch_closed_trade_summary(sym, entry_ms, tr_side)
                exit_px = summary["exit_price"] or exit_px or (await self.exchange.fetch_mark_price(sym)) or snap["entry_price"]
                net_pnl = summary["net_pnl"]
                fees_fund = summary["commission"] + summary["funding_fee"]
                if not summary["has_fills"] and snap["size"] and snap["entry_price"]:
                    sgn = 1.0 if tr_side == "LONG" else -1.0
                    fees_fund = -(snap["notional_usd"] * 0.0014)
                    net_pnl = sgn * (exit_px - snap["entry_price"]) * snap["size"] + fees_fund
            else:
                exit_px = (await self.exchange.fetch_mark_price(sym)) or snap["entry_price"]
                sgn = 1.0 if tr_side == "LONG" else -1.0
                fees_fund = -(snap["notional_usd"] * 0.0014)
                net_pnl = sgn * (exit_px - snap["entry_price"]) * snap["size"] + fees_fund

            risk_usd = abs(snap["entry_price"] - snap["stop_loss"]) * snap["size"] if (snap["entry_price"] and snap["stop_loss"] and snap["size"]) else 1.0
            db_u = SessionLocal()
            try:
                row = db_u.query(SqueezeTrade).filter(
                    SqueezeTrade.id == snap["id"], SqueezeTrade.status == "OPEN"
                ).first()
                if row:
                    row.status = "CLOSED"
                    row.exit_time = _utc_now_naive()
                    row.exit_price = exit_px
                    row.pnl = round(net_pnl, 4)
                    row.fees_and_funding = round(fees_fund, 4)
                    row.r_multiple = round(net_pnl / max(1e-6, risk_usd), 2)
                    row.exit_reason = "MANUAL"
                    db_u.commit()
            finally:
                db_u.close()

            self.log(f"Đóng tay lệnh #{trade_id} {sym} ({tr_side}) @ {_fmt_px(exit_px)} | Net PnL: {net_pnl:+.2f} USDT")
            return True, f"Đã đóng {sym} ({tr_side}) @ {_fmt_px(exit_px)} (PnL {net_pnl:+.2f} USDT)"
