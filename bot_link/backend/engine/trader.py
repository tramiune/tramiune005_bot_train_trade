"""Independent LINKUSDT 30m Trading Engine (PAPER & LIVE modes).

Safety guarantees:
  - Starts STOPPED (is_running = False) on boot — never fires trades until explicitly started.
  - Defaults to PAPER mode — simulates 100% live Binance prices, intrabar 1m SL-first exits,
    real 8h funding rates, and exact fees (0.07% Market entry/SL, 0.02% Limit Maker TP).
  - Capital is calculated independently (FIXED_USD separate ledger OR ALLOC_PCT of Binance wallet).
  - Completely isolated from bot-sol and bot-xrp (separate DB, port, symbol, orders).
"""
import asyncio
from datetime import datetime, timezone
import time
from typing import Dict, Optional, Tuple
import pandas as pd
from sqlalchemy import text

from database import SessionLocal
from engine.exchange import LinkBinanceFutures, SYMBOL
from engine.strategy_link_30m import (
    RECOMMENDED_BARS,
    SL_PCT,
    TIMEFRAME,
    TP_PCT,
    check_link_signal,
)
from engine.telegram import send_telegram_message
from models import LinkLog, LinkSettings, LinkTrade

FEE_TAKER_SLIP = 0.0007  # 0.05% taker + 0.02% slippage
FEE_MAKER_TP = 0.0002    # 0.02% maker limit TP
LINK_MIN_NOTIONAL_USD = 20.5  # Binance LINKUSDT MIN_NOTIONAL = $20 (+buffer)


def ensure_link_schema_migrations(db_engine):
    """Idempotent SQLite schema migration preserving all existing rows."""
    with db_engine.begin() as conn:
        t_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(link_trades)")).fetchall()}
        if t_cols and "account_id" not in t_cols:
            conn.execute(text("ALTER TABLE link_trades ADD COLUMN account_id INTEGER DEFAULT 1"))
        s_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(link_settings)")).fetchall()}
        if s_cols and "account2_enabled" not in s_cols:
            conn.execute(text("ALTER TABLE link_settings ADD COLUMN account2_enabled BOOLEAN DEFAULT 1"))
        if s_cols and "short_risk_pct" not in s_cols:
            conn.execute(text("ALTER TABLE link_settings ADD COLUMN short_risk_pct REAL"))


def get_effective_risk_pct(settings: LinkSettings, side: Optional[str] = None) -> float:
    """Return configured risk % for LONG (risk_pct) or SHORT (short_risk_pct if set, else risk_pct)."""
    base = float(settings.risk_pct)
    if side and str(side).upper() == "SHORT":
        sr = getattr(settings, "short_risk_pct", None)
        if sr is not None and float(sr) > 0:
            return float(sr)
    return base


def get_or_create_settings(db) -> LinkSettings:
    s = db.query(LinkSettings).first()
    if not s:
        s = LinkSettings(
            execution_mode="PAPER",
            capital_mode="ALLOC_PCT",
            fixed_capital_usd=1500.0,
            paper_balance_usd=1500.0,
            allocation_pct=100.0,
            risk_pct=3.0,
            short_risk_pct=1.5,
            use_funding_filter=True,
            sl_pct=2.0,
            tp_pct=24.0,
            is_active=False,
            account2_enabled=True,
        )
        db.add(s)
        db.commit()
        db.refresh(s)
    return s


class LinkTradingEngine:
    def __init__(
        self,
        account_id: int = 1,
        account_label: str = "NICK 1",
        api_key: Optional[str] = None,
        secret_key: Optional[str] = None,
    ):
        self.account_id: int = account_id
        self.account_label: str = account_label
        self.exchange = LinkBinanceFutures(api_key=api_key, secret_key=secret_key)
        # AN TOÀN TUYỆT ĐỐI: Mặc định STOPPED khi khởi động mới; chỉ auto-resume nếu DB đã lưu is_active=True!
        self.is_running: bool = False
        self.last_signal_details: Dict = {}
        self.last_candle_open_ms: int = 0
        self._last_logged_candle_ms: int = 0
        self._last_live_order_audit_ts: float = 0.0
        self._last_orphan_alert_ts: float = 0.0
        self._trade_lock: asyncio.Lock = asyncio.Lock()
        self.mirror_trader: Optional["LinkTradingEngine"] = None

    @property
    def _tag_prefix(self) -> str:
        return f"[{self.account_label}]"

    def load_persisted_state(self):
        db = SessionLocal()
        try:
            s = get_or_create_settings(db)
            if self.account_id == 2:
                self.is_running = bool(getattr(s, "account2_enabled", True)) and self.exchange.has_credentials
                if self.is_running:
                    l_r = get_effective_risk_pct(s, "LONG")
                    s_r = get_effective_risk_pct(s, "SHORT")
                    self.log(f"Sẵn sàng Mirror {self.account_label} (Risk=L {l_r}% / S {s_r}%, Alloc={s.allocation_pct}%).")
                return
            if s.execution_mode == "LIVE" and not self.exchange.has_credentials:
                self.is_running = False
                return
            self.is_running = bool(getattr(s, "is_active", False))
            if self.is_running:
                l_r = get_effective_risk_pct(s, "LONG")
                s_r = get_effective_risk_pct(s, "SHORT")
                self.log(f"Tự động khôi phục trạng thái RUNNING (Mode={s.execution_mode} | Alloc={s.allocation_pct}% | Risk=L {l_r}% / S {s_r}%).")
        finally:
            db.close()

    def log(self, message: str, level: str = "INFO"):
        pref = f"{self._tag_prefix} " if self.account_id != 1 else ""
        print(f"[{level}] [LINK 30m] {pref}{message}", flush=True)
        db = SessionLocal()
        try:
            db.add(LinkLog(level=level, message=f"{pref}{message}"))
            db.commit()
        except Exception:
            pass
        finally:
            db.close()

    def start(self):
        self.is_running = True
        db = SessionLocal()
        s = get_or_create_settings(db)
        s.is_active = True
        s.updated_at = datetime.now(timezone.utc)
        db.commit()
        mode = s.execution_mode
        use_ff = s.use_funding_filter
        db.close()
        self.log(f"ĐÃ BẬT BOT LINK 30m (Chế độ: {mode} | Lọc Funding: {'BẬT' if use_ff else 'TẮT'}).")

    def stop(self, persist: bool = True):
        self.is_running = False
        if persist:
            db = SessionLocal()
            try:
                s = get_or_create_settings(db)
                s.is_active = False
                s.updated_at = datetime.now(timezone.utc)
                db.commit()
            finally:
                db.close()
        self.log("ĐÃ TẠM DỪNG BOT LINK 30m (Không mở thêm lệnh mới; vị thế đang mở vẫn được theo dõi).")

    async def compute_position_plan(
        self,
        entry_price: float,
        settings: LinkSettings,
        side: Optional[str] = None,
    ) -> Tuple[float, float, float, int, float]:
        """Return (base_capital_usd, risk_usd, notional_usd, leverage, link_qty)."""
        sl_frac = max(0.005, float(settings.sl_pct) / 100.0)
        risk_frac = max(0.001, get_effective_risk_pct(settings, side) / 100.0)

        if settings.execution_mode == "PAPER":
            base_capital = max(10.0, float(settings.paper_balance_usd))
            free_margin = base_capital
        else:
            if settings.capital_mode == "ALLOC_PCT":
                total_bal, free_bal = await self.exchange.get_balance_details("USDT")
                base_capital = max(0.0, total_bal * (float(settings.allocation_pct) / 100.0))
                free_margin = max(0.0, float(free_bal or 0.0))
            else:
                base_capital = max(0.0, float(settings.fixed_capital_usd))
                _, free_bal = await self.exchange.get_balance_details("USDT")
                free_margin = max(0.0, float(free_bal or 0.0))

        risk_usd = base_capital * risk_frac
        desired_notional = risk_usd / sl_frac

        brackets = await self.exchange.get_leverage_brackets()
        target_b = brackets[-1]
        for b in brackets:
            if b["floor"] <= desired_notional <= b["cap"]:
                target_b = b
                break

        # LIVE: luôn tôn trọng free_margin thực tế trên sàn (chừa 15% quỹ đệm), không dùng max() lấy tiền ảo
        usable_margin = (free_margin * 0.85) if settings.execution_mode == "LIVE" else (base_capital * 0.90)
        self._last_usable_margin = usable_margin
        max_notional = min(target_b["cap"], usable_margin * target_b["max_lev"])
        notional_usd = min(desired_notional, max_notional)
        # Đồng bộ lại bracket theo notional thực tế sau khi co
        for b in brackets:
            if b["floor"] <= notional_usd <= b["cap"]:
                target_b = b
                break
        needed_lev = max(1, min(target_b["max_lev"], int((notional_usd / max(1e-6, usable_margin)) + 1))) if usable_margin > 0 else 1
        # Cross-margin knob at 20x (capped by Binance tier max_lev) keeps initial margin tiny (~$95)
        # without altering SL risk or liquidation on Cross Margin, preserving Free Margin for SOL & XRP.
        leverage = min(target_b["max_lev"], max(20, needed_lev))
        qty = notional_usd / max(1e-6, entry_price)
        return base_capital, risk_usd, notional_usd, leverage, qty

    async def refresh_live_indicators(self) -> Dict:
        """Fetch latest 1,500 30m candles + latest settled funding rate and compute indicator state."""
        ohlcv = await self.exchange.fetch_ohlcv(TIMEFRAME, limit=RECOMMENDED_BARS, fresh=True)
        if not ohlcv or len(ohlcv) < 1000:
            return {"ready": False, "reason": "Không đủ dữ liệu nến 30m từ Binance"}
        df = pd.DataFrame(ohlcv, columns=["timestamp", "open", "high", "low", "close", "volume"])
        fr_rate, fr_time = await self.exchange.fetch_last_settled_funding_rate()

        db = SessionLocal()
        s = get_or_create_settings(db)
        use_ff = bool(s.use_funding_filter)
        db.close()

        sig, details = check_link_signal(df, last_funding_rate=fr_rate, use_funding_filter=use_ff, bar_index=-2)
        details["funding_time_ms"] = fr_time
        details["live_price"] = round(float(df["close"].iloc[-1]), 4)
        self.last_signal_details = details
        return details

    async def on_candle_closed(self, expected_open_ms: int) -> bool:
        """Triggered strictly when a 30m candle closes on Binance server clock."""
        ohlcv = await self.exchange.fetch_ohlcv(TIMEFRAME, limit=RECOMMENDED_BARS, fresh=True)
        if not ohlcv or len(ohlcv) < 1000:
            return False

        df = pd.DataFrame(ohlcv, columns=["timestamp", "open", "high", "low", "close", "volume"])
        df = df.drop_duplicates(subset=["timestamp"]).sort_values("timestamp").reset_index(drop=True)
        latest_ts = int(df["timestamp"].iloc[-1])
        closed_ts = int(df["timestamp"].iloc[-2])
        if latest_ts < expected_open_ms + 1_800_000 or closed_ts < expected_open_ms:
            return False  # Wait for Binance CDN to open next bar and finalize the just-closed 30m bar

        if closed_ts == self.last_candle_open_ms:
            return True  # Already processed this exact bar

        fr_rate, fr_time = await self.exchange.fetch_last_settled_funding_rate()

        db = SessionLocal()
        s = get_or_create_settings(db)
        use_ff = bool(s.use_funding_filter)
        exec_mode = s.execution_mode
        acc2_on = bool(getattr(s, "account2_enabled", True))
        open_db_trade = db.query(LinkTrade).filter(
            LinkTrade.account_id == self.account_id,
            LinkTrade.mode == exec_mode,
            LinkTrade.status == "OPEN",
        ).first()
        db.close()

        # Retry funding rate once if filter is enabled and transient glitch returned None
        if use_ff and fr_rate is None:
            await asyncio.sleep(0.8)
            fr_rate, fr_time = await self.exchange.fetch_last_settled_funding_rate()

        sig, details = check_link_signal(df, last_funding_rate=fr_rate, use_funding_filter=use_ff, bar_index=-2)
        details["funding_time_ms"] = fr_time
        details["live_price"] = round(float(df["close"].iloc[-1]), 4)
        self.last_signal_details = details

        # Log closed-bar snapshot once per closed bar (avoid duplicate log spam on network retry)
        if closed_ts != self._last_logged_candle_ms:
            self._last_logged_candle_ms = closed_ts
            fr_str = f"{fr_rate*100:+.4f}%" if fr_rate is not None else "N/A"
            self.log(
                f"Đóng nến 30m | Close={details['close']} | NW=[{details['nw_lower']}..{details['nw_upper']}] "
                f"| RSI={details['rsi']} | Vol={details['vol_ratio']}x | FR={fr_str} | Raw={details['raw_signal']} -> Final={sig}"
            )
            if details.get("blocked_reason"):
                self.log(details["blocked_reason"], "WARNING")

        if sig == "NONE":
            self.last_candle_open_ms = closed_ts
            return True

        # Nick 2 fan-out eligibility (evaluated independently of Nick 1 open position!)
        can_run_acc2 = (
            self.account_id == 1
            and exec_mode == "LIVE"
            and acc2_on
            and self.mirror_trader is not None
            and self.mirror_trader.is_running
            and self.mirror_trader.exchange.has_credentials
        )
        run_acc1 = bool(self.is_running)

        if not run_acc1 and not can_run_acc2:
            self.last_candle_open_ms = closed_ts
            return True

        # Rule for Nick 1: strictly 1 open position at a time (does NOT block Nick 2!)
        if run_acc1 and open_db_trade is not None:
            self.log(f"Bỏ qua tín hiệu {sig} vì đang có lệnh {open_db_trade.side} #{open_db_trade.id} đang mở.")
            run_acc1 = False

        if run_acc1 and exec_mode == "LIVE":
            try:
                live_pos = await self.exchange.get_link_position()
                live_ords = await self.exchange.get_link_open_orders()
            except Exception as e_pos:
                self.log(f"Lag mạng khi kiểm tra vị thế/lệnh LINKUSDT ({e_pos}) -> sẽ tự thử lại sau 1.5s, không bỏ sót tín hiệu {sig}!", "WARNING")
                await self.exchange.reset_session()
                return False
            if live_pos is not None:
                self.log(f"Bỏ qua tín hiệu {sig} vì trên sàn Binance đang có vị thế LINKUSDT {live_pos['side']} mở.")
                run_acc1 = False
            elif not live_ords.get("ok"):
                self.log("Không đọc được danh sách lệnh chờ LINKUSDT -> thử lại sau 1.5s để chống chồng lệnh!", "WARNING")
                return False
            elif any(str(o.get("type", "")).upper() == "LIMIT" for o in live_ords.get("standard", [])):
                self.log(f"Bỏ qua tín hiệu {sig} vì trên sàn đang có lệnh LIMIT LINKUSDT chờ khớp.")
                run_acc1 = False

        if not run_acc1 and not can_run_acc2:
            self.last_candle_open_ms = closed_ts
            return True

        entry_ref = float(df["close"].iloc[-2])  # Signal candle close price (sizing reference; live entry uses MARKET)
        plan = None
        if run_acc1:
            # Pre-compute sizing plan BEFORE committing last_candle_open_ms so transient balance API lag retries cleanly
            db = SessionLocal()
            try:
                s_plan = get_or_create_settings(db)
                try:
                    plan = await self.compute_position_plan(entry_ref, s_plan, side=sig)
                except Exception as e_plan:
                    self.log(f"Lag mạng khi tính size lệnh LINK ({e_plan}) -> sẽ tự thử lại sau 1.5s, không bỏ sót tín hiệu {sig}!", "WARNING")
                    await self.exchange.reset_session()
                    return False
            finally:
                db.close()

        # Commit bar marker ONLY immediately before order execution (prevents both missed signals & double entries)
        self.last_candle_open_ms = closed_ts
        tasks = []
        task_labels = []
        if run_acc1:
            tasks.append(
                self.open_trade(
                    side=sig,
                    entry_ref_price=entry_ref,
                    funding_rate=fr_rate,
                    tag="",
                    precomputed_plan=plan,
                )
            )
            task_labels.append(self.account_label)
        # Fan-out song song sang Nick 2 (độc lập với trạng thái đang mở của Nick 1 — bọc cô lập lỗi 100%!)
        if can_run_acc2:
            tasks.append(
                self.mirror_trader.execute_mirrored_signal(
                    side=sig,
                    entry_ref_price=entry_ref,
                    funding_rate=fr_rate,
                )
            )
            task_labels.append(self.mirror_trader.account_label)
        if tasks:
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for idx_r, res_item in enumerate(results):
                if isinstance(res_item, Exception):
                    who = task_labels[idx_r] if idx_r < len(task_labels) else "UNKNOWN"
                    self.log(f"[{who}] Lỗi cô lập khi thực thi song song tín hiệu {sig}: {res_item}", "ERROR")
        return True

    async def execute_mirrored_signal(
        self,
        side: str,
        entry_ref_price: float,
        funding_rate: Optional[float] = None,
    ) -> Dict:
        """Isolated execution path for Nick 2 triggered by Nick 1's signal (full 3-layer anti-duplicate guard)."""
        try:
            db = SessionLocal()
            try:
                s = get_or_create_settings(db)
                if not getattr(s, "account2_enabled", True) or s.execution_mode != "LIVE":
                    return {"status": "skipped", "message": "Account 2 disabled or not LIVE"}
                open_db = db.query(LinkTrade).filter(
                    LinkTrade.account_id == self.account_id,
                    LinkTrade.mode == "LIVE",
                    LinkTrade.status == "OPEN",
                ).first()
            finally:
                db.close()

            if open_db is not None:
                self.log(f"Bỏ qua tín hiệu {side} vì đang có lệnh {open_db.side} #{open_db.id} đang mở.")
                return {"status": "skipped", "message": "Already open in DB"}

            live_pos = await self.exchange.get_link_position()
            if live_pos is not None:
                self.log(f"Bỏ qua tín hiệu {side} vì trên sàn Binance đang có vị thế LINKUSDT {live_pos['side']} mở.")
                return {"status": "skipped", "message": "Already open on exchange"}

            live_ords = await self.exchange.get_link_open_orders()
            if not live_ords.get("ok"):
                self.log(f"Không đọc được lệnh chờ LINKUSDT trên {self.account_label} -> hủy mở lệnh mới để chống chồng lệnh!", "WARNING")
                return {"status": "skipped", "message": "Open orders query failed"}
            if any(str(o.get("type", "")).upper() == "LIMIT" for o in live_ords.get("standard", [])):
                self.log(f"Bỏ qua tín hiệu {side} vì trên sàn đang có lệnh LIMIT LINKUSDT chờ khớp.")
                return {"status": "skipped", "message": "Resting LIMIT order exists"}

            return await self.open_trade(
                side=side,
                entry_ref_price=entry_ref_price,
                funding_rate=funding_rate,
                tag="",
            )
        except Exception as e:
            self.log(f"Lỗi thực thi tín hiệu Mirror {side}: {e}", "ERROR")
            await send_telegram_message(f"⚠️ <b>{self._tag_prefix} [LIVE — LINK 30m] LỖI MIRROR {side}</b>\n<code>{e}</code>")
            return {"status": "error", "message": str(e)}

    async def open_trade(
        self,
        side: str,
        entry_ref_price: float,
        funding_rate: Optional[float] = None,
        tag: str = "",
        precomputed_plan: Optional[Tuple[float, float, float, int, float]] = None,
        order_type: str = "market",
    ) -> Dict:
        async with self._trade_lock:
            return await self._open_trade_locked(
                side=side,
                entry_ref_price=entry_ref_price,
                funding_rate=funding_rate,
                tag=tag,
                precomputed_plan=precomputed_plan,
                order_type=order_type,
            )

    async def _open_trade_locked(
        self,
        side: str,
        entry_ref_price: float,
        funding_rate: Optional[float] = None,
        tag: str = "",
        precomputed_plan: Optional[Tuple[float, float, float, int, float]] = None,
        order_type: str = "market",
    ) -> Dict:
        db = SessionLocal()
        s = get_or_create_settings(db)
        exec_mode = s.execution_mode
        sl_pct = float(s.sl_pct) / 100.0
        tp_pct = float(s.tp_pct) / 100.0
        applied_risk_pct = get_effective_risk_pct(s, side)
        if precomputed_plan is not None:
            base_cap, risk_usd, notional_usd, leverage, qty = precomputed_plan
        else:
            base_cap, risk_usd, notional_usd, leverage, qty = await self.compute_position_plan(entry_ref_price, s, side=side)
        db.close()

        now_utc = datetime.now(timezone.utc)
        now_ms = int(now_utc.timestamp() * 1000)
        ord_type_clean = (order_type or "market").lower()

        if exec_mode == "PAPER":
            fill_price = entry_ref_price
            sl_price = round(fill_price * (1.0 - sl_pct) if side == "LONG" else fill_price * (1.0 + sl_pct), 4)
            tp_price = round(fill_price * (1.0 + tp_pct) if side == "LONG" else fill_price * (1.0 - tp_pct), 4)
            entry_fee = notional_usd * (FEE_TAKER_SLIP if ord_type_clean == "market" else FEE_MAKER_TP)

            db = SessionLocal()
            tr = LinkTrade(
                account_id=self.account_id,
                symbol=SYMBOL,
                mode="PAPER",
                side=side,
                entry_price=fill_price,
                stop_loss=sl_price,
                take_profit=tp_price,
                size=round(qty, 4),
                notional_usd=round(notional_usd, 2),
                risk_usd=round(risk_usd, 2),
                leverage=leverage,
                funding_at_entry=funding_rate,
                funding_paid_usd=0.0,
                fee_usd=round(entry_fee, 4),
                status="OPEN",
                entry_time=now_utc,
                last_funding_check_ms=now_ms,
            )
            db.add(tr)
            db.commit()
            db.refresh(tr)
            tid = tr.id
            db.close()

            self.log(
                f"[📝 PAPER] MỞ LỆNH #{tid} {side} LINK/USDT @ {fill_price:.4f} | SL={sl_price:.4f} (-{sl_pct*100:.1f}%) "
                f"| TP={tp_price:.4f} (+{tp_pct*100:.0f}%) | Size={qty:.2f} LINK (${notional_usd:,.1f}, {leverage}x) | Risk=${risk_usd:.2f}{tag}"
            )
            paper_entry_lbl = "Market" if ord_type_clean == "market" else "Limit"
            await send_telegram_message(
                f"📝 <b>{self._tag_prefix} [PAPER — LINK 30m] MỞ LỆNH {side}</b>{tag}\n"
                f"<b>Entry ({paper_entry_lbl}):</b> {fill_price:.4f} | <b>SL:</b> {sl_price:.4f} | <b>TP (Limit Maker):</b> {tp_price:.4f}\n"
                f"<b>Size:</b> {qty:.2f} LINK (${notional_usd:,.1f} / {leverage}x) | <b>Risk:</b> ${risk_usd:.2f}"
            )
            return {"status": "ok", "mode": "PAPER", "trade_id": tid, "message": f"Đã mở lệnh PAPER {side} @ {fill_price:.4f}"}

        # LIVE MIN_NOTIONAL GUARD (tránh bắn lệnh lỗi khi ví chưa nạp đủ tối thiểu $20 notional của LINKUSDT)
        if notional_usd < LINK_MIN_NOTIONAL_USD:
            msg_min = (
                f"Bỏ qua lệnh LIVE {side} LINKUSDT: Notional dự kiến ${notional_usd:.2f} < mức tối thiểu sàn "
                f"(${LINK_MIN_NOTIONAL_USD:.1f}) với vốn hiện tại ${base_cap:.2f}."
            )
            self.log(msg_min, "WARNING")
            await send_telegram_message(
                f"ℹ️ <b>{self._tag_prefix} [LINK 30m] BỎ QUA LỆNH {side} (CHƯA ĐỦ VỐN TỐI THIỂU)</b>\n"
                f"Vốn hiện tại: ${base_cap:.2f} → Notional ${notional_usd:.2f} &lt; ${LINK_MIN_NOTIONAL_USD:.0f} (tối thiểu của Binance LINKUSDT)."
            )
            return {"status": "skipped", "message": msg_min}

        # LIVE EXECUTION ON BINANCE FUTURES (MARKET Entry + STOP_MARKET SL + TAKE_PROFIT Conditional Limit TP)
        res = await self.exchange.execute_link_live_trade(
            side=side,
            amount=qty,
            leverage=leverage,
            entry_price=entry_ref_price,
            sl_pct=sl_pct,
            tp_pct=tp_pct,
            order_type=ord_type_clean,
            max_usable_margin=getattr(self, "_last_usable_margin", None),
        )
        if not res:
            err = self.exchange.last_error or "Lỗi không rõ khi đặt lệnh Binance"
            self.log(f"[LIVE] ĐẶT LỆNH {side} THẤT BẠI: {err}", "ERROR")
            await send_telegram_message(f"⚠️ <b>{self._tag_prefix} [LIVE — LINK 30m] ĐẶT LỆNH {side} THẤT BẠI</b>\n<code>{err}</code>")
            return {"status": "error", "message": err}

        fill_price = res["fill_price"]
        real_qty = res["amount"]
        real_notional = fill_price * real_qty
        sl_price = res["sl_price"]
        tp_price = res["tp_price"]
        tp_type_lbl = res.get("tp_type", "TAKE_PROFIT (LIMIT)")
        entry_type_lbl = res.get("order_type", ord_type_clean).upper()

        db = SessionLocal()
        tr = LinkTrade(
            account_id=self.account_id,
            symbol=SYMBOL,
            mode="LIVE",
            side=side,
            entry_price=fill_price,
            stop_loss=sl_price,
            take_profit=tp_price,
            size=real_qty,
            notional_usd=round(real_notional, 2),
            risk_usd=round(risk_usd, 2),
            leverage=leverage,
            funding_at_entry=funding_rate,
            status="OPEN",
            entry_time=now_utc,
            last_funding_check_ms=now_ms,
        )
        db.add(tr)
        db.commit()
        db.refresh(tr)
        tid = tr.id
        db.close()

        tp_note = "" if res.get("tp_placed", True) else f" ⚠️ CẢNH BÁO CHƯA ĐẶT ĐƯỢC TP ({res.get('tp_error')})"
        action_lbl = "ĐÃ KHỚP LỆNH" if entry_type_lbl == "MARKET" else "ĐÃ ĐẶT LỆNH"
        self.log(
            f"[🚀 LIVE] {action_lbl} #{tid} {side} ({entry_type_lbl}) LINK/USDT @ {fill_price:.4f} | SL={sl_price:.4f} (STOP_MARKET) "
            f"| TP={tp_price:.4f} ({tp_type_lbl}) | Size={real_qty} LINK (${real_notional:,.1f}, {leverage}x){tag}{tp_note}"
        )
        await send_telegram_message(
            f"🚀 <b>{self._tag_prefix} [LIVE — LINK 30m] {action_lbl} {side} ({entry_type_lbl})</b>{tag}\n"
            f"<b>Entry ({entry_type_lbl}):</b> {fill_price:.4f}\n"
            f"<b>SL (STOP_MARKET):</b> {sl_price:.4f} (-{sl_pct*100:.1f}%)\n"
            f"<b>TP ({tp_type_lbl}):</b> {tp_price:.4f} (+{tp_pct*100:.0f}%)\n"
            f"<b>Notional:</b> ${real_notional:,.1f} ({leverage}x) | <b>Risk:</b> ${risk_usd:.2f} ({applied_risk_pct:.2f}%){tp_note}"
        )
        return {"status": "ok", "mode": "LIVE", "trade_id": tid, "message": f"Đã {'khớp' if entry_type_lbl == 'MARKET' else 'đặt'} lệnh LIVE {side} ({entry_type_lbl}) @ {fill_price:.4f}"}

    async def _check_unfilled_limit_invalidated(self, tr: LinkTrade, mark_p: float) -> Tuple[Optional[str], str]:
        """Kiểm tra lệnh chờ LIMIT LINKUSDT chưa khớp đã bị vô hiệu hóa do giá chạm vùng SL (-2%) hoặc TP (+24%) hay chưa.
        KHÔNG hủy theo thời gian — đồng nhất 100% với bot-xrp!
        """
        sl = float(tr.stop_loss or 0.0)
        tp = float(tr.take_profit or 0.0)
        side = tr.side

        # 1) Kiểm tra trực tiếp giá Mark hiện tại
        if mark_p and mark_p > 0:
            if side == "LONG":
                if sl > 0 and mark_p <= sl:
                    return "SL", f"giá Mark ({mark_p:.4f}) đã chạm vùng SL ({sl:.4f})"
                if tp > 0 and mark_p >= tp:
                    return "TP", f"giá Mark ({mark_p:.4f}) đã chạm vùng TP ({tp:.4f})"
            else:
                if sl > 0 and mark_p >= sl:
                    return "SL", f"giá Mark ({mark_p:.4f}) đã chạm vùng SL ({sl:.4f})"
                if tp > 0 and mark_p <= tp:
                    return "TP", f"giá Mark ({mark_p:.4f}) đã chạm vùng TP ({tp:.4f})"

        # 2) Kiểm tra râu nến từ đầu cây nến 5m chứa thời điểm đặt lệnh
        if tr.entry_time and (sl > 0 or tp > 0):
            try:
                entry_ts_ms = int(tr.entry_time.replace(tzinfo=timezone.utc).timestamp() * 1000)
                age_sec = max(0.0, time.time() - (entry_ts_ms / 1000.0))
                if age_sec < 4 * 86400:
                    tf = "5m"
                    bar_ms = 300_000
                else:
                    tf = "1h"
                    bar_ms = 3_600_000
                entry_bar_open_ms = (entry_ts_ms // bar_ms) * bar_ms
                candles = await self.exchange.fetch_ohlcv(tf, limit=500, fresh=True)
                bars_after = [c for c in (candles or []) if int(c[0]) >= entry_bar_open_ms]
                if bars_after:
                    hi = max(float(c[2]) for c in bars_after)
                    lows = [float(c[3]) for c in bars_after if float(c[3]) > 0]
                    lo = min(lows) if lows else 0.0
                    if side == "LONG":
                        if sl > 0 and lo > 0 and lo <= sl:
                            return "SL", f"râu nến sau vào lệnh ({lo:.4f}) đã chạm vùng SL ({sl:.4f})"
                        if tp > 0 and hi >= tp:
                            return "TP", f"râu nến sau vào lệnh ({hi:.4f}) đã chạm vùng TP ({tp:.4f})"
                    else:
                        if sl > 0 and hi >= sl:
                            return "SL", f"râu nến sau vào lệnh ({hi:.4f}) đã chạm vùng SL ({sl:.4f})"
                        if tp > 0 and lo > 0 and lo <= tp:
                            return "TP", f"râu nến sau vào lệnh ({lo:.4f}) đã chạm vùng TP ({tp:.4f})"
            except Exception as e_chk:
                self.log(f"Cảnh báo kiểm tra vùng SL/TP cho lệnh chờ LIMIT: {e_chk}", "WARNING")

        return None, ""

    async def manage_open_trades(self):
        """Monitor open PAPER trades (exact 1m SL-first + real 8h funding) and sync LIVE positions."""
        async with self._trade_lock:
            db = SessionLocal()
            try:
                s = get_or_create_settings(db)
                open_trades = db.query(LinkTrade).filter(
                    LinkTrade.account_id == self.account_id,
                    LinkTrade.status == "OPEN",
                ).all()
                now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

                if not open_trades:
                    # Watchdog mồ côi mỗi 60s ngay cả khi DB trống (chỉ cho chế độ LIVE có API key)
                    if s.execution_mode == "LIVE" and self.exchange.has_credentials:
                        now_ts = time.time()
                        if now_ts - self._last_live_order_audit_ts >= 60.0:
                            self._last_live_order_audit_ts = now_ts
                            try:
                                pos = await self.exchange.get_link_position()
                                ords = await self.exchange.get_link_open_orders()
                                if pos is not None and now_ts - self._last_orphan_alert_ts >= 600.0:
                                    self._last_orphan_alert_ts = now_ts
                                    self.log(f"🚨 WATCHDOG: Phát hiện vị thế mồ côi LINKUSDT {pos['side']} ({pos['amount']}) trên sàn không có trong DB!", "ERROR")
                                    await send_telegram_message(
                                        f"🚨 <b>{self._tag_prefix} [WATCHDOG — LINK 30m] VỊ THẾ MỒ CÔI!</b>\n"
                                        f"Sàn có vị thế {pos['side']} {pos['amount']} LINK @ {pos['entry_price']} nhưng DB trống — kiểm tra Binance ngay!"
                                    )
                                elif pos is None and ords.get("ok"):
                                    leftovers = [
                                        a for a in ords.get("algo", [])
                                        if a.get("orderType") in ("STOP_MARKET", "TAKE_PROFIT_MARKET", "TAKE_PROFIT")
                                    ]
                                    if leftovers and not any(str(o.get("type", "")).upper() == "LIMIT" for o in ords.get("standard", [])):
                                        self.log(f"🧹 Watchdog tự dọn {len(leftovers)} lệnh SL/TP mồ côi LINKUSDT khi đã phẳng.", "WARNING")
                                        await self.exchange.cancel_link_orders()
                            except Exception as e_wd:
                                self.log(f"Cảnh báo Watchdog LINK: {e_wd}", "WARNING")
                    return

                for tr in open_trades:
                    if tr.mode == "PAPER":
                        await self._update_paper_trade(db, s, tr, now_ms)
                    elif tr.mode == "LIVE":
                        await self._sync_live_trade(db, tr)
            finally:
                db.close()

    async def _update_paper_trade(self, db, settings: LinkSettings, tr: LinkTrade, now_ms: int):
        # 1. Accrue any settled 8h funding payments since last check
        last_f_ms = tr.last_funding_check_ms or int(tr.entry_time.replace(tzinfo=timezone.utc).timestamp() * 1000)
        f_events = await self.exchange.fetch_funding_events(last_f_ms, now_ms)
        sign = 1.0 if tr.side == "LONG" else -1.0
        for ft_ms, fr_val in f_events:
            # Long pays when FR > 0; Short receives when FR > 0
            tr.funding_paid_usd = float(tr.funding_paid_usd or 0.0) + (-sign * fr_val * tr.notional_usd)
            tr.last_funding_check_ms = max(tr.last_funding_check_ms or 0, ft_ms)

        # 2. Check 1m candles since entry for exact intrabar SL-first / Maker-TP fill
        entry_ms = int(tr.entry_time.replace(tzinfo=timezone.utc).timestamp() * 1000)
        since_ms = max(entry_ms, now_ms - 3600 * 1000)  # Check last 60m of 1m bars (or since entry)
        bars_1m = await self.exchange.fetch_ohlcv_since("1m", since_ms, limit=120)
        exit_reason = None
        exit_price = None

        for b in bars_1m or []:
            bt = int(b[0])
            if bt < entry_ms:
                continue
            bo, bh, bl = float(b[1]), float(b[2]), float(b[3])
            # Conservative honest-backtest order: SL gap -> SL touch -> TP strict trade-through
            if tr.side == "LONG":
                if bo <= tr.stop_loss:
                    exit_reason, exit_price = "SL", bo
                    break
                if bl <= tr.stop_loss:
                    exit_reason, exit_price = "SL", tr.stop_loss
                    break
                if bh > tr.take_profit:
                    exit_reason, exit_price = "TP", tr.take_profit
                    break
            else:
                if bo >= tr.stop_loss:
                    exit_reason, exit_price = "SL", bo
                    break
                if bh >= tr.stop_loss:
                    exit_reason, exit_price = "SL", tr.stop_loss
                    break
                if bl < tr.take_profit:
                    exit_reason, exit_price = "TP", tr.take_profit
                    break

        if exit_reason and exit_price is not None:
            gross_pnl = sign * (exit_price - tr.entry_price) * tr.size
            exit_fee = tr.notional_usd * (FEE_MAKER_TP if exit_reason == "TP" else FEE_TAKER_SLIP)
            total_fee = float(tr.fee_usd or 0.0) + exit_fee
            net_pnl = gross_pnl + float(tr.funding_paid_usd or 0.0) - total_fee
            tr.exit_price = round(exit_price, 4)
            tr.fee_usd = round(total_fee, 4)
            tr.pnl_usd = round(net_pnl, 2)
            tr.pnl_r = round(net_pnl / max(0.01, tr.risk_usd), 2)
            tr.exit_reason = exit_reason
            tr.status = "CLOSED"
            tr.exit_time = datetime.now(timezone.utc)
            settings.paper_balance_usd = round(max(1.0, float(settings.paper_balance_usd) + net_pnl), 2)
            db.commit()

            emoji = "🎯" if exit_reason == "TP" else "🛑"
            self.log(
                f"[📝 PAPER] ĐÓNG LỆNH #{tr.id} {tr.side} ({exit_reason}) @ {exit_price:.4f} | "
                f"PnL={net_pnl:+.2f}$ ({tr.pnl_r:+.2f}R) | Ví Paper=${settings.paper_balance_usd:,.2f}"
            )
            await send_telegram_message(
                f"{emoji} <b>[PAPER — LINK 30m] CHỐT {exit_reason} (#{tr.id} {tr.side})</b>\n"
                f"<b>Entry → Exit:</b> {tr.entry_price:.4f} → {exit_price:.4f}\n"
                f"<b>PnL ròng:</b> {net_pnl:+.2f}$ ({tr.pnl_r:+.2f}R)\n"
                f"<b>Ví Paper hiện tại:</b> ${settings.paper_balance_usd:,.2f}"
            )
        else:
            db.commit()

    async def _sync_live_trade(self, db, tr: LinkTrade):
        if not self.exchange.has_credentials:
            return
        pos = await self.exchange.get_link_position()
        ords = await self.exchange.get_link_open_orders()
        if not ords.get("ok"):
            # Skip state transition or auto-heal on transient API blip (never cancel orders or place duplicates on network lag!)
            return

        pos_side = "LONG" if tr.side == "LONG" else "SHORT"
        open_side_upper = "BUY" if tr.side == "LONG" else "SELL"
        close_side_upper = "SELL" if tr.side == "LONG" else "BUY"

        std_ords = [
            o for o in ords.get("standard", [])
            if o.get("positionSide", "BOTH") in (pos_side, "BOTH")
        ]
        algo_ords = [
            a for a in ords.get("algo", [])
            if a.get("positionSide", "BOTH") in (pos_side, "BOTH")
        ]
        entry_limit_orders = [
            o for o in std_ords
            if str(o.get("type", "")).upper() == "LIMIT"
            and str(o.get("side", "")).upper() == open_side_upper
        ]
        tp_limit_orders = [
            o for o in std_ords
            if str(o.get("type", "")).upper() == "LIMIT"
            and str(o.get("side", "")).upper() == close_side_upper
        ]
        is_entry_unfilled = len(entry_limit_orders) > 0

        # 1. Nếu chưa có vị thế mở (pos is None) nhưng vẫn còn lệnh chờ LIMIT mở vị thế:
        if pos is None and is_entry_unfilled:
            mark_p_wait = (await self.exchange.fetch_mark_price()) or 0.0
            inv_code, inv_detail = await self._check_unfilled_limit_invalidated(tr, mark_p_wait)
            if inv_code in ("SL", "TP"):
                self.log(
                    f"[🚀 LIVE] 🚫 Hủy lệnh chờ LIMIT #{tr.id} {tr.side} @ {tr.entry_price:.4f} vì chưa khớp mà {inv_detail} -> dọn sạch LIMIT & SL/TP!",
                    "WARNING",
                )
                await self.exchange.cancel_link_orders()
                tr.status = "CANCELED"
                tr.exit_reason = f"CANCEL_{inv_code}"
                tr.pnl_usd = 0.0
                tr.pnl_r = 0.0
                tr.exit_time = datetime.now(timezone.utc)
                db.commit()
                await send_telegram_message(
                    f"🚫 <b>{self._tag_prefix} [LIVE — LINK 30m] TỰ HỦY LỆNH CHỜ LIMIT (CHẠM VÙNG {inv_code})</b>\n"
                    f"<b>Side:</b> {tr.side} | <b>Giá chờ:</b> {tr.entry_price:.4f}\n"
                    f"<b>Lý do:</b> Lệnh Limit chưa khớp nhưng {inv_detail}.\n"
                    f"<i>Đã dọn sạch lệnh chờ Limit cùng SL/TP treo.</i>"
                )
            return  # Vẫn đang chờ khớp hợp lệ (hoặc vừa hủy xong)

        # 2. Nếu đang có vị thế mở trên sàn (pos is not None):
        if pos is not None:
            mark_p = float(pos.get("mark_price") or 0.0)
            # Nếu khớp 1 phần mà vẫn còn phần dư LIMIT mở vị thế và giá đã chạm vùng SL/TP -> chỉ hủy phần LIMIT dư
            if is_entry_unfilled:
                inv_code, inv_detail = await self._check_unfilled_limit_invalidated(tr, mark_p)
                if inv_code in ("SL", "TP"):
                    for lo in entry_limit_orders:
                        try:
                            await self.exchange.exchange.fapiPrivateDeleteOrder({
                                "symbol": "LINKUSDT",
                                "orderId": lo["orderId"],
                            })
                            self.log(f"[🚀 LIVE] 🚫 Đã hủy phần dư lệnh chờ LIMIT #{lo['orderId']} vì {inv_detail} (giữ nguyên vị thế & SL/TP).", "WARNING")
                        except Exception as e_cl:
                            self.log(f"[LIVE] Cảnh báo hủy phần dư LIMIT: {e_cl}", "WARNING")

            # Periodic audit (every 60s): auto-heal missing TAKE_PROFIT (Limit) / STOP_MARKET or promote Algo TP to direct LIMIT Maker
            now_ts = time.time()
            if now_ts - self._last_live_order_audit_ts >= 60.0:
                self._last_live_order_audit_ts = now_ts
                try:
                    has_tp = (
                        len(tp_limit_orders) > 0
                        or any(a.get("orderType") in ("TAKE_PROFIT", "TAKE_PROFIT_MARKET") for a in algo_ords)
                        or any(str(o.get("type", "")).upper() in ("TAKE_PROFIT", "TAKE_PROFIT_MARKET") for o in std_ords)
                    )
                    has_sl = (
                        any(a.get("orderType") == "STOP_MARKET" for a in algo_ords)
                        or any(str(o.get("type", "")).upper() == "STOP_MARKET" for o in std_ords)
                    )
                    if not has_tp and tr.take_profit and tr.take_profit > 0:
                        safe_tp = (
                            (tr.side == "LONG" and mark_p < tr.take_profit)
                            or (tr.side == "SHORT" and mark_p > tr.take_profit)
                        ) if mark_p > 0 else True
                        if safe_tp:
                            healed_tp = await self.exchange.place_conditional_order(
                                "TAKE_PROFIT", tr.side, pos["amount"], tr.take_profit
                            )
                            if healed_tp:
                                self.log(f"[🚀 LIVE] Tự động đặt bổ sung TAKE_PROFIT (LIMIT) bị thiếu tại {tr.take_profit:.4f} ({pos['amount']} LINK).", "WARNING")
                                await send_telegram_message(
                                    f"🔧 <b>{self._tag_prefix} [LIVE — LINK 30m] ĐÃ TỰ ĐẶT BÙ TP (LIMIT) BỊ THIẾU</b>\n"
                                    f"<b>Side:</b> {tr.side} | <b>TP (Limit):</b> {tr.take_profit:.4f} | <b>Size:</b> {pos['amount']} LINK"
                                )
                    elif (
                        len(tp_limit_orders) == 0
                        and not is_entry_unfilled
                        and mark_p > 0
                        and tr.take_profit
                        and tr.take_profit > 0
                        and abs(tr.take_profit - mark_p) / mark_p <= 0.08
                    ):
                        # Khi giá đã tiến vào vùng <= 8% cách TP (trong biên +-10% PERCENT_PRICE của Binance),
                        # nâng cấp Algo TP lên lệnh LIMIT Maker trực tiếp trên sổ lệnh để xếp hàng đầu & hưởng 100% phí Maker 0.02%!
                        safe_prom = (
                            (tr.side == "LONG" and mark_p < tr.take_profit)
                            or (tr.side == "SHORT" and mark_p > tr.take_profit)
                        )
                        if safe_prom:
                            direct_tp = await self.exchange.place_direct_tp_limit_order(
                                tr.side, pos["amount"], tr.take_profit
                            )
                            if direct_tp:
                                for ao in algo_ords:
                                    if ao.get("orderType") in ("TAKE_PROFIT", "TAKE_PROFIT_MARKET"):
                                        try:
                                            await self.exchange.exchange.fapiPrivateDeleteAlgoOrder({
                                                "symbol": "LINKUSDT",
                                                "algoId": ao["algoId"],
                                            })
                                        except Exception:
                                            pass
                                self.log(f"[🚀 LIVE] Đã nâng cấp TP lên lệnh LIMIT Maker trực tiếp trên sổ lệnh tại {tr.take_profit:.4f} ({pos['amount']} LINK).")

                    if not has_sl and tr.stop_loss and tr.stop_loss > 0:
                        safe_sl = (
                            (tr.side == "LONG" and mark_p > tr.stop_loss)
                            or (tr.side == "SHORT" and mark_p < tr.stop_loss)
                        ) if mark_p > 0 else True
                        if safe_sl:
                            healed_sl = await self.exchange.place_conditional_order(
                                "STOP_MARKET", tr.side, pos["amount"], tr.stop_loss
                            )
                            if healed_sl:
                                self.log(f"[🚀 LIVE] Tự động khôi phục STOP_MARKET SL bị thiếu tại {tr.stop_loss:.4f} ({pos['amount']} LINK).", "WARNING")
                                await send_telegram_message(
                                    f"🛡️ <b>{self._tag_prefix} [LIVE — LINK 30m] ĐÃ TỰ KHÔI PHỤC SL BỊ THIẾU</b>\n"
                                    f"<b>Side:</b> {tr.side} | <b>SL:</b> {tr.stop_loss:.4f} | <b>Size:</b> {pos['amount']} LINK"
                                )
                            else:
                                self.log(f"[🚀 LIVE] 🚨 WATCHDOG KHÔNG THỂ khôi phục STOP_MARKET SL tại {tr.stop_loss:.4f}!", "ERROR")
                                await send_telegram_message(
                                    f"🚨 <b>{self._tag_prefix} [LIVE — LINK 30m] LỖI WATCHDOG: KHÔNG VÁ ĐƯỢC SL!</b>\n"
                                    f"<b>Side:</b> {tr.side} | <b>SL mục tiêu:</b> {tr.stop_loss:.4f} | <b>Mark:</b> {mark_p:.4f}\n"
                                    f"<i>Vui lòng kiểm tra Binance ngay!</i>"
                                )
                        else:
                            # Kiểm tra kép (1.0s) đảm bảo xác suất cắt nhầm = 0% trước khi đóng khẩn MARKET
                            await asyncio.sleep(1.0)
                            ords2 = await self.exchange.get_link_open_orders()
                            pos2 = None
                            try:
                                pos2 = await self.exchange.get_link_position(allow_reset=False)
                            except Exception:
                                pos2 = None
                            still_no_sl = False
                            mark2 = mark_p
                            if ords2.get("ok") and pos2 is not None and pos2.get("side") == tr.side:
                                mark2 = float(pos2.get("mark_price") or mark_p)
                                std2 = [o for o in ords2.get("standard", []) if o.get("positionSide", "BOTH") in (pos_side, "BOTH")]
                                alg2 = [a for a in ords2.get("algo", []) if a.get("positionSide", "BOTH") in (pos_side, "BOTH")]
                                has_sl2 = (
                                    any(a.get("orderType") == "STOP_MARKET" for a in alg2)
                                    or any(str(o.get("type", "")).upper() == "STOP_MARKET" for o in std2)
                                )
                                still_breached = (
                                    (tr.side == "LONG" and mark2 > 0 and mark2 <= tr.stop_loss)
                                    or (tr.side == "SHORT" and mark2 > 0 and mark2 >= tr.stop_loss)
                                )
                                still_no_sl = (not has_sl2) and still_breached

                            if still_no_sl:
                                _, em_note = await self.exchange.emergency_close_link()
                                self.log(
                                    f"[🚀 LIVE] 🚨 WATCHDOG KHẨN: Xác nhận kép mất SL & Mark ({mark2:.4f}) đã xuyên SL ({tr.stop_loss:.4f}) -> {em_note}",
                                    "ERROR",
                                )
                                await send_telegram_message(
                                    f"🚨 <b>{self._tag_prefix} [WATCHDOG ĐÓNG KHẨN — LINK 30m] MẤT SL & GIÁ ĐÃ XUYÊN SL!</b>\n"
                                    f"<b>Side:</b> {tr.side} | <b>Mark:</b> {mark2:.4f} | <b>SL DB:</b> {tr.stop_loss:.4f}\n"
                                    f"<b>Hành động:</b> {em_note}"
                                )
                                return
                            else:
                                self.log(
                                    f"[🚀 LIVE] ⚠️ WATCHDOG kiểm tra kép thấy SL đã có hoặc giá chưa xuyên mốc SL ({tr.stop_loss:.4f}) -> không đóng khẩn.",
                                    "WARNING",
                                )
                except Exception as e_heal:
                    self.log(f"[LIVE] Cảnh báo khi kiểm tra đồng bộ SL/TP: {e_heal}", "WARNING")
            return  # Still open on Binance

        # 3. Vị thế = 0 và không còn lệnh LIMIT chờ mở -> Đã khớp & đóng trên Binance (hoặc lệnh chờ bị hủy tay)
        await self.exchange.cancel_link_orders()
        entry_ms = int(tr.entry_time.replace(tzinfo=timezone.utc).timestamp() * 1000)

        # Wait 2s for Binance userTrades/income indexing; retry once if still empty
        await asyncio.sleep(2.0)
        summary = await self.exchange.fetch_closed_trade_summary(entry_ms, tr.side)
        if not summary["has_fills"]:
            await asyncio.sleep(2.0)
            summary = await self.exchange.fetch_closed_trade_summary(entry_ms, tr.side)

        if not summary["has_fills"]:
            # Lệnh LIMIT chờ khớp đã bị hủy trước khi khớp bất kỳ phần nào
            tr.status = "CANCELED"
            tr.exit_reason = "CANCELED"
            tr.pnl_usd = 0.0
            tr.pnl_r = 0.0
            tr.exit_time = datetime.now(timezone.utc)
            db.commit()
            self.log(f"[🚀 LIVE] LỆNH CHỜ LIMIT #{tr.id} {tr.side} ĐÃ HỦY (0 khớp) — Đã tự dọn sạch lệnh SL/TP đi kèm.")
            return

        net_pnl = float(summary["net_pnl"])
        exit_px = summary["exit_price"] or (await self.exchange.fetch_mark_price()) or tr.entry_price
        tr.exit_price = round(float(exit_px), 4)
        tr.fee_usd = round(abs(float(summary["commission"])), 4)
        tr.funding_paid_usd = round(float(summary["funding_fee"]), 4)
        tr.pnl_usd = round(net_pnl, 2)
        tr.pnl_r = round(net_pnl / max(0.01, tr.risk_usd), 2)
        tr.exit_reason = "TP" if net_pnl > 0 else "SL"
        tr.status = "CLOSED"
        tr.exit_time = datetime.now(timezone.utc)
        db.commit()

        emoji = "🎯" if net_pnl > 0 else "🛑"
        self.log(
            f"[🚀 LIVE] LỆNH #{tr.id} {tr.side} ĐÃ ĐÓNG TRÊN BINANCE ({tr.exit_reason}) @ {tr.exit_price:.4f} | "
            f"Đã tự dọn lệnh dư LINKUSDT | PnL ròng={net_pnl:+.2f}$ ({tr.pnl_r:+.2f}R, phí=${tr.fee_usd:.2f}, fund={tr.funding_paid_usd:+.2f}$)"
        )
        await send_telegram_message(
            f"{emoji} <b>{self._tag_prefix} [LIVE — LINK 30m] ĐÃ ĐÓNG LỆNH #{tr.id} ({tr.side} • {tr.exit_reason})</b>\n"
            f"<b>Entry → Exit:</b> {tr.entry_price:.4f} → {tr.exit_price:.4f}\n"
            f"<b>PnL ròng Binance:</b> {net_pnl:+.2f}$ ({tr.pnl_r:+.2f}R)\n"
            f"<i>Đã tự động hủy lệnh TP/SL còn dư của riêng LINKUSDT.</i>"
        )

    async def manual_close_all(self) -> Dict:
        """Close open LINK position (PAPER or LIVE) cleanly without touching any other coin or account."""
        async with self._trade_lock:
            db = SessionLocal()
            try:
                s = get_or_create_settings(db)
                open_trades = db.query(LinkTrade).filter(
                    LinkTrade.account_id == self.account_id,
                    LinkTrade.status == "OPEN",
                ).all()
                mark = await self.exchange.fetch_mark_price()

                if s.execution_mode == "LIVE" and self.exchange.has_credentials:
                    close_px = await self.exchange.close_link_position()
                    if close_px:
                        mark = close_px
                    if open_trades:
                        await asyncio.sleep(2.0)

                closed_cnt = 0
                for tr in open_trades:
                    if tr.mode == "LIVE" and self.exchange.has_credentials:
                        entry_ms = int(tr.entry_time.replace(tzinfo=timezone.utc).timestamp() * 1000)
                        summary = await self.exchange.fetch_closed_trade_summary(entry_ms, tr.side)
                        if not summary["has_fills"]:
                            await asyncio.sleep(2.0)
                            summary = await self.exchange.fetch_closed_trade_summary(entry_ms, tr.side)
                        exit_px = summary["exit_price"] or mark or tr.entry_price
                        net = float(summary["net_pnl"])
                        tr.exit_price = round(float(exit_px), 4)
                        tr.fee_usd = round(abs(float(summary["commission"])), 4)
                        tr.funding_paid_usd = round(float(summary["funding_fee"]), 4)
                        tr.pnl_usd = round(net, 2)
                        tr.pnl_r = round(net / max(0.01, tr.risk_usd), 2)
                    else:
                        exit_px = mark or tr.entry_price
                        sign = 1.0 if tr.side == "LONG" else -1.0
                        gross = sign * (exit_px - tr.entry_price) * tr.size
                        exit_fee = tr.notional_usd * FEE_TAKER_SLIP
                        total_fee = float(tr.fee_usd or 0.0) + exit_fee
                        net = gross + float(tr.funding_paid_usd or 0.0) - total_fee
                        tr.exit_price = round(exit_px, 4)
                        tr.fee_usd = round(total_fee, 4)
                        tr.pnl_usd = round(net, 2)
                        tr.pnl_r = round(net / max(0.01, tr.risk_usd), 2)
                        s.paper_balance_usd = round(max(1.0, float(s.paper_balance_usd) + net), 2)

                    tr.exit_reason = "MANUAL"
                    tr.status = "CLOSED"
                    tr.exit_time = datetime.now(timezone.utc)
                    closed_cnt += 1
                db.commit()
                self.log(f"Đóng thủ công {closed_cnt} lệnh LINK/USDT ({s.execution_mode}).")
                return {"status": "ok", "closed": closed_cnt, "message": f"Đã đóng {closed_cnt} lệnh LINK/USDT!"}
            finally:
                db.close()
