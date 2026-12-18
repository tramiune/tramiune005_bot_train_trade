import asyncio
import math
import os
import time as _time_mod
import pandas as pd
from datetime import datetime, timezone
from engine.exchange import BinanceFutures
from engine.strategies.btc_rr2 import check_btc_signal
from engine.strategies.sol_god_mode import check_sol_signal
from engine.strategies.doge_rr25 import check_doge_signal
from engine.strategies.xrp_pure_robust import check_xrp_signal
from engine.strategies.doge_3m_degen import check_doge_degen_signal, get_all_doge_degen_signals
from engine.indicators import calculate_atr
from sqlalchemy import text
from sqlalchemy.orm import Session
from database import SessionLocal
from models import Trade, BotConfig, SystemLog, Settings, VirtualWallet
from engine.telegram import send_telegram_message

MIN_SAFE_RISK_PCT = 0.5
MAX_SAFE_RISK_PCT = 25.0
# Lệnh chờ LIMIT (cả XRP & SOL) KHÔNG hủy theo thời gian — chỉ tự hủy khi giá đã chạm vùng SL hoặc TP mà lệnh vẫn chưa khớp
MIN_NOTIONAL_USD = 5.5   # Binance XRPUSDT & SOLUSDT MIN_NOTIONAL = $5 (+buffer)


def ensure_webapp_schema_migrations(db_engine):
    """Idempotent SQLite schema migration preserving all existing rows (including open SOL trade)."""
    with db_engine.begin() as conn:
        t_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(trades)")).fetchall()}
        if t_cols and "account_id" not in t_cols:
            conn.execute(text("ALTER TABLE trades ADD COLUMN account_id INTEGER DEFAULT 1"))
        s_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(settings)")).fetchall()}
        if s_cols and "account2_enabled" not in s_cols:
            conn.execute(text("ALTER TABLE settings ADD COLUMN account2_enabled BOOLEAN DEFAULT 1"))
        if s_cols and "account2_risk_pct" not in s_cols:
            conn.execute(text("ALTER TABLE settings ADD COLUMN account2_risk_pct REAL"))


def get_account_risk_pct(settings, account_id: int, fallback: float = 10.0) -> float:
    """Return configured risk_pct for Nick 1 (settings.risk_pct) or Nick 2 (account2_risk_pct if set, else risk_pct)."""
    if settings is not None:
        if account_id == 2:
            r2 = getattr(settings, "account2_risk_pct", None)
            if r2 is not None and float(r2) > 0:
                return float(r2)
        if settings.risk_pct is not None:
            return float(settings.risk_pct)
    return float(fallback)


class TradingEngine:
    def __init__(self, account_id: int = 1, account_label: str = "NICK 1", api_key: str = None, secret_key: str = None):
        self.account_id = account_id
        self.account_label = account_label
        self.exchange = BinanceFutures(api_key=api_key, secret_key=secret_key)
        self.is_running = False
        self.last_trade_time = {}
        self.last_evaluated_candle_ms = {}
        self._last_logged_candle_ms = {}
        self.last_sol_shield_check_ts = 0
        self._last_safety_audit_ts = 0.0
        self._last_orphan_alert_ts = 0.0
        self._trade_lock = asyncio.Lock()
        self.mirror_trader = None
        self._limit_gap_clean_cache = set()

    @property
    def _tag_prefix(self) -> str:
        return f"[{self.account_label}]"

    def _own_symbol(self) -> str:
        return "XRP/USDT" if os.getenv("BOT_MODE", "XRP") == "XRP" else "SOL/USDT"

    def log(self, message: str, level="INFO"):
        pref = f"{self._tag_prefix} " if self.account_id != 1 else ""
        print(f"[{datetime.now(timezone.utc).isoformat()}] {level}: {pref}{message}", flush=True)
        db = SessionLocal()
        try:
            db.add(SystemLog(level=level, message=f"{pref}{message}"))
            db.commit()
        except Exception:
            pass
        finally:
            db.close()
        
    async def get_active_configs(self):
        db = SessionLocal()
        configs = db.query(BotConfig).filter(BotConfig.is_active == True).all()
        db.close()
        return configs
        

    async def execute_test_trade(self, entry_price: float = None, side: str = 'LONG'):
        import os
        bot_mode = os.getenv("BOT_MODE", "XRP")
        symbol = "XRP/USDT" if bot_mode == "XRP" else "SOL/USDT"
        strategy = bot_mode
        interval = "5m" if bot_mode == "XRP" else "4h"
        
        # 1. Fetch real market candle data
        data = await self.exchange.fetch_ohlcv(symbol, interval, 250)
        if not data or len(data) < 2:
            return {"status": "error", "message": f"Không thể lấy dữ liệu nến {symbol} từ sàn"}
            
        df = pd.DataFrame(data, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
        
        # 2. Determine entry price: if None or <= 0, use current live market price
        user_custom_limit = bool(entry_price and entry_price > 0)
        if not user_custom_limit:
            ticker = await self.exchange.exchange.fetch_ticker(symbol)
            entry_price = float(ticker['last'])
            
        # Ensure df["close"].iloc[-2] is the exact entry price
        df.iloc[-2, df.columns.get_loc('close')] = entry_price
        
        # 3. Read configured risk from DB
        db = SessionLocal()
        settings = db.query(Settings).first()
        db.close()
        configured_risk = float(settings.risk_pct) if settings and settings.risk_pct is not None else 10.0
        
        self.log(f"[{symbol}] Kích hoạt lệnh TEST THỦ CÔNG {side} tại giá {entry_price} (Risk: {configured_risk}%)...")
        
        # 4. Execute through the EXACT SAME pipeline as live signal
        await self.execute_trade(
            symbol=symbol,
            strategy=strategy,
            risk_pct=configured_risk,
            df=df,
            target_rr=1.0,
            side=side,
            tag=" (🧪 Test Khởi Chạy Thủ Công)",
            order_type=("limit" if user_custom_limit else None),
        )
        return {"status": "ok", "message": f"Đã bắn lệnh test {side} {symbol} tại giá {entry_price:.4f} lên Binance & Telegram!"}

    async def execute_trade(self, symbol: str, strategy: str, risk_pct: float, df: pd.DataFrame, target_rr: float, side: str = 'LONG', tag: str = "", entry_time=None, skip_pre_close: bool = False, pre_close_reason: str = "Đóng vị thế cũ trước khi vào lệnh mới", order_type: str = None):
        async with self._trade_lock:
            await self._execute_trade_locked(
                symbol=symbol,
                strategy=strategy,
                risk_pct=risk_pct,
                df=df,
                target_rr=target_rr,
                side=side,
                tag=tag,
                entry_time=entry_time,
                skip_pre_close=skip_pre_close,
                pre_close_reason=pre_close_reason,
                order_type=order_type,
            )

    async def _execute_trade_locked(self, symbol: str, strategy: str, risk_pct: float, df: pd.DataFrame, target_rr: float, side: str = 'LONG', tag: str = "", entry_time=None, skip_pre_close: bool = False, pre_close_reason: str = "Đóng vị thế cũ trước khi vào lệnh mới", order_type: str = None):
        entry_price = float(df["close"].iloc[-2])

        tp2_price = 0.0
        raw_st_sl = 0.0
        if strategy == "XRP":
            if side == 'LONG':
                sl_price = entry_price * (1 - 0.0055)
                tp_price = entry_price * (1 + 0.175)
                tp2_price = entry_price * (1 + 0.335)
            else:
                sl_price = entry_price * (1 + 0.0055)
                tp_price = entry_price * (1 - 0.175)
                tp2_price = entry_price * (1 - 0.335)
            risk_per_coin = abs(entry_price - sl_price)
        elif strategy == "SOL":
            from engine.strategies.sol_supertrend import get_sol_sl_prices
            lb, ub = get_sol_sl_prices(df)
            raw_st_sl = float(lb if side == 'LONG' else ub)
            if raw_st_sl <= 0:
                self.log(f"[{symbol}] Invalid raw Supertrend SL: {raw_st_sl}", "ERROR")
                return
            # Sizing 1R giữ nguyên theo đường Supertrend gốc (khớp 100% backtest & quản trị rủi ro Gói B),
            # kèm sàn an toàn tối thiểu 3.0% (min lịch sử 4.25 năm là 5.47%) để chống phình size nếu nến đóng sát ST
            raw_st_dist = abs(entry_price - raw_st_sl)
            min_sol_sl_dist = entry_price * 0.03
            if raw_st_dist < min_sol_sl_dist:
                self.log(
                    f"[{symbol}] 🛡️ Khoảng cách SL Supertrend ({raw_st_dist / max(1e-9, entry_price) * 100:.2f}%) < sàn an toàn 3.0% -> khóa sàn tính size về 3.0%.",
                    "WARNING",
                )
                risk_per_coin = min_sol_sl_dist
            else:
                risk_per_coin = raw_st_dist
            # SL cứng STOP_MARKET đặt sẵn ở lớp khiên phòng hộ sập VPS (+15% ngoài đường Supertrend)
            # để râu nến 4H nhúng chạm Supertrend rồi rút chân KHÔNG bao giờ cắt lỗ oan!
            SOL_SHIELD_BUFFER_PCT = 15.0
            if side == 'LONG':
                sl_price = raw_st_sl * (1.0 - SOL_SHIELD_BUFFER_PCT / 100.0)
                tp_price = 0.0 # SOL exits dynamically when trend flips
            else:
                sl_price = raw_st_sl * (1.0 + SOL_SHIELD_BUFFER_PCT / 100.0)
                tp_price = 0.0
        else:
            return
        # Fetch user-configured risk_pct and Virtual Wallet allocation
        db = SessionLocal()
        settings = db.query(Settings).first()
        v_wallet = db.query(VirtualWallet).filter_by(strategy=strategy).first()
        alloc_pct = v_wallet.allocation_pct if v_wallet else 50.0
        db.close()

        if settings is not None:
            current_risk_pct = get_account_risk_pct(
                settings,
                self.account_id,
                fallback=float(risk_pct) if risk_pct is not None else 10.0,
            )
        elif risk_pct is not None:
            current_risk_pct = float(risk_pct)
        else:
            current_risk_pct = 10.0

        # Hard Risk Cap: chặn tuyệt đối lỗi nhập nhầm risk quá lớn làm cháy tài khoản
        clamped_risk = max(MIN_SAFE_RISK_PCT, min(MAX_SAFE_RISK_PCT, current_risk_pct))
        if abs(clamped_risk - current_risk_pct) > 1e-6:
            self.log(
                f"[{symbol}] 🛡️ Risk cấu hình ({current_risk_pct}%) vượt giới hạn an toàn [{MIN_SAFE_RISK_PCT}%..{MAX_SAFE_RISK_PCT}%] -> tự động khóa về {clamped_risk}%!",
                "WARNING",
            )
            current_risk_pct = clamped_risk

        if risk_per_coin <= 0:
            self.log(f"[{symbol}] Invalid risk per coin: {risk_per_coin}", "ERROR")
            return

        has_keys = bool(self.exchange.api_key and self.exchange.secret_key)

        # KHÓA CHỐNG CHỒNG LỆNH 3 LỚP (DB + Vị thế thật Binance + Lệnh LIMIT chờ trên Binance)
        if strategy == "XRP" and not tag:
            db_dup = SessionLocal()
            try:
                open_db = db_dup.query(Trade).filter(
                    Trade.account_id == self.account_id,
                    Trade.symbol == symbol,
                    Trade.status == "OPEN",
                ).first()
            finally:
                db_dup.close()
            if open_db:
                self.log(f"[{symbol}] 🛡️ Chặn chồng lệnh (Lớp DB): đang có lệnh {open_db.side} #{open_db.id} OPEN.", "WARNING")
                return
            if has_keys:
                live_pos = await self.exchange.get_symbol_position(symbol)
                if live_pos is not None:
                    self.log(f"[{symbol}] 🛡️ Chặn chồng lệnh (Lớp Sàn): Binance đang có vị thế {live_pos['side']} ({live_pos['amount']}) mở!", "WARNING")
                    return
                live_ords = await self.exchange.get_symbol_open_orders(symbol)
                if not live_ords.get('ok'):
                    self.log(f"[{symbol}] ⚠️ Lần 1 không đọc được lệnh chờ Binance -> thử lại sau 0.5s...", "WARNING")
                    await asyncio.sleep(0.5)
                    live_ords = await self.exchange.get_symbol_open_orders(symbol)
                if not live_ords.get('ok'):
                    self.log(f"[{symbol}] ⚠️ Không đọc được danh sách lệnh chờ Binance sau 2 lần thử -> hủy mở lệnh mới để chống chồng lệnh!", "WARNING")
                    return
                has_resting_limit = any(o.get('type') == 'LIMIT' for o in live_ords.get('standard', []))
                if has_resting_limit:
                    self.log(f"[{symbol}] 🛡️ Chặn chồng lệnh (Lớp Lệnh Chờ): đang có lệnh LIMIT XRP chờ khớp trên sàn!", "WARNING")
                    return

        if has_keys and not skip_pre_close:
            # Đóng sạch vị thế và lệnh cũ của riêng cặp này, đồng thời chốt sổ DB trước khi mở lệnh mới
            await self.exchange.close_position(symbol)
            await self._finalize_closed_trades_in_db(symbol, reason_note=pre_close_reason)

        # Xác nhận thực tế trên sàn đã sạch vị thế (đặc biệt khi SOL đảo chiều) trước khi mở mới
        if has_keys:
            rem_pos = await self.exchange.get_symbol_position(symbol)
            if rem_pos is not None:
                self.log(f"[{symbol}] ⚠️ Phát hiện vị thế cũ {rem_pos['side']} ({rem_pos['amount']}) vẫn còn trên sàn -> thử đóng lại 1 lần nữa...", "WARNING")
                await self.exchange.close_position(symbol)
                await asyncio.sleep(0.6)
                rem_pos = await self.exchange.get_symbol_position(symbol)
                if rem_pos is not None:
                    msg_abort = (
                        f"🚨 <b>{self._tag_prefix} [{symbol}] DỪNG MỞ LỆNH MỚI ĐỂ CHỐNG CHỒNG LỆNH!</b>\n"
                        f"Không đóng sạch được vị thế cũ {rem_pos['side']} ({rem_pos['amount']}). Kiểm tra Binance ngay!"
                    )
                    self.log(f"[{symbol}] DỪNG mở lệnh {side} vì vị thế cũ vẫn còn trên sàn!", "ERROR")
                    await send_telegram_message(msg_abort)
                    return

        total_balance, free_balance = 0.0, 0.0
        last_bal_err = None
        for bal_try in range(1, 3):
            try:
                total_balance, free_balance = await self.exchange.get_balance_details('USDT')
                last_bal_err = None
                if (not has_keys) or (total_balance > 0 and free_balance > 0):
                    break
                if bal_try < 2:
                    self.log(
                        f"[{symbol}] ⚠️ Đọc số dư lần {bal_try} ra total=${total_balance:.2f}/free=${free_balance:.2f} -> thử lại sau 0.5s...",
                        "WARNING",
                    )
                    await asyncio.sleep(0.5)
            except Exception as e_bal:
                last_bal_err = e_bal
                if bal_try < 2:
                    self.log(f"[{symbol}] ⚠️ Lỗi đọc số dư Binance lần {bal_try} ({e_bal}) -> thử lại sau 0.5s...", "WARNING")
                    await asyncio.sleep(0.5)
        if last_bal_err is not None:
            self.log(f"[{symbol}] ❌ Không đọc được số dư USDT sau 2 lần thử ({last_bal_err}) -> hủy mở lệnh {side}.", "ERROR")
            await send_telegram_message(
                f"⚠️ <b>{self._tag_prefix} [{strategy}] LỖI ĐỌC SỐ DƯ BINANCE — BỎ QUA LỆNH {side} {symbol}</b>\n"
                f"Không đọc được số dư USDT sau 2 lần thử: <code>{last_bal_err}</code>"
            )
            return
        virtual_balance = max(0.0, total_balance * (alloc_pct / 100.0))
        risk_amount = virtual_balance * (current_risk_pct / 100.0)

        position_size = risk_amount / risk_per_coin
        desired_notional = position_size * entry_price
        notional_value = desired_notional

        if has_keys and notional_value < MIN_NOTIONAL_USD:
            self.log(
                f"[{symbol}] Bỏ qua lệnh {side}: Notional dự kiến ${notional_value:.2f} < mức tối thiểu sàn (${MIN_NOTIONAL_USD:.1f}) với vốn ${total_balance:.2f}.",
                "WARNING",
            )
            await send_telegram_message(
                f"ℹ️ <b>{self._tag_prefix} [{strategy}] BỎ QUA LỆNH {side} {symbol} (CHƯA ĐỦ VỐN TỐI THIỂU)</b>\n"
                f"Ví hiện tại: ${total_balance:.2f} → Notional ${notional_value:.2f} &lt; ${MIN_NOTIONAL_USD:.1f} (tối thiểu Binance)."
            )
            return

        # Lấy bảng phân tầng đòn bẩy (Leverage Brackets) trực tiếp từ Binance API
        brackets = await self.exchange.get_leverage_brackets(symbol)
        raw_own_usable = virtual_balance * 0.65
        if has_keys:
            # LIVE: luôn tôn trọng free_balance thực tế trên Binance (chừa 15% quỹ đệm) — tuyệt đối không dùng max() lấy tiền ảo!
            real_free_usable = max(0.0, float(free_balance or 0.0)) * 0.85
            own_usable_margin = min(raw_own_usable, real_free_usable)
            shared_usable_margin = real_free_usable
        else:
            own_usable_margin = raw_own_usable
            shared_usable_margin = raw_own_usable

        target_bracket = brackets[-1]
        for b in brackets:
            if b['floor'] <= desired_notional <= b['cap']:
                target_bracket = b
                break

        max_in_target = min(target_bracket['cap'], shared_usable_margin * target_bracket['max_lev'])
        if desired_notional <= max_in_target and shared_usable_margin > 0:
            min_lev_own = int(notional_value / max(1e-6, own_usable_margin)) + 1 if own_usable_margin > 0 else 9999
            if min_lev_own <= min(target_bracket['max_lev'], 75):
                required_leverage = max(1, min(min_lev_own, target_bracket['max_lev'], 75))
            else:
                min_lev_shared = int(notional_value / max(1e-6, shared_usable_margin)) + 1
                required_leverage = max(1, min(min_lev_shared, target_bracket['max_lev']))
        else:
            best_feasible = 0.0
            best_lev = target_bracket['max_lev']
            if shared_usable_margin > 0:
                for b in brackets:
                    cand = min(b['cap'], shared_usable_margin * b['max_lev'])
                    if cand >= b['floor'] and cand > best_feasible:
                        best_feasible = cand
                        best_lev = b['max_lev']
                if best_feasible <= 0:
                    best_feasible = shared_usable_margin * brackets[0]['max_lev']
                    best_lev = brackets[0]['max_lev']
            notional_value = min(desired_notional, best_feasible)
            position_size = notional_value / entry_price
            required_leverage = max(1, int(best_lev))
            self.log(
                f"[{symbol}] Tự động co khối lượng theo Tier Binance & Ký quỹ khả dụng thực tế: "
                f"Notional ${desired_notional:,.2f} -> ${notional_value:,.2f} (Leverage {required_leverage}x, Usable Margin ${shared_usable_margin:,.2f})"
            )

        if has_keys and notional_value < MIN_NOTIONAL_USD:
            self.log(
                f"[{symbol}] Bỏ qua lệnh {side}: Notional sau khi co theo Free Margin thực (${free_balance:.2f}) chỉ còn ${notional_value:.2f} < tối thiểu sàn (${MIN_NOTIONAL_USD:.1f}).",
                "WARNING",
            )
            await send_telegram_message(
                f"ℹ️ <b>{self._tag_prefix} [{strategy}] BỎ QUA LỆNH {side} {symbol} (KHÔNG ĐỦ FREE MARGIN THỰC TẾ)</b>\n"
                f"Free Margin: ${free_balance:.2f} → Notional tối đa ${notional_value:.2f} &lt; ${MIN_NOTIONAL_USD:.1f}."
            )
            return

        # Đồng bộ lại target_bracket theo notional_value sau khi co (tránh vượt trần Tier của size thực tế)
        for b in brackets:
            if b['floor'] <= notional_value <= b['cap']:
                target_bracket = b
                break
        max_tier_lev = max(1, int(target_bracket['max_lev']))
        required_leverage = max(1, min(int(required_leverage), max_tier_lev))

        margin_needed = notional_value / max(1, required_leverage)
        borrowed_margin = max(0.0, margin_needed - virtual_balance)
        sl_info_log = f"{sl_price:.4f} (Khiên ±15% ngoài ST {raw_st_sl:.4f})" if strategy == "SOL" else f"{sl_price}"
        self.log(
            f"[{symbol}] Signal detected! Executing {side}. Entry: {entry_price}, SL: {sl_info_log}, TP: {tp_price}, "
            f"Size: {position_size:.4f} | Notional: ${notional_value:,.2f} | Leverage: {required_leverage}x (Tier Max {max_tier_lev}x) | "
            f"Virtual Balance: ${virtual_balance:.2f} [{alloc_pct:.0f}%] | Free Margin: ${free_balance:.2f}"
            + (f" (Mượn tạm ${borrowed_margin:.2f} ký quỹ nhàn rỗi)" if borrowed_margin > 0 else "")
        )

        actual_leverage = required_leverage
        entry_order = None
        if self.exchange.api_key and self.exchange.secret_key:
            symbol_raw = symbol.replace('/', '')
            try:
                await self.exchange.exchange.set_margin_mode('CROSSED', symbol_raw)
            except Exception:
                pass

            # Fallback đòn bẩy CHỈ thử lại mức cần dùng (khi lag mạng) hoặc hạ dần xuống <= min(required_leverage, max_tier_lev)
            # Tuyệt đối KHÔNG nhảy ngược lên 75x/100x gây lỗi -2027!
            lev_candidates = [required_leverage]
            for lv in [75, 50, 40, 25, 20, 15, 10, 5, 3, 2, 1]:
                if lv < required_leverage and lv <= max_tier_lev and lv not in lev_candidates:
                    lev_candidates.append(lv)
            lev_set_ok = False
            for idx_lv, lv in enumerate(lev_candidates):
                attempts = 2 if idx_lv == 0 else 1
                for att in range(attempts):
                    try:
                        lev_res = await self.exchange.exchange.fapiPrivatePostLeverage({'symbol': symbol_raw, 'leverage': lv})
                        actual_leverage = int(lev_res.get('leverage', lv)) if isinstance(lev_res, dict) else lv
                        lev_set_ok = True
                        break
                    except Exception as e_lev:
                        if att + 1 < attempts:
                            await asyncio.sleep(0.3)
                            continue
                        self.log(f"[{symbol}] Thử đặt đòn bẩy {lv}x không thành công ({e_lev}), tự động hạ bậc...", "WARNING")
                if lev_set_ok:
                    break

            if notional_value > shared_usable_margin * actual_leverage:
                notional_value = shared_usable_margin * actual_leverage
                position_size = notional_value / entry_price
                self.log(f"[{symbol}] Đã đồng bộ lại Size={position_size:.4f} (Notional=${notional_value:,.2f}) khớp với đòn bẩy thực tế {actual_leverage}x.")
                if notional_value < MIN_NOTIONAL_USD:
                    self.log(f"[{symbol}] Bỏ qua lệnh {side}: Notional sau hạ đòn bẩy ({actual_leverage}x) chỉ còn ${notional_value:.2f} < ${MIN_NOTIONAL_USD:.1f}.", "WARNING")
                    return

            # Cả XRP & SOL đều dùng lệnh chờ LIMIT (chỉ hủy nếu chưa khớp mà giá đã tới vùng SL/TP)
            entry_order_type = (order_type or "limit").lower()
            entry_order = await self.exchange.execute_full_trade(symbol, 'buy' if side == 'LONG' else 'sell', position_size, entry_price, sl_price, tp_price, tp2_price=tp2_price, order_type=entry_order_type)
            if not entry_order:
                err_detail = getattr(self.exchange, "last_error", None) or "Không rõ nguyên nhân (kiểm tra ký quỹ / kết nối Binance API)"
                self.log(f"[{symbol}] Đặt lệnh thất bại trên Binance! Lý do: {err_detail}", "ERROR")
                fail_tp_line = (
                    f"<b>TP1 (50%):</b> {tp_price:.4f} (+17.5%)\n<b>TP2 (50%):</b> {tp2_price:.4f} (+33.5%)"
                    if tp2_price > 0 else f"<b>Take Profit:</b> {tp_price:.4f}"
                )
                fail_msg = (
                    f"⚠️ <b>{self._tag_prefix} CẢNH BÁO: ĐẶT LỆNH {strategy} THẤT BẠI TRÊN BINANCE!</b>{tag}\n\n"
                    f"<b>Pair:</b> {symbol}\n"
                    f"<b>Side:</b> {side}\n"
                    f"<b>Entry dự kiến:</b> {entry_price:.4f}\n"
                    f"<b>Stop Loss:</b> {sl_price:.4f}\n"
                    f"{fail_tp_line}\n"
                    f"<b>Volume (Notional):</b> ${notional_value:,.2f} ({actual_leverage}x)\n"
                    f"<b>Risk:</b> {current_risk_pct}%\n"
                    f"<b>❌ Lý do lỗi:</b> <code>{err_detail}</code>"
                )
                await send_telegram_message(fail_msg)
                return
        else:
            self.log(f"[{symbol}] API keys NOT found. PAPER TRADING mode.")

        tp_warn = ""
        if isinstance(entry_order, dict) and entry_order.get('_tp_placed') is False:
            tp_warn = f"\n⚠️ <b>Cảnh báo TP:</b> Chưa đặt được TP ({entry_order.get('_tp_error')}) — Watchdog 60s sẽ tự đặt bù!"
            self.log(f"[{symbol}] Cảnh báo chưa đặt được TP ({entry_order.get('_tp_error')}), SL đã an toàn; Watchdog sẽ tự đặt bù.", "WARNING")

        tp_line = (
            f"<b>TP1 (50%):</b> {tp_price:.4f} (+17.5%)\n<b>TP2 (50%):</b> {tp2_price:.4f} (+33.5%)"
            if tp2_price > 0 else f"<b>Take Profit:</b> {tp_price:.4f}"
        )
        saved_entry = float(entry_order.get('_fill_price') or entry_price) if isinstance(entry_order, dict) else entry_price
        used_order_type = (entry_order.get('_order_type') if isinstance(entry_order, dict) else None) or "limit"
        sl_msg_line = (
            f"<b>Stop Loss (Khiên ±15%):</b> {sl_price:.4f} <i>(Supertrend gốc: {raw_st_sl:.4f})</i>"
            if strategy == "SOL" else f"<b>Stop Loss:</b> {sl_price:.4f}"
        )
        message = (
            f"🚀 <b>{self._tag_prefix} {strategy} SIGNAL DETECTED</b>{tag}\n\n"
            f"<b>Pair:</b> {symbol}\n"
            f"<b>Side:</b> {side} ({used_order_type.upper()})\n"
            f"<b>Entry:</b> {saved_entry:.4f}\n"
            f"{sl_msg_line}\n"
            f"{tp_line}\n"
            f"<b>Volume (Notional):</b> ${notional_value:,.2f} ({actual_leverage}x)\n"
            f"<b>Risk:</b> {current_risk_pct}%{tp_warn}"
        )

        # Log to DB
        db = SessionLocal()
        now_local = datetime.now() # naive local time (VPS UTC+7)
        saved_size = float(entry_order.get('_formatted_amount') or position_size) if isinstance(entry_order, dict) else position_size
        saved_sl = float(entry_order.get('_formatted_sl') or sl_price) if isinstance(entry_order, dict) else sl_price
        saved_tp = float(entry_order.get('_formatted_tp') or tp_price) if isinstance(entry_order, dict) else tp_price
        trade = Trade(
            account_id=self.account_id,
            symbol=symbol,
            strategy=strategy,
            side=side,
            entry_price=saved_entry,
            stop_loss=saved_sl,
            take_profit=saved_tp,
            size=saved_size,
            status="OPEN",
            entry_time=entry_time or now_local
        )
        db.add(trade)
        db.commit()
        db.close()
        await send_telegram_message(message)
        
    async def sync_missed_trades(self):
        self.log("Syncing missed trades for DOGE_3M_DEGEN...")
        try:
            from kline_cache import KLINES_CACHE
            cache_key = "DOGEUSDT_3m"
            if cache_key not in KLINES_CACHE:
                return
                
            import pandas as pd
            df = pd.DataFrame(KLINES_CACHE[cache_key])
            df = df.rename(columns={'time': 'timestamp'})
            df['timestamp'] = df['timestamp'] * 1000
            
            from engine.backtester import backtest_doge_3m_degen
            missed_trades = backtest_doge_3m_degen(df)
            
            db = SessionLocal()
            last_trade = db.query(Trade).filter(Trade.strategy == "DOGE_3M_DEGEN").order_by(Trade.entry_time.desc()).first()
            last_trade_time = last_trade.entry_time.timestamp() if last_trade and last_trade.entry_time else 0
            
            if last_trade and last_trade.status == "OPEN":
                self.log("Auto-Sync skipped: A trade is currently OPEN.")
                db.close()
                return
                
            added = 0
            from datetime import datetime
            for t in missed_trades:
                if t['time'] <= last_trade_time:
                    continue
                    
                trade = Trade(
                    symbol="DOGE/USDT",
                    strategy="DOGE_3M_DEGEN",
                    side=t['side'],
                    entry_price=t['entry'],
                    stop_loss=t['sl'],
                    take_profit=t['tp'],
                    exit_price=t['exit_price'],
                    pnl=t['pnl'],
                    status="CLOSED",
                    entry_time=datetime.fromtimestamp(t['time']),
                    exit_time=datetime.fromtimestamp(t['exit_time'])
                )
                db.add(trade)
                added += 1
                
            if added > 0:
                db.commit()
                self.log(f"Auto-Sync complete! Recovered {added} missed closed trades.")
            else:
                self.log("Auto-Sync complete. No missed trades found.")
                
        except Exception as e:
            self.log(f"Auto-Sync error: {e}", "ERROR")
        finally:
            if db:
                db.close()
            
    async def recover_missed_signal(self):
        """If a DOGE_3M_DEGEN signal fired while the bot was down/crashed and it is still worth entering
        (see engine.recovery), enter it now through the exact same execute_trade used for live signals."""
        try:
            if not self.is_running:
                self.log("Signal recovery skipped: bot is STOPPED.")
                return

            from kline_cache import KLINES_CACHE
            data = KLINES_CACHE.get("DOGEUSDT_3m")
            if not data:
                return

            from engine.recovery import find_recoverable_signal
            df = pd.DataFrame(data).rename(columns={'time': 'timestamp'})
            df['timestamp'] = df['timestamp'] * 1000
            # The last cached row is the candle still forming -> never evaluate it
            closed = df.iloc[:-1].reset_index(drop=True)
            sig, reason = find_recoverable_signal(closed)
            if not sig:
                self.log(f"Signal recovery: nothing to enter ({reason}).")
                return

            from datetime import datetime
            signal_dt = datetime.fromtimestamp(sig['time_ms'] / 1000)
            db = SessionLocal()
            try:
                has_open = db.query(Trade).filter(Trade.strategy == "DOGE_3M_DEGEN", Trade.status == "OPEN").first()
                already = db.query(Trade).filter(Trade.strategy == "DOGE_3M_DEGEN", Trade.entry_time >= signal_dt).first()
            finally:
                db.close()
            if has_open or already:
                self.log("Signal recovery skipped: a trade is already open or was already taken for this signal.")
                return

            configs = await self.get_active_configs()
            conf = next((c for c in configs if c.strategy == "DOGE_3M_DEGEN"), None)
            if conf is None:
                return

            # df rows up to and including the candle AFTER the signal, so execute_trade's df["close"].iloc[-2]
            # is exactly the signal candle's close (same entry price as the live path would have used).
            trade_df = df.iloc[:sig['index'] + 2].copy()
            self.last_trade_time["DOGE_3M_DEGEN"] = trade_df["timestamp"].iloc[-2]
            self.log(f"Signal recovery: entering missed {sig['side']} signal ({sig['age_candles']} candles old, "
                     f"entry {sig['entry']}, price drift {sig['drift_pct']}%).")
            await self.execute_trade("DOGE/USDT", "DOGE_3M_DEGEN", conf.risk_per_trade_pct, trade_df, 1.0,
                                     side=sig['side'], tag=f" (♻️ khôi phục, tín hiệu cách {sig['age_candles'] * 3} phút)",
                                     entry_time=datetime.fromtimestamp(sig['time_ms'] / 1000 + 180))
        except Exception as e:
            self.log(f"Signal recovery error: {e}", "ERROR")

    async def start(self):
        self.is_running = True
        self.log("Trading Engine set to ACTIVE (Will execute new trades).")
        self.log("Engine is now waiting for WebSocket candle close events...")


    async def _cancel_orders_for_position_side(self, symbol_raw: str, position_side: str, open_orders_cache=None):
        """Chỉ hủy đúng lệnh thường và Algo order thuộc positionSide đã đóng, tuyệt đối không xóa nhầm lệnh chiều ngược lại."""
        try:
            normal_orders = open_orders_cache
            if normal_orders is None:
                all_open = await self.exchange.exchange.fapiPrivateGetOpenOrders({'symbol': symbol_raw})
                normal_orders = [
                    o for o in (all_open or [])
                    if o.get('symbol') == symbol_raw and o.get('positionSide', 'BOTH') in (position_side, 'BOTH')
                ]
            for o in (normal_orders or []):
                if o.get('positionSide', 'BOTH') in (position_side, 'BOTH') and o.get('orderId') is not None:
                    try:
                        await self.exchange.exchange.fapiPrivateDeleteOrder({
                            'symbol': symbol_raw,
                            'orderId': o['orderId']
                        })
                    except Exception:
                        pass
        except Exception:
            pass

        try:
            algo_orders = await self.exchange.exchange.fapiPrivateGetOpenAlgoOrders({'symbol': symbol_raw})
            for ao in (algo_orders or []):
                if ao.get('positionSide', 'BOTH') in (position_side, 'BOTH') and ao.get('algoId') is not None:
                    try:
                        await self.exchange.exchange.fapiPrivateDeleteAlgoOrder({
                            'symbol': symbol_raw,
                            'algoId': ao['algoId']
                        })
                    except Exception:
                        pass
        except Exception:
            pass

    async def _record_closed_trade_pnl(self, db, trade: Trade, reason_note: str = ""):
        """Fetch exact Binance PnL (including entry/exit fees & all 8h funding even for >7d trades) and close DB trade."""
        trade.status = "CLOSED"
        trade.exit_time = datetime.now()
        try:
            entry_ts_ms = int(trade.entry_time.timestamp() * 1000) if trade.entry_time else int(_time_mod.time() * 1000) - 60_000
            summary = {
                'has_fills': False, 'exit_price': None, 'realized_pnl': 0.0,
                'commission': 0.0, 'funding_fee': 0.0, 'net_pnl': 0.0, 'fill_count': 0,
            }
            if self.exchange.api_key and self.exchange.secret_key:
                await asyncio.sleep(2.0)
                summary = await self.exchange.fetch_closed_trade_summary(trade.symbol, entry_ts_ms, trade.side)
                if not summary['has_fills']:
                    await asyncio.sleep(2.0)
                    summary = await self.exchange.fetch_closed_trade_summary(trade.symbol, entry_ts_ms, trade.side)

            if summary['exit_price']:
                trade.exit_price = round(float(summary['exit_price']), 5)
            trade.pnl = round(float(summary['net_pnl']), 4)

            v_wallet = db.query(VirtualWallet).filter_by(strategy=trade.strategy).first() if self.account_id == 1 else None
            if v_wallet:
                v_wallet.realized_pnl = round(v_wallet.realized_pnl + trade.pnl, 4)
            db.commit()

            note_suffix = f" ({reason_note})" if reason_note else ""
            self.log(
                f"[{trade.symbol}] Đã chốt sổ DB lệnh {trade.side}{note_suffix}: "
                f"Exit={trade.exit_price or 'N/A'} | PnL ròng={trade.pnl:+.4f} USDT "
                f"(Gross={summary['realized_pnl']:+.4f}, Phí={summary['commission']:+.4f}, Fund={summary['funding_fee']:+.4f})"
            )
            if summary['has_fills']:
                icon_close = "✅" if trade.pnl >= 0 else "❌"
                exit_p_str = f"{trade.exit_price:.4f}" if trade.exit_price else "N/A"
                reason_line = f"<b>Lý do:</b> {reason_note}\n" if reason_note else ""
                wallet_line = f"\n<b>Tổng PnL Ví {trade.strategy}:</b> {v_wallet.realized_pnl:+.4f} USDT" if v_wallet else ""
                close_msg = (
                    f"{icon_close} <b>{self._tag_prefix} ĐÃ ĐÓNG LỆNH {trade.symbol} ({trade.side})</b>\n\n"
                    f"{reason_line}"
                    f"<b>Entry:</b> {trade.entry_price:.4f}\n"
                    f"<b>Exit TB:</b> {exit_p_str}\n"
                    f"<b>PnL thực tế (phí+funding):</b> {trade.pnl:+.4f} USDT "
                    f"(<i>phí {summary['commission']:+.2f}$, fund {summary['funding_fee']:+.2f}$</i>)"
                    f"{wallet_line}"
                )
                await send_telegram_message(close_msg)
        except Exception as e_fin:
            db.commit()
            self.log(f"[{trade.symbol}] Lỗi tính PnL khi chốt sổ lệnh: {e_fin}", "ERROR")

    async def _finalize_closed_trades_in_db(self, symbol: str, reason_note: str = "") -> int:
        """Chốt sổ toàn bộ dòng Trade đang OPEN của symbol (đúng account_id) sau khi đã đóng vị thế trên sàn."""
        db = SessionLocal()
        try:
            open_trades = db.query(Trade).filter(
                Trade.account_id == self.account_id,
                Trade.symbol == symbol,
                Trade.status == "OPEN",
            ).all()
            if not open_trades:
                return 0
            closed_count = 0
            for trade in open_trades:
                await self._record_closed_trade_pnl(db, trade, reason_note=reason_note)
                closed_count += 1
            return closed_count
        finally:
            db.close()

    async def _run_safety_watchdog(self, db, open_trades, positions, open_orders):
        """Tuần tra an toàn mỗi 60s strictly scoped to this bot's own symbol (XRP or SOL):
        1) Phát hiện vị thế mồ côi trên Binance không có trong DB -> cảnh báo Telegram khẩn.
        2) Dọn lệnh điều kiện (SL/TP) mồ côi khi đã phẳng vị thế & không có lệnh Limit chờ.
        3) Tự đặt bù STOP_MARKET (SL) hoặc TAKE_PROFIT_MARKET (TP cho XRP) nếu bị thiếu trên sàn
           (CHỈ tự đặt bù khi API get_symbol_open_orders trả ok=True để tuyệt đối không đặt trùng!).
        """
        if not (self.exchange.api_key and self.exchange.secret_key):
            return
        now_ts = _time_mod.time()
        if now_ts - self._last_safety_audit_ts < 60.0:
            return
        self._last_safety_audit_ts = now_ts

        own_symbol = self._own_symbol()
        own_raw = own_symbol.replace('/', '')
        ords = await self.exchange.get_symbol_open_orders(own_symbol)
        if not ords.get('ok'):
            return  # Tuyệt đối bỏ qua auto-heal nếu API đọc lệnh bị lỗi/lag (chống đặt trùng SL/TP!)

        std_ords = ords.get('standard', [])
        algo_ords = ords.get('algo', [])

        # Tìm tất cả vị thế thật đang mở của riêng own_symbol trên Binance
        live_sym_positions = [
            p for p in (positions or [])
            if p.get('symbol') == own_raw and abs(float(p.get('positionAmt') or 0.0)) > 0
        ]
        own_db_trades = [t for t in (open_trades or []) if t.symbol == own_symbol and t.status == "OPEN"]

        # 1. Phát hiện vị thế MỒ CÔI (có trên Binance nhưng không có trong DB!)
        if live_sym_positions and not own_db_trades:
            if now_ts - self._last_orphan_alert_ts >= 600.0:
                self._last_orphan_alert_ts = now_ts
                for lp in live_sym_positions:
                    amt = float(lp['positionAmt'])
                    side_str = 'LONG' if amt > 0 else 'SHORT'
                    pside = lp.get('positionSide', 'BOTH')
                    has_any_sl = any(
                        a.get('orderType') == 'STOP_MARKET' and a.get('positionSide', 'BOTH') in (pside, 'BOTH')
                        for a in algo_ords
                    ) or any(
                        o.get('type') == 'STOP_MARKET' and o.get('positionSide', 'BOTH') in (pside, 'BOTH')
                        for o in std_ords
                    )
                    sl_txt = "✅ Có SL trên sàn" if has_any_sl else "❌ KHÔNG CÓ SL TRÊN SÀN!"
                    msg = (
                        f"🚨 <b>{self._tag_prefix} CẢNH BÁO WATCHDOG: PHÁT HIỆN VỊ THẾ MỒ CÔI {own_symbol}!</b>\n"
                        f"<b>Vị thế sàn:</b> {side_str} {abs(amt)} @ {lp.get('entryPrice')} (Mark: {lp.get('markPrice')})\n"
                        f"<b>Trạng thái SL:</b> {sl_txt}\n"
                        f"<i>Vị thế này không có trong DB bot — hãy kiểm tra Binance ngay!</i>"
                    )
                    self.log(f"[{own_symbol}] WATCHDOG: Phát hiện vị thế mồ côi {side_str} {abs(amt)} ({sl_txt})", "ERROR")
                    await send_telegram_message(msg)
            return

        # 2. Khi PHẲNG hoàn toàn (0 vị thế sàn, 0 DB OPEN, 0 lệnh LIMIT chờ) nhưng còn sót lệnh điều kiện SL/TP -> tự dọn!
        if not live_sym_positions and not own_db_trades:
            has_limit = any(o.get('type') == 'LIMIT' for o in std_ords)
            orphan_cond = [
                a for a in algo_ords if a.get('orderType') in ('STOP_MARKET', 'TAKE_PROFIT_MARKET')
            ] + [
                o for o in std_ords if o.get('type') in ('STOP_MARKET', 'TAKE_PROFIT_MARKET')
            ]
            if not has_limit and orphan_cond:
                self.log(f"[{own_symbol}] 🧹 Watchdog phát hiện {len(orphan_cond)} lệnh SL/TP mồ côi khi đã phẳng vị thế -> tự dọn sạch!", "WARNING")
                for side_clean in ('LONG', 'SHORT'):
                    await self._cancel_orders_for_position_side(own_raw, side_clean)
            return

        # 3. Kiểm tra & tự đặt bù SL / TP bị thiếu cho vị thế đang mở hợp lệ
        for trade in own_db_trades:
            pos_side = 'LONG' if trade.side == 'LONG' else 'SHORT'
            pos = next(
                (p for p in live_sym_positions if p.get('positionSide', 'BOTH') in (pos_side, 'BOTH')),
                None,
            )
            if pos is None:
                continue  # Lệnh Limit chưa khớp hoặc vừa đóng (đã được nhánh chính xử lý)
            cur_amt = abs(float(pos['positionAmt']))
            mark_p = float(pos.get('markPrice') or 0.0)
            entry_p = float(pos.get('entryPrice') or trade.entry_price or 0.0)

            has_sl = any(
                a.get('orderType') == 'STOP_MARKET' and a.get('positionSide', 'BOTH') in (pos_side, 'BOTH')
                for a in algo_ords
            ) or any(
                o.get('type') == 'STOP_MARKET' and o.get('positionSide', 'BOTH') in (pos_side, 'BOTH')
                for o in std_ords
            )
            if not has_sl and trade.stop_loss and trade.stop_loss > 0:
                safe_sl = (
                    (trade.side == 'LONG' and mark_p > trade.stop_loss)
                    or (trade.side == 'SHORT' and mark_p < trade.stop_loss)
                ) if mark_p > 0 else True
                if safe_sl:
                    healed = await self.exchange.place_conditional_order(
                        own_symbol, 'STOP_MARKET', trade.side, cur_amt, trade.stop_loss
                    )
                    if healed:
                        self.log(f"[{own_symbol}] 🛡️ WATCHDOG đã tự khôi phục STOP_MARKET SL bị thiếu tại {trade.stop_loss} ({cur_amt}).", "WARNING")
                        await send_telegram_message(
                            f"🛡️ <b>{self._tag_prefix} [WATCHDOG — {own_symbol}] ĐÃ TỰ KHÔI PHỤC SL BỊ THIẾU!</b>\n"
                            f"<b>Side:</b> {trade.side} | <b>SL:</b> {trade.stop_loss} | <b>Size:</b> {cur_amt}"
                        )
                    else:
                        self.log(f"[{own_symbol}] 🚨 WATCHDOG KHÔNG THỂ khôi phục STOP_MARKET SL tại {trade.stop_loss}!", "ERROR")
                        await send_telegram_message(
                            f"🚨 <b>{self._tag_prefix} [WATCHDOG — {own_symbol}] LỖI KHÔNG VÁ ĐƯỢC SL!</b>\n"
                            f"<b>Side:</b> {trade.side} | <b>SL mục tiêu:</b> {trade.stop_loss} | <b>Mark:</b> {mark_p}\n"
                            f"<i>Vui lòng kiểm tra Binance ngay!</i>"
                        )
                else:
                    # KIỂM TRA KÉP (1.0s) để xác suất cắt nhầm = 0%: xác nhận lại cả openOrders+algoOrders ok=True,
                    # vẫn còn vị thế, vẫn KHÔNG có SL, và Mark mới nhất VẪN xuyên qua trade.stop_loss!
                    await asyncio.sleep(1.0)
                    ords2 = await self.exchange.get_symbol_open_orders(own_symbol)
                    pos2 = None
                    try:
                        pos2 = await self.exchange.get_symbol_position(own_symbol, allow_reset=False)
                    except Exception:
                        pos2 = None
                    still_no_sl = False
                    mark2 = mark_p
                    if ords2.get('ok') and pos2 is not None and pos2.get('side') == trade.side:
                        mark2 = float(pos2.get('mark_price') or mark_p)
                        has_sl2 = any(
                            a.get('orderType') == 'STOP_MARKET' and a.get('positionSide', 'BOTH') in (pos_side, 'BOTH')
                            for a in ords2.get('algo', [])
                        ) or any(
                            o.get('type') == 'STOP_MARKET' and o.get('positionSide', 'BOTH') in (pos_side, 'BOTH')
                            for o in ords2.get('standard', [])
                        )
                        still_breached = (
                            (trade.side == 'LONG' and mark2 > 0 and mark2 <= trade.stop_loss)
                            or (trade.side == 'SHORT' and mark2 > 0 and mark2 >= trade.stop_loss)
                        )
                        still_no_sl = (not has_sl2) and still_breached

                    if still_no_sl:
                        _, em_note = await self.exchange.emergency_close_symbol(own_symbol)
                        self.log(
                            f"[{own_symbol}] 🚨 WATCHDOG KHẨN: Xác nhận kép mất SL & Mark ({mark2}) đã xuyên SL ({trade.stop_loss}) -> {em_note}",
                            "ERROR",
                        )
                        await send_telegram_message(
                            f"🚨 <b>{self._tag_prefix} [WATCHDOG ĐÓNG KHẨN — {own_symbol}] MẤT SL & GIÁ ĐÃ XUYÊN SL!</b>\n"
                            f"<b>Side:</b> {trade.side} | <b>Mark:</b> {mark2} | <b>SL DB:</b> {trade.stop_loss}\n"
                            f"<b>Hành động:</b> {em_note}"
                        )
                        continue
                    else:
                        self.log(
                            f"[{own_symbol}] ⚠️ WATCHDOG kiểm tra kép thấy SL đã có hoặc giá chưa xuyên mốc SL ({trade.stop_loss}) -> không đóng khẩn.",
                            "WARNING",
                        )

            # Kiểm tra & tự đặt bù TP cho XRP (SOL không dùng TP cứng)
            if own_symbol == "XRP/USDT" and trade.take_profit and trade.take_profit > 0 and entry_p > 0:
                has_tp = any(
                    a.get('orderType') == 'TAKE_PROFIT_MARKET' and a.get('positionSide', 'BOTH') in (pos_side, 'BOTH')
                    for a in algo_ords
                ) or any(
                    o.get('type') == 'TAKE_PROFIT_MARKET' and o.get('positionSide', 'BOTH') in (pos_side, 'BOTH')
                    for o in std_ords
                )
                if not has_tp:
                    init_sz = float(trade.size or cur_amt)
                    tp1_px = entry_p * (1.175 if trade.side == 'LONG' else 0.825)
                    tp2_px = entry_p * (1.335 if trade.side == 'LONG' else 0.665)
                    expected_entry_side = 'BUY' if trade.side == 'LONG' else 'SELL'
                    has_entry_limit_wd = any(
                        o.get('type') == 'LIMIT'
                        and o.get('side') == expected_entry_side
                        and o.get('positionSide', 'BOTH') in (pos_side, 'BOTH')
                        for o in std_ords
                    )
                    cur_sl_wd = float(trade.stop_loss or 0.0)
                    is_stage2_sl_wd = (
                        (cur_sl_wd >= entry_p * 1.10)
                        if trade.side == 'LONG'
                        else (0 < cur_sl_wd <= entry_p * 0.90)
                    )
                    near_or_past_tp1_wd = (
                        (mark_p >= entry_p * 1.165)
                        if trade.side == 'LONG'
                        else (0 < mark_p <= entry_p * 0.835)
                    )
                    # Chỉ coi là đã chốt TP1 khi SL đã sang Nấc 2, hoặc (không còn lệnh LIMIT chờ + size <= 65% + giá đã chạm sát TP1 >= 16.5%)
                    tp1_already_done_wd = is_stage2_sl_wd or (
                        (not has_entry_limit_wd) and cur_amt <= init_sz * 0.65 and near_or_past_tp1_wd
                    )
                    healed_any = False
                    if not tp1_already_done_wd:
                        safe_tp1 = ((trade.side == 'LONG' and mark_p < tp1_px) or (trade.side == 'SHORT' and mark_p > tp1_px)) if mark_p > 0 else True
                        safe_tp2 = ((trade.side == 'LONG' and mark_p < tp2_px) or (trade.side == 'SHORT' and mark_p > tp2_px)) if mark_p > 0 else True
                        if safe_tp1 and safe_tp2:
                            await self.exchange.load_markets()
                            a1 = float(self.exchange.exchange.amount_to_precision(own_symbol, cur_amt * 0.5))
                            a2 = float(self.exchange.exchange.amount_to_precision(own_symbol, cur_amt - a1))
                            if a1 > 0 and a2 > 0:
                                r1 = await self.exchange.place_conditional_order(own_symbol, 'TAKE_PROFIT_MARKET', trade.side, a1, tp1_px)
                                r2 = await self.exchange.place_conditional_order(own_symbol, 'TAKE_PROFIT_MARKET', trade.side, a2, tp2_px)
                                healed_any = bool(r1 or r2)
                            else:
                                r1 = await self.exchange.place_conditional_order(own_symbol, 'TAKE_PROFIT_MARKET', trade.side, cur_amt, tp1_px)
                                healed_any = bool(r1)
                    else:
                        safe_tp2 = ((trade.side == 'LONG' and mark_p < tp2_px) or (trade.side == 'SHORT' and mark_p > tp2_px)) if mark_p > 0 else True
                        if safe_tp2:
                            await self.exchange.load_markets()
                            r2 = await self.exchange.place_conditional_order(own_symbol, 'TAKE_PROFIT_MARKET', trade.side, cur_amt, tp2_px)
                            healed_any = bool(r2)
                    if healed_any:
                        self.log(f"[{own_symbol}] 🔧 WATCHDOG đã tự đặt bù TAKE_PROFIT_MARKET bị thiếu cho vị thế {trade.side} ({cur_amt}).", "WARNING")
                        await send_telegram_message(
                            f"🔧 <b>{self._tag_prefix} [WATCHDOG — {own_symbol}] ĐÃ TỰ ĐẶT BÙ TP BỊ THIẾU!</b>\n"
                            f"<b>Side:</b> {trade.side} | <b>Size:</b> {cur_amt}"
                        )

    @staticmethod
    def _eval_limit_hit_price(side: str, sl: float, tp: float, hi: float, lo: float, label: str = "râu nến sau vào lệnh"):
        if side == "LONG":
            if sl > 0 and lo > 0 and lo <= sl:
                return "SL", f"{label} ({lo:.4f}) đã chạm vùng SL ({sl:.4f})"
            if tp > 0 and hi > 0 and hi >= tp:
                return "TP", f"{label} ({hi:.4f}) đã chạm vùng TP ({tp:.4f})"
        else:
            if sl > 0 and hi > 0 and hi >= sl:
                return "SL", f"{label} ({hi:.4f}) đã chạm vùng SL ({sl:.4f})"
            if tp > 0 and lo > 0 and lo <= tp:
                return "TP", f"{label} ({lo:.4f}) đã chạm vùng TP ({tp:.4f})"
        return None, ""

    async def _check_partial_minute_agg_trades(
        self,
        symbol_raw: str,
        side: str,
        sl: float,
        tp: float,
        entry_ts_ms: int,
        next_min_ms: int,
    ):
        """Kiểm tra chính xác từng tick (aggTrades) trong khoảng [entry_ts_ms, next_min_ms)
        của cây nến 1m đầu tiên để bắt râu chạm SL/TP sau khi đặt lệnh mà KHÔNG bắt nhầm râu trước khi đặt lệnh.
        Returns (reason_code, detail_str, complete).
        """
        max_pages = 10
        from_id = None
        for page in range(max_pages):
            if page == 0:
                params = {
                    'symbol': symbol_raw,
                    'startTime': entry_ts_ms,
                    'endTime': next_min_ms - 1,
                    'limit': 1000,
                }
            else:
                params = {
                    'symbol': symbol_raw,
                    'fromId': from_id,
                    'limit': 1000,
                }
            batch = await self.exchange.exchange.fapiPublicGetAggTrades(params)
            if not batch:
                return None, "", True
            reached_end = False
            for tr in batch:
                ts = int(tr.get('T') or 0)
                if ts < entry_ts_ms:
                    continue
                if ts >= next_min_ms:
                    reached_end = True
                    break
                px = float(tr.get('p') or 0.0)
                if px <= 0:
                    continue
                hit_code, hit_detail = self._eval_limit_hit_price(
                    side, sl, tp, px, px, label="giá khớp nến đầu sau vào lệnh"
                )
                if hit_code:
                    return hit_code, hit_detail, True
            if reached_end or len(batch) < 1000:
                return None, "", True
            last_id = int(batch[-1].get('a') or 0)
            if last_id <= 0:
                return None, "", False
            from_id = last_id + 1
        return None, "", False

    async def _check_unfilled_limit_invalidated(self, trade: Trade, mark_p: float, entry_limit_orders=None):
        """Kiểm tra lệnh chờ LIMIT chưa khớp đã bị vô hiệu hóa do giá chạm vùng SL hoặc TP hay chưa.
        Returns (reason_code, detail_str) -> reason_code in ('SL', 'TP') or (None, '').
        KHÔNG hủy theo thời gian!
        """
        sl = float(trade.stop_loss or 0.0)
        tp = float(trade.take_profit or 0.0)
        side = trade.side

        # 1) Kiểm tra trực tiếp giá Mark hiện tại (tức thời, 0 tốn API)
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

        # 2) Kiểm tra râu nến sau thời điểm đặt lệnh (bắt trường hợp giật râu chạm SL/TP giữa 2 nhịp 30s,
        #    bao gồm cả cây nến đầu tiên chứa thời điểm đặt lệnh mà không bắt nhầm biến động trước khi đặt Limit)
        if sl <= 0 and tp <= 0:
            return None, ""

        entry_ts_ms = 0
        for lo in (entry_limit_orders or []):
            try:
                t_ms = int(lo.get('time') or 0)
                if t_ms > 0 and (entry_ts_ms == 0 or t_ms < entry_ts_ms):
                    entry_ts_ms = t_ms
            except (TypeError, ValueError):
                pass
        if entry_ts_ms <= 0 and trade.entry_time:
            entry_ts_ms = int(trade.entry_time.timestamp() * 1000)
        if entry_ts_ms <= 0:
            return None, ""

        try:
            now_ms = int(_time_mod.time() * 1000)
            age_sec = max(0.0, (now_ms - entry_ts_ms) / 1000.0)
            if age_sec < 12 * 3600:
                tf, tf_ms = "1m", 60_000
                limit = min(1000, int(age_sec // 60) + 15)
            elif age_sec < 4 * 86400:
                tf, tf_ms = "5m", 300_000
                limit = min(1500, int(age_sec // 300) + 15)
            else:
                tf, tf_ms = "1h", 3_600_000
                limit = min(1500, int(age_sec // 3600) + 15)

            candles = await self.exchange.fetch_ohlcv(trade.symbol, tf, limit, fresh=True)
            next_main_ms = entry_ts_ms if (entry_ts_ms % tf_ms == 0) else ((entry_ts_ms // tf_ms) + 1) * tf_ms

            # 2a) Kiểm tra toàn bộ các cây nến hoàn chỉnh mở từ next_main_ms trở đi
            bars_after = [c for c in (candles or []) if int(c[0]) >= next_main_ms]
            if bars_after:
                hi = max(float(c[2]) for c in bars_after)
                lows = [float(c[3]) for c in bars_after if float(c[3]) > 0]
                lo = min(lows) if lows else 0.0
                hit_code, hit_detail = self._eval_limit_hit_price(side, sl, tp, hi, lo)
                if hit_code:
                    return hit_code, hit_detail

            # 2b) Vá kẽ hở cây nến đầu tiên [entry_ts_ms, next_main_ms) mà không gây hủy oan bởi râu trước entry_ts_ms
            if entry_ts_ms < next_main_ms:
                gap_cache = getattr(self, "_limit_gap_clean_cache", None)
                if gap_cache is None:
                    gap_cache = set()
                    self._limit_gap_clean_cache = gap_cache
                gap_cache_key = (trade.id, entry_ts_ms, sl, tp, next_main_ms)
                if gap_cache_key not in gap_cache:
                    cur_min_ms = (entry_ts_ms // 60_000) * 60_000
                    next_min_ms = cur_min_ms + 60_000
                    symbol_raw = trade.symbol.replace('/', '')

                    if tf == "1m":
                        gap_1m_bars = [c for c in (candles or []) if cur_min_ms <= int(c[0]) < next_main_ms]
                    else:
                        gap_1m_bars = await self.exchange.exchange.fapiPublicGetKlines({
                            'symbol': symbol_raw,
                            'interval': '1m',
                            'startTime': cur_min_ms,
                            'endTime': next_main_ms - 1,
                            'limit': 65,
                        }) or []

                    # Các cây nến 1m hoàn chỉnh mở sau phút đặt lệnh (next_min_ms .. next_main_ms - 1)
                    full_gap_1m = [c for c in gap_1m_bars if next_min_ms <= int(c[0]) < next_main_ms]
                    if full_gap_1m:
                        hi_g = max(float(c[2]) for c in full_gap_1m)
                        lows_g = [float(c[3]) for c in full_gap_1m if float(c[3]) > 0]
                        lo_g = min(lows_g) if lows_g else 0.0
                        hit_code, hit_detail = self._eval_limit_hit_price(side, sl, tp, hi_g, lo_g)
                        if hit_code:
                            return hit_code, hit_detail

                    # Đúng cây nến 1m chứa entry_ts_ms: chỉ query aggTrades nếu râu của chính phút đó chạm SL/TP
                    partial_bar = next((c for c in gap_1m_bars if int(c[0]) == cur_min_ms), None)
                    gap_verified_clean = False
                    if partial_bar is not None:
                        p_hi = float(partial_bar[2])
                        p_lo = float(partial_bar[3])
                        p_hit, p_detail = self._eval_limit_hit_price(
                            side, sl, tp, p_hi, p_lo, label="râu nến đầu sau vào lệnh"
                        )
                        if not p_hit:
                            gap_verified_clean = True
                        elif entry_ts_ms <= cur_min_ms:
                            return p_hit, p_detail
                        else:
                            t_hit, t_detail, complete = await self._check_partial_minute_agg_trades(
                                symbol_raw, side, sl, tp, entry_ts_ms, next_min_ms
                            )
                            if t_hit:
                                return t_hit, t_detail
                            gap_verified_clean = complete

                    expected_full = (next_main_ms - next_min_ms) // 60_000
                    has_full_bars = (expected_full <= 0 or len(full_gap_1m) > 0)
                    if gap_verified_clean and has_full_bars and now_ms >= next_main_ms + 5000:
                        if len(gap_cache) > 200:
                            gap_cache.clear()
                        gap_cache.add(gap_cache_key)
        except Exception as e_chk:
            self.log(f"[{trade.symbol}] Cảnh báo kiểm tra vùng SL/TP cho lệnh chờ LIMIT: {e_chk}", "WARNING")

        return None, ""

    async def manage_open_trades(self):
        async with self._trade_lock:
            await self._manage_open_trades_locked()

    async def _manage_open_trades_locked(self):
        db = SessionLocal()
        try:
            open_trades = db.query(Trade).filter(
                Trade.account_id == self.account_id,
                Trade.status == "OPEN",
            ).all()
            now_ts = _time_mod.time()
            need_watchdog = (now_ts - self._last_safety_audit_ts >= 60.0) and bool(self.exchange.api_key and self.exchange.secret_key)
            if not open_trades and not need_watchdog:
                return

            try:
                open_orders = await self.exchange.exchange.fapiPrivateGetOpenOrders()
                positions = await self.exchange.exchange.fapiPrivateV2GetPositionRisk()
            except Exception as e:
                self.log(f"Error fetching Binance status in manage_open_trades: {e}", "ERROR")
                await self.exchange.reset_session()
                return

            for trade in open_trades:
                symbol_raw = trade.symbol.replace('/', '')
                position_side = "LONG" if trade.side == "LONG" else "SHORT"
                orders_for_symbol = [
                    o for o in (open_orders or [])
                    if o['symbol'] == symbol_raw
                    and o.get('positionSide', 'BOTH') in (position_side, 'BOTH')
                ]

                pos = next((p for p in (positions or []) if p['symbol'] == symbol_raw and p['positionSide'] == position_side), None)
                position_amt = float(pos['positionAmt']) if pos else 0.0

                entry_limit_orders = [
                    o for o in orders_for_symbol
                    if o.get('type') == 'LIMIT' and o.get('side') == ('BUY' if trade.side == 'LONG' else 'SELL')
                ]
                is_entry_unfilled = len(entry_limit_orders) > 0
                mark_p_live = float(pos.get('markPrice') or 0.0) if pos else 0.0

                # Nếu vị thế = 0 và không còn lệnh chờ nào -> Lệnh đã kết thúc (Cắn SL/TP hoặc bị hủy)
                if position_amt == 0 and len(orders_for_symbol) == 0:
                    self.log(f"[{trade.symbol}] Trade {trade.side} has been CLOSED/CANCELED.")
                    await self._cancel_orders_for_position_side(symbol_raw, position_side, open_orders_cache=orders_for_symbol)
                    await self._record_closed_trade_pnl(db, trade)
                    continue

                # Nếu vị thế = 0 nhưng vẫn CÒN lệnh chờ
                elif position_amt == 0 and len(orders_for_symbol) > 0:
                    if not is_entry_unfilled:
                        # Đã vào lệnh xong, và giờ vị thế = 0 -> Đã cắn SL hoặc TP!
                        self.log(f"[{trade.symbol}] Hit SL/TP! Canceling remaining leftover orders for {position_side}...")
                        await self._cancel_orders_for_position_side(symbol_raw, position_side, open_orders_cache=orders_for_symbol)
                        await self._record_closed_trade_pnl(db, trade)
                        continue
                    elif trade.symbol in ("XRP/USDT", "SOL/USDT"):
                        # KHÔNG hủy theo thời gian: CHỈ hủy lệnh chờ LIMIT chưa khớp khi giá đã chạm vùng SL hoặc TP!
                        inv_code, inv_detail = await self._check_unfilled_limit_invalidated(trade, mark_p_live, entry_limit_orders=entry_limit_orders)
                        if inv_code in ("SL", "TP"):
                            self.log(
                                f"[{trade.symbol}] 🚫 Hủy lệnh chờ LIMIT {trade.side} @ {trade.entry_price:.4f} vì chưa khớp mà {inv_detail} -> dọn sạch LIMIT & SL/TP!",
                                "WARNING",
                            )
                            await self._cancel_orders_for_position_side(symbol_raw, position_side, open_orders_cache=orders_for_symbol)
                            trade.status = "CANCELED"
                            trade.exit_time = datetime.now()
                            trade.pnl = 0.0
                            db.commit()
                            await send_telegram_message(
                                f"🚫 <b>{self._tag_prefix} [{trade.symbol}] TỰ HỦY LỆNH CHỜ LIMIT (CHẠM VÙNG {inv_code})</b>\n"
                                f"<b>Side:</b> {trade.side} | <b>Giá chờ:</b> {trade.entry_price:.4f}\n"
                                f"<b>Lý do:</b> Lệnh Limit chưa khớp nhưng {inv_detail}.\n"
                                f"<i>Đã dọn sạch lệnh chờ Limit cùng SL/TP treo.</i>"
                            )
                            continue

                # Nếu vị thế ĐANG MỞ (đã khớp 1 phần) nhưng vẫn còn phần dư lệnh chờ LIMIT và giá đã chạm vùng SL/TP -> chỉ hủy phần LIMIT dư (giữ nguyên vị thế & SL/TP!)
                remaining_entry_limits = list(entry_limit_orders)
                if abs(position_amt) > 0 and remaining_entry_limits and trade.symbol in ("XRP/USDT", "SOL/USDT"):
                    inv_code, inv_detail = await self._check_unfilled_limit_invalidated(trade, mark_p_live, entry_limit_orders=remaining_entry_limits)
                    if inv_code in ("SL", "TP"):
                        still_open_limits = []
                        for lo in remaining_entry_limits:
                            try:
                                await self.exchange.exchange.fapiPrivateDeleteOrder({
                                    'symbol': symbol_raw,
                                    'orderId': lo['orderId'],
                                })
                                self.log(f"[{trade.symbol}] 🚫 Đã hủy phần dư lệnh chờ LIMIT #{lo['orderId']} vì {inv_detail} (giữ nguyên vị thế & SL/TP).", "WARNING")
                            except Exception as e_cl:
                                self.log(f"[{trade.symbol}] Cảnh báo hủy phần dư LIMIT: {e_cl}", "WARNING")
                                still_open_limits.append(lo)
                        remaining_entry_limits = still_open_limits

                # Nếu đang có vị thế XRP/USDT mở: Quản lý SL 2 nấc (Nấc 1: +6.0% -> SL +0.20% Hoà vốn | Nấc 2: Chạm TP1 +17.5% -> SL +15.0% để gồng 50% còn lại lên TP2 +33.5%)
                if abs(position_amt) > 0 and trade.symbol == "XRP/USDT":
                    try:
                        pos_entry = float(pos.get('entryPrice') or 0.0) if pos else 0.0
                        entry_p = pos_entry if pos_entry > 0 else float(trade.entry_price or 0.0)
                        mark_p = float(pos.get('markPrice') or 0.0) if pos else 0.0
                        cur_sl = float(trade.stop_loss or 0.0)
                        cur_open_amt = abs(position_amt)
                        init_size = float(trade.size or 0.0)

                        if entry_p > 0:
                            is_sl_stage2 = (cur_sl >= entry_p * 1.10) if trade.side == "LONG" else (0 < cur_sl <= entry_p * 0.90)
                            is_sl_stage1 = (cur_sl >= entry_p) if trade.side == "LONG" else (0 < cur_sl <= entry_p)

                            if not is_sl_stage2:
                                entry_bar_open_ms = (int(trade.entry_time.timestamp() * 1000) // 300_000) * 300_000
                                ohlcv_5m = await self.exchange.fetch_ohlcv("XRP/USDT", "5m", 1500)
                                bars_since = [c for c in (ohlcv_5m or []) if int(c[0]) >= entry_bar_open_ms]

                                if trade.side == "LONG":
                                    cand_highs = [float(c[2]) for c in bars_since]
                                    if mark_p > 0:
                                        cand_highs.append(mark_p)
                                    highest_p = max(cand_highs) if cand_highs else mark_p
                                    max_fav_pct = (highest_p - entry_p) / entry_p * 100.0 if highest_p > 0 else 0.0
                                    cur_fav_pct = (mark_p - entry_p) / entry_p * 100.0 if mark_p > 0 else 0.0
                                else:
                                    cand_lows = [float(c[3]) for c in bars_since if float(c[3]) > 0]
                                    if mark_p > 0:
                                        cand_lows.append(mark_p)
                                    lowest_p = min(cand_lows) if cand_lows else mark_p
                                    max_fav_pct = (entry_p - lowest_p) / entry_p * 100.0 if lowest_p > 0 else 0.0
                                    cur_fav_pct = (entry_p - mark_p) / entry_p * 100.0 if mark_p > 0 else 0.0

                                # Bug #9: tuyệt đối không nhầm khớp 1 phần LIMIT với chốt TP1!
                                # Chỉ tính đã chốt TP1 theo size khi KHÔNG còn lệnh LIMIT treo VÀ đỉnh giá đã chạm sát TP1 (>= 16.5%)
                                has_resting_entry_limit = len(remaining_entry_limits) > 0
                                tp1_filled_by_size = (
                                    (not has_resting_entry_limit)
                                    and init_size > 0
                                    and cur_open_amt <= init_size * 0.65
                                    and max_fav_pct >= 16.5
                                )
                                target_sl_pct = None
                                stage_label = None

                                if (max_fav_pct >= 17.5 or tp1_filled_by_size) and cur_fav_pct >= 10.40:
                                    target_sl_pct = 15.0 if cur_fav_pct >= 15.25 else round(max(10.0, cur_fav_pct - 0.35), 2)
                                    stage_label = "STAGE2_TP1_LOCK"
                                elif (not is_sl_stage1) and max_fav_pct >= 6.0 and cur_fav_pct >= 0.40:
                                    target_sl_pct = 0.20
                                    stage_label = "STAGE1_BREAKEVEN"

                                if target_sl_pct is not None:
                                    # Bug #9: Nếu lệnh LIMIT mới khớp 1 phần và vẫn còn phần dư treo trên sàn,
                                    # BẮT BUỘC hủy sạch phần dư LIMIT + xác nhận 0 lệnh LIMIT còn lại + đọc lại size thật
                                    # TRƯỚC KHI thu nhỏ/dời SL (chặn 100% bẫy khớp ngược phần dư không SL!)
                                    canceled_partial_limit = False
                                    if remaining_entry_limits:
                                        expected_entry_side = 'BUY' if trade.side == 'LONG' else 'SELL'
                                        for lo in remaining_entry_limits:
                                            try:
                                                await self.exchange.exchange.fapiPrivateDeleteOrder({
                                                    'symbol': symbol_raw,
                                                    'orderId': lo['orderId'],
                                                })
                                                self.log(
                                                    f"[XRP/USDT] 🚫 Đã hủy phần dư lệnh chờ LIMIT #{lo['orderId']} trước khi dời SL {stage_label} (chống khớp ngược không SL).",
                                                    "WARNING",
                                                )
                                            except Exception as e_cl_be:
                                                self.log(
                                                    f"[XRP/USDT] Lưu ý khi hủy phần dư LIMIT #{lo['orderId']} trước dời SL: {e_cl_be}",
                                                    "WARNING",
                                                )
                                        verify_ords = await self.exchange.get_symbol_open_orders("XRP/USDT")
                                        still_entry_limits = [
                                            o for o in verify_ords.get('standard', [])
                                            if o.get('type') == 'LIMIT'
                                            and o.get('side') == expected_entry_side
                                            and o.get('positionSide', 'BOTH') in (position_side, 'BOTH')
                                        ] if verify_ords.get('ok') else remaining_entry_limits
                                        if not verify_ords.get('ok') or still_entry_limits:
                                            self.log(
                                                f"[XRP/USDT] ⚠️ Chưa xác nhận hủy sạch phần dư LIMIT -> tạm hoãn dời SL {stage_label} để giữ nguyên SL gốc full size (thử lại sau 30s).",
                                                "WARNING",
                                            )
                                            continue
                                        pos_after = await self.exchange.get_symbol_position("XRP/USDT", allow_reset=False)
                                        if pos_after is None or float(pos_after.get('amount') or 0.0) <= 0:
                                            self.log("[XRP/USDT] Vị thế đã đóng trong lúc hủy phần dư LIMIT -> bỏ qua đặt SL mới.")
                                            continue
                                        cur_open_amt = float(pos_after['amount'])
                                        if float(pos_after.get('entry_price') or 0.0) > 0:
                                            entry_p = float(pos_after['entry_price'])
                                        canceled_partial_limit = True

                                    await self.exchange.load_markets()
                                    await self.exchange.ensure_hedge_mode_known()

                                    raw_new_sl = (
                                        entry_p * (1.0 + target_sl_pct / 100.0)
                                        if trade.side == "LONG"
                                        else entry_p * (1.0 - target_sl_pct / 100.0)
                                    )
                                    new_sl_price = float(self.exchange.exchange.price_to_precision("XRP/USDT", raw_new_sl))
                                    close_amt = float(self.exchange.exchange.amount_to_precision("XRP/USDT", cur_open_amt))
                                    close_side = 'sell' if trade.side == 'LONG' else 'buy'

                                    sl_params = {'stopPrice': new_sl_price}
                                    if self.exchange.is_hedge_mode:
                                        sl_params['positionSide'] = position_side
                                    else:
                                        sl_params['reduceOnly'] = True

                                    # Bước 1: Đặt lệnh STOP_MARKET mới TRƯỚC để không hở SL dù chỉ 1ms
                                    new_sl_order = await self.exchange.exchange.create_order(
                                        "XRP/USDT", "STOP_MARKET", close_side, close_amt, params=sl_params
                                    )
                                    new_algo_id = str(
                                        new_sl_order.get('id')
                                        or new_sl_order.get('info', {}).get('algoId')
                                        or ''
                                    ) if isinstance(new_sl_order, dict) else ''

                                    # Bước 2: Xoá duy nhất lệnh STOP_MARKET cũ (giữ nguyên các lệnh TAKE_PROFIT_MARKET trên sàn)
                                    try:
                                        algo_orders = await self.exchange.exchange.fapiPrivateGetOpenAlgoOrders({'symbol': symbol_raw})
                                        for ao in (algo_orders or []):
                                            ao_id = str(ao.get('algoId', ''))
                                            ao_type = ao.get('orderType', '')
                                            ao_pos = ao.get('positionSide', 'BOTH')
                                            ao_trig = float(ao.get('triggerPrice') or 0.0)
                                            if ao_type == 'STOP_MARKET' and ao_pos in (position_side, 'BOTH'):
                                                if (new_algo_id and ao_id != new_algo_id) or (not new_algo_id and abs(ao_trig - new_sl_price) > 1e-4):
                                                    await self.exchange.exchange.fapiPrivateDeleteAlgoOrder({
                                                        'symbol': symbol_raw,
                                                        'algoId': ao['algoId']
                                                    })
                                    except Exception as e_ao:
                                        self.log(f"[XRP/USDT] Cảnh báo khi dọn Algo SL cũ: {e_ao}", "WARNING")

                                    try:
                                        for o in orders_for_symbol:
                                            if o.get('type') == 'STOP_MARKET' and o.get('positionSide', 'BOTH') in (position_side, 'BOTH'):
                                                o_stop = float(o.get('stopPrice') or 0.0)
                                                if abs(o_stop - new_sl_price) > 1e-4:
                                                    await self.exchange.exchange.fapiPrivateDeleteOrder({
                                                        'symbol': symbol_raw,
                                                        'orderId': o['orderId']
                                                    })
                                    except Exception:
                                        pass

                                    # Bước 3: Cập nhật DB & báo Telegram
                                    old_sl = cur_sl
                                    trade.stop_loss = new_sl_price
                                    if canceled_partial_limit and stage_label == "STAGE1_BREAKEVEN" and close_amt > 0:
                                        trade.size = close_amt
                                    if stage_label == "STAGE2_TP1_LOCK":
                                        raw_tp2 = entry_p * (1.0 + 0.335) if trade.side == "LONG" else entry_p * (1.0 - 0.335)
                                        tp2_p = float(self.exchange.exchange.price_to_precision("XRP/USDT", raw_tp2))
                                        trade.take_profit = tp2_p
                                        db.commit()
                                        self.log(
                                            f"[XRP/USDT] 🔥 Đã khớp TP1 (+17.5%) & Khóa lãi SL Nấc 2 (+{target_sl_pct:.2f}%): "
                                            f"{old_sl:.4f} -> {new_sl_price:.4f} | Gồng {close_amt} XRP còn lại lên TP2 {tp2_p:.4f} (+33.5%)"
                                        )
                                        msg_s2 = (
                                            f"🔥 <b>{self._tag_prefix} XRP ĐÃ CHỐT 50% (TP1 +17.5%) & KHOÁ LÃI NẤC 2</b>\n\n"
                                            f"<b>Pair:</b> {trade.symbol} ({trade.side})\n"
                                            f"<b>Entry:</b> {entry_p:.4f}\n"
                                            f"<b>Đỉnh lãi đạt:</b> +{max_fav_pct:.2f}%\n"
                                            f"<b>Khối lượng còn lại (50%):</b> {close_amt} XRP\n"
                                            f"<b>SL cũ:</b> {old_sl:.4f}\n"
                                            f"<b>SL mới (Khoá lãi cứng):</b> {new_sl_price:.4f} (+{target_sl_pct:.2f}%)\n"
                                            f"<b>TP2 mục tiêu:</b> {tp2_p:.4f} (+33.5%)"
                                        )
                                        await send_telegram_message(msg_s2)
                                    else:
                                        raw_tp2 = entry_p * (1.0 + 0.335) if trade.side == "LONG" else entry_p * (1.0 - 0.335)
                                        tp2_p = float(self.exchange.exchange.price_to_precision("XRP/USDT", raw_tp2))
                                        db.commit()
                                        self.log(
                                            f"[XRP/USDT] 🛡️ Đã dời SL Nấc 1 về Hoà Vốn (+0.20%): {old_sl:.4f} -> {new_sl_price:.4f} "
                                            f"(Đỉnh lãi đạt +{max_fav_pct:.2f}%, giữ nguyên TP1 {trade.take_profit:.4f} & TP2 {tp2_p:.4f})"
                                        )
                                        msg_s1 = (
                                            f"🛡️ <b>{self._tag_prefix} XRP DỜI SL NẤC 1 VỀ HOÀ VỐN (+0.20%)</b>\n\n"
                                            f"<b>Pair:</b> {trade.symbol} ({trade.side})\n"
                                            f"<b>Entry:</b> {entry_p:.4f}\n"
                                            f"<b>Đỉnh lãi đạt:</b> +{max_fav_pct:.2f}% (Mốc kích hoạt: +6.0%)\n"
                                            f"<b>SL cũ:</b> {old_sl:.4f} (-0.55%)\n"
                                            f"<b>SL mới (Hoà vốn + phí):</b> {new_sl_price:.4f} (+0.20%)\n"
                                            f"<b>TP1 (50%):</b> {trade.take_profit:.4f} (+17.5%)\n"
                                            f"<b>TP2 (50%):</b> {tp2_p:.4f} (+33.5%)"
                                        )
                                        await send_telegram_message(msg_s1)
                    except Exception as e_be:
                        self.log(f"[XRP/USDT] Lỗi khi kiểm tra/dời SL 2 nấc: {e_be}", "ERROR")

                # Nếu đang có vị thế SOL/USDT mở: Kéo "SL Phòng Hộ Sập VPS" ở khoảng cách siêu rộng +15% ngoài đường Supertrend 4H đã đóng
                elif abs(position_amt) > 0 and trade.symbol == "SOL/USDT":
                    now_sec = int(_time_mod.time())
                    if now_sec - self.last_sol_shield_check_ts >= 600:
                        self.last_sol_shield_check_ts = now_sec
                        try:
                            from engine.strategies.sol_supertrend import check_sol_signal
                            sol_4h_raw = await self.exchange.fetch_ohlcv("SOL/USDT", "4h", 500, fresh=True)
                            if sol_4h_raw and len(sol_4h_raw) >= 55:
                                sol_4h_df = pd.DataFrame(sol_4h_raw, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
                                sol_4h_df = sol_4h_df.drop_duplicates(subset=['timestamp']).sort_values('timestamp').reset_index(drop=True)
                                _, det_4h = check_sol_signal(sol_4h_df, return_details=True)
                                st_trend = det_4h.get('trend')
                                st_sl = float(det_4h.get('sl') or 0.0)

                                if st_trend == trade.side and st_sl > 0:
                                    SOL_SHIELD_BUFFER_PCT = 15.0
                                    raw_shield_sl = (
                                        st_sl * (1.0 - SOL_SHIELD_BUFFER_PCT / 100.0)
                                        if trade.side == "LONG"
                                        else st_sl * (1.0 + SOL_SHIELD_BUFFER_PCT / 100.0)
                                    )

                                    await self.exchange.load_markets()
                                    await self.exchange.ensure_hedge_mode_known()

                                    new_sl_price = float(self.exchange.exchange.price_to_precision("SOL/USDT", raw_shield_sl))
                                    close_amt = float(self.exchange.exchange.amount_to_precision("SOL/USDT", abs(position_amt)))
                                    pos_entry = float(pos.get('entryPrice') or 0.0) if pos else 0.0
                                    entry_p = pos_entry if pos_entry > 0 else float(trade.entry_price or 0.0)
                                    mark_p = float(pos.get('markPrice') or 0.0) if pos else 0.0

                                    # Đọc trực tiếp lệnh STOP_MARKET đang nằm thật trên sàn Binance
                                    live_sl_prices = []
                                    try:
                                        algo_before = await self.exchange.exchange.fapiPrivateGetOpenAlgoOrders({'symbol': symbol_raw})
                                        for ao in (algo_before or []):
                                            if ao.get('orderType') == 'STOP_MARKET' and ao.get('positionSide', 'BOTH') in (position_side, 'BOTH'):
                                                trig = float(ao.get('triggerPrice') or 0.0)
                                                if trig > 0:
                                                    live_sl_prices.append(trig)
                                    except Exception:
                                        pass
                                    for o in orders_for_symbol:
                                        if o.get('type') == 'STOP_MARKET' and o.get('positionSide', 'BOTH') in (position_side, 'BOTH'):
                                            sp = float(o.get('stopPrice') or 0.0)
                                            if sp > 0:
                                                live_sl_prices.append(sp)

                                    if live_sl_prices:
                                        cur_exchange_sl = max(live_sl_prices) if trade.side == "LONG" else min(live_sl_prices)
                                    else:
                                        cur_exchange_sl = float(trade.stop_loss) if trade.stop_loss else None

                                    if trade.side == "LONG":
                                        should_update = (cur_exchange_sl is None) or (new_sl_price >= cur_exchange_sl + 0.05)
                                        safe_vs_mark = (mark_p > 0 and new_sl_price <= mark_p * 0.98)
                                    else:
                                        should_update = (cur_exchange_sl is None) or (new_sl_price <= cur_exchange_sl - 0.05)
                                        safe_vs_mark = (mark_p > 0 and new_sl_price >= mark_p * 1.02)

                                    if should_update and safe_vs_mark and close_amt > 0:
                                        close_side = 'sell' if trade.side == 'LONG' else 'buy'
                                        sl_params = {'stopPrice': new_sl_price}
                                        if self.exchange.is_hedge_mode:
                                            sl_params['positionSide'] = position_side
                                        else:
                                            sl_params['reduceOnly'] = True

                                        # Bước 1: Đặt lệnh STOP_MARKET mới TRƯỚC (Không hở bảo vệ dù chỉ 1ms)
                                        new_sl_order = await self.exchange.exchange.create_order(
                                            "SOL/USDT", "STOP_MARKET", close_side, close_amt, params=sl_params
                                        )
                                        new_algo_id = str(
                                            new_sl_order.get('id')
                                            or new_sl_order.get('info', {}).get('algoId')
                                            or ''
                                        ) if isinstance(new_sl_order, dict) else ''

                                        # Bước 2: Xác nhận lệnh mới ĐÃ CÓ MẶT trên sàn rồi mới xoá lệnh STOP_MARKET cũ
                                        algo_after = await self.exchange.exchange.fapiPrivateGetOpenAlgoOrders({'symbol': symbol_raw})
                                        confirmed_new = any(
                                            ao.get('orderType') == 'STOP_MARKET'
                                            and ao.get('positionSide', 'BOTH') in (position_side, 'BOTH')
                                            and ((new_algo_id and str(ao.get('algoId', '')) == new_algo_id) or abs(float(ao.get('triggerPrice') or 0.0) - new_sl_price) < 0.02)
                                            for ao in (algo_after or [])
                                        )
                                        if confirmed_new:
                                            for ao in (algo_after or []):
                                                ao_id = str(ao.get('algoId', ''))
                                                ao_type = ao.get('orderType', '')
                                                ao_pos = ao.get('positionSide', 'BOTH')
                                                ao_trig = float(ao.get('triggerPrice') or 0.0)
                                                if ao_type == 'STOP_MARKET' and ao_pos in (position_side, 'BOTH'):
                                                    if (new_algo_id and ao_id != new_algo_id) or (not new_algo_id and abs(ao_trig - new_sl_price) > 0.02):
                                                        await self.exchange.exchange.fapiPrivateDeleteAlgoOrder({
                                                            'symbol': symbol_raw,
                                                            'algoId': ao['algoId']
                                                        })
                                            for o in orders_for_symbol:
                                                if o.get('type') == 'STOP_MARKET' and o.get('positionSide', 'BOTH') in (position_side, 'BOTH'):
                                                    o_stop = float(o.get('stopPrice') or 0.0)
                                                    if abs(o_stop - new_sl_price) > 0.02:
                                                        await self.exchange.exchange.fapiPrivateDeleteOrder({
                                                            'symbol': symbol_raw,
                                                            'orderId': o['orderId']
                                                        })

                                        old_sl_disp = f"${cur_exchange_sl:.2f}" if cur_exchange_sl else "N/A"
                                        trade.stop_loss = new_sl_price
                                        db.commit()

                                        locked_pnl = (
                                            close_amt * (new_sl_price - entry_p)
                                            if trade.side == "LONG"
                                            else close_amt * (entry_p - new_sl_price)
                                        )
                                        self.log(
                                            f"[SOL/USDT] 🛡️ Đã kéo SL Phòng Hộ Sập VPS (+15% Supertrend ${st_sl:.2f}): "
                                            f"{old_sl_disp} -> ${new_sl_price:.2f} | Bảo hiểm cứng: {locked_pnl:+.2f} USDT"
                                        )
                                        msg_sol_shield = (
                                            f"🛡️ <b>{self._tag_prefix} SOL KÉO SL PHÒNG HỘ SẬP VPS (+15% ĐỆM)</b>\n\n"
                                            f"<b>Pair:</b> {trade.symbol} ({trade.side})\n"
                                            f"<b>Entry:</b> ${entry_p:.2f} | <b>Giá hiện tại:</b> ${mark_p:.2f}\n"
                                            f"<b>Đường Supertrend 4H:</b> ${st_sl:.2f} <i>(chốt chính khi đóng nến 4H vượt mốc này)</i>\n"
                                            f"<b>SL cứng cũ trên sàn:</b> {old_sl_disp}\n"
                                            f"<b>SL phòng hộ mới (+15%):</b> <b>${new_sl_price:.2f}</b>\n"
                                            f"<b>Lãi bảo hiểm tối thiểu trên sàn:</b> <b>{locked_pnl:+.2f} USDT</b>"
                                        )
                                        await send_telegram_message(msg_sol_shield)
                        except Exception as e_sol_sl:
                            self.log(f"[SOL/USDT] Cảnh báo khi kiểm tra/dời SL phòng hộ +15%: {e_sol_sl}", "WARNING")

            # Tuần tra an toàn 60s (phát hiện vị thế mồ côi, dọn SL/TP thừa, tự khôi phục SL/TP bị thiếu)
            try:
                await self._run_safety_watchdog(db, open_trades, positions, open_orders)
            except Exception as e_wd:
                self.log(f"[{self._own_symbol()}] Cảnh báo Watchdog: {e_wd}", "WARNING")

            db.commit()
        finally:
            db.close()

    async def _fetch_verified_closed_df(
        self,
        symbol: str,
        interval: str,
        limit: int,
        expected_open_ms: int = None,
        min_rows: int = 50,
        max_attempts: int = 10,
    ):
        import time as _time
        interval_map = {'1m': 60_000, '3m': 180_000, '5m': 300_000, '15m': 900_000, '1h': 3_600_000, '4h': 14_400_000}
        interval_ms = interval_map.get(interval, 300_000)
        if expected_open_ms is None:
            now_ms = int(_time.time() * 1000)
            expected_open_ms = ((now_ms // interval_ms) - 1) * interval_ms

        last_err = None
        last_seen_ts = None
        for attempt in range(1, max_attempts + 1):
            try:
                raw = await self.exchange.fetch_ohlcv(symbol, interval, limit, fresh=True)
                if raw and len(raw) >= 2:
                    df = pd.DataFrame(raw, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
                    df = df.drop_duplicates(subset=['timestamp']).sort_values('timestamp').reset_index(drop=True)
                    latest_ts = int(df["timestamp"].iloc[-1])
                    last_seen_ts = latest_ts

                    # Điều kiện bắt buộc chống trễ CDN: Sàn phải ĐÃ MỞ cây nến kế tiếp (>= expected_open_ms + interval_ms)
                    # thì cây nến expected_open_ms mới chắc chắn 100% đã đóng cửa hoàn tất.
                    if latest_ts >= expected_open_ms + interval_ms:
                        closed_part = df[df["timestamp"] <= expected_open_ms]
                        next_part = df[df["timestamp"] > expected_open_ms].iloc[:1]
                        if (
                            len(closed_part) > 0
                            and int(closed_part["timestamp"].iloc[-1]) == expected_open_ms
                            and len(next_part) == 1
                        ):
                            aligned = pd.concat([closed_part, next_part], ignore_index=True)
                            if len(aligned) >= min_rows:
                                return aligned
            except Exception as e_fetch:
                last_err = e_fetch

            if attempt < max_attempts:
                await asyncio.sleep(1.0)

        self.log(
            f"[{symbol} {interval}] Chưa xác nhận được nến đóng chuẩn {expected_open_ms} sau {max_attempts} lần thử "
            f"(latest_ts={last_seen_ts}, err={last_err}). Sẽ thử lại ở nhịp kế tiếp.",
            "WARNING",
        )
        return None

    async def _fetch_verified_htf_closed_df(self, symbol: str, interval: str, limit: int, ref_close_ms: int, min_rows: int = 20):
        interval_ms = 3_600_000 if interval == '1h' else 14_400_000
        need_roll_at_boundary = (ref_close_ms % interval_ms == 0)
        for attempt in range(3):
            data = await self.exchange.fetch_ohlcv(symbol, interval, limit, fresh=True)
            if data and len(data) >= min_rows + 2:
                df = pd.DataFrame(data, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
                df = df.drop_duplicates(subset=['timestamp']).sort_values('timestamp').reset_index(drop=True)
                latest_ts = int(df["timestamp"].iloc[-1])
                if need_roll_at_boundary and latest_ts < ref_close_ms and attempt < 2:
                    await asyncio.sleep(0.8)
                    continue
                # Chỉ lấy các cây nến 1H đã đóng hoàn toàn (timestamp + 1h <= ref_close_ms VÀ không phải cây đang chạy iloc[-1])
                closed = df[(df["timestamp"] + interval_ms <= ref_close_ms + 1000) & (df["timestamp"] < latest_ts)]
                if len(closed) >= min_rows:
                    return closed
            if attempt < 2:
                await asyncio.sleep(0.8)
        return None

    async def on_candle_closed(self, bot_mode="XRP", expected_open_ms: int = None) -> bool:
        # Đồng bộ song song cả Nick 1 & Nick 2 trước khi kiểm tra tín hiệu (cô lập hoàn toàn lỗi/timeout từng nick)
        async def _sync_pre_signal(eng, label_tag: str):
            try:
                await asyncio.wait_for(eng.manage_open_trades(), timeout=12.0)
            except Exception as e_mng:
                eng.log(f"[{bot_mode}] Cảnh báo lỗi phụ trong manage_open_trades ({label_tag}): {e_mng}", "WARNING")

        pre_sync_tasks = [_sync_pre_signal(self, "NICK 1")]
        if (
            self.account_id == 1
            and self.mirror_trader is not None
            and self.mirror_trader.exchange.api_key
            and self.mirror_trader.exchange.secret_key
        ):
            pre_sync_tasks.append(_sync_pre_signal(self.mirror_trader, "NICK 2"))
        await asyncio.gather(*pre_sync_tasks, return_exceptions=True)

        try:
            db = SessionLocal()
            settings = db.query(Settings).first()
            db.close()
            configured_risk = float(settings.risk_pct) if settings and settings.risk_pct is not None else 10.0

            if bot_mode == "XRP":
                from engine.strategies.xrp_nada_final import check_xrp_signal
                xrp_df = await self._fetch_verified_closed_df(
                    "XRP/USDT", '5m', 1500, expected_open_ms=expected_open_ms, min_rows=1000, max_attempts=10
                )
                if xrp_df is None:
                    return False

                last_time = int(xrp_df["timestamp"].iloc[-2])
                if self.last_evaluated_candle_ms.get("XRP") == last_time:
                    return True

                self.log(f"Candle closed event received for {bot_mode}! Processing signals...")
                signal, det = check_xrp_signal(xrp_df, return_details=True)
                
                # Bộ 3 lọc bảo vệ vốn (fail-closed: mặc định False, chỉ mở khi lấy đủ dữ liệu hợp lệ):
                # 1. Ngược hướng SOL 1H EMA(20) (lấy 200 nến 1H): LONG cần SOL < EMA20, SHORT cần SOL >= EMA20
                # 2. Ngược hướng XRP 1H EMA(100) (lấy 600 nến 1H): LONG cần XRP < EMA100, SHORT cần XRP >= EMA100
                # 3. Chống bão giật râu: Biên độ 14 nến 5m của XRP (ATR14 %) <= 1.00%
                xrp_close_ms = int(last_time) + 300_000
                sol_1h_status_str = "N/A"
                sol_1h_ok = False
                sol_1h_allow_long = False
                sol_1h_allow_short = False
                sol_c1h = 0.0
                sol_ema20_1h = 0.0
                try:
                    sol_1h_closed = await self._fetch_verified_htf_closed_df("SOL/USDT", '1h', 200, xrp_close_ms, min_rows=20)
                    if sol_1h_closed is not None and len(sol_1h_closed) >= 20:
                        c_val = float(sol_1h_closed["close"].iloc[-1])
                        ema_val = float(sol_1h_closed["close"].ewm(span=20, adjust=False).mean().iloc[-1])
                        if math.isfinite(c_val) and math.isfinite(ema_val) and c_val > 0 and ema_val > 0:
                            sol_c1h = c_val
                            sol_ema20_1h = ema_val
                            sol_1h_ok = True
                            sol_1h_allow_long = sol_c1h < sol_ema20_1h
                            sol_1h_allow_short = sol_c1h >= sol_ema20_1h
                            rel_sym = "<" if sol_c1h < sol_ema20_1h else ">="
                            sol_1h_status_str = f"{sol_c1h:.2f}{rel_sym}EMA20({sol_ema20_1h:.2f})"
                    if not sol_1h_ok:
                        self.log("[XRP 5m] Cảnh báo thiếu/lỗi dữ liệu nến SOL 1H cho bộ lọc EMA20 -> khóa fail-closed.", "WARNING")
                except Exception as e_sol:
                    self.log(f"[XRP 5m] Cảnh báo không lấy được nến SOL 1H cho bộ lọc EMA20 -> khóa fail-closed: {e_sol}", "WARNING")

                xrp_1h_status_str = "N/A"
                xrp_1h_ok = False
                xrp_1h_allow_long = False
                xrp_1h_allow_short = False
                xrp_c1h = 0.0
                xrp_ema100_1h = 0.0
                try:
                    xrp_1h_closed = await self._fetch_verified_htf_closed_df("XRP/USDT", '1h', 600, xrp_close_ms, min_rows=100)
                    if xrp_1h_closed is not None and len(xrp_1h_closed) >= 100:
                        c_val = float(xrp_1h_closed["close"].iloc[-1])
                        ema_val = float(xrp_1h_closed["close"].ewm(span=100, adjust=False).mean().iloc[-1])
                        if math.isfinite(c_val) and math.isfinite(ema_val) and c_val > 0 and ema_val > 0:
                            xrp_c1h = c_val
                            xrp_ema100_1h = ema_val
                            xrp_1h_ok = True
                            xrp_1h_allow_long = xrp_c1h < xrp_ema100_1h
                            xrp_1h_allow_short = xrp_c1h >= xrp_ema100_1h
                            rel_x = "<" if xrp_c1h < xrp_ema100_1h else ">="
                            xrp_1h_status_str = f"{xrp_c1h:.4f}{rel_x}EMA100({xrp_ema100_1h:.4f})"
                    if not xrp_1h_ok:
                        self.log("[XRP 5m] Cảnh báo thiếu/lỗi dữ liệu nến XRP 1H cho bộ lọc EMA100 -> khóa fail-closed.", "WARNING")
                except Exception as e_x1h:
                    self.log(f"[XRP 5m] Cảnh báo không lấy được nến XRP 1H cho bộ lọc EMA100 -> khóa fail-closed: {e_x1h}", "WARNING")

                xrp_atr14_pct = 0.0
                xrp_atr_ok = False
                xrp_atr_allow = False
                try:
                    rng_pct_s = (xrp_df["high"] - xrp_df["low"]) / xrp_df["close"] * 100.0
                    atr_val = float(rng_pct_s.rolling(14).mean().iloc[-2])
                    if math.isfinite(atr_val) and atr_val >= 0.0:
                        xrp_atr14_pct = atr_val
                        xrp_atr_ok = True
                        xrp_atr_allow = xrp_atr14_pct <= 1.00
                    else:
                        self.log(f"[XRP 5m] Cảnh báo ATR14 5m không hợp lệ ({atr_val}) -> khóa fail-closed.", "WARNING")
                except Exception as e_atr:
                    self.log(f"[XRP 5m] Cảnh báo lỗi tính ATR14 5m -> khóa fail-closed: {e_atr}", "WARNING")

                # Chi tiết tính toán thực tế cho nến vừa đóng (kèm mốc giờ nến UTC để đối soát 0% sót nến)
                bar_utc = datetime.fromtimestamp(last_time / 1000, tz=timezone.utc).strftime("%H:%M")
                c_p = det.get('close', 0.0)
                low_b = det.get('lower', 0.0)
                rsi_v = det.get('rsi', 0.0)
                vr = det.get('vol_ratio', 0.0)
                diff_pct = ((c_p - low_b) / c_p * 100) if c_p > 0 else 0.0
                atr_log_str = f"{xrp_atr14_pct:.2f}%" if xrp_atr_ok else "N/A"
                self.log(
                    f"[XRP 5m] Close: {c_p:.4f} | Dải dưới NW: {low_b:.4f} ({diff_pct:+.2f}%) | "
                    f"RSI: {rsi_v:.1f} | Vol: {vr:.2f}x | ATR14: {atr_log_str} (<=1%) | "
                    f"SOL1H: {sol_1h_status_str} | XRP1H: {xrp_1h_status_str} | Tín hiệu: {signal} [Bar {bar_utc} UTC]"
                )
                self.last_evaluated_candle_ms["XRP"] = last_time
                
                if signal in ["LONG", "SHORT"] and self.last_trade_time.get("XRP") != last_time:
                    self.last_trade_time["XRP"] = last_time
                    db_chk = SessionLocal()
                    open_xrp_trade = db_chk.query(Trade).filter(
                        Trade.account_id == self.account_id,
                        Trade.symbol == "XRP/USDT",
                        Trade.status == "OPEN",
                    ).first()
                    acc2_on = bool(getattr(db_chk.query(Settings).first(), "account2_enabled", True))
                    db_chk.close()

                    reasons_blocked = []
                    if not sol_1h_ok:
                        reasons_blocked.append("Thiếu/lỗi dữ liệu SOL 1H EMA20 (fail-closed bảo vệ vốn)")
                    elif signal == "LONG" and not sol_1h_allow_long:
                        reasons_blocked.append(f"SOL 1H (${sol_c1h:.2f}) >= EMA20 (${sol_ema20_1h:.2f})")
                    elif signal == "SHORT" and not sol_1h_allow_short:
                        reasons_blocked.append(f"SOL 1H (${sol_c1h:.2f}) < EMA20 (${sol_ema20_1h:.2f})")
                    if not xrp_1h_ok:
                        reasons_blocked.append("Thiếu/lỗi dữ liệu XRP 1H EMA100 (fail-closed bảo vệ vốn)")
                    elif signal == "LONG" and not xrp_1h_allow_long:
                        reasons_blocked.append(f"XRP 1H (${xrp_c1h:.4f}) >= EMA100 (${xrp_ema100_1h:.4f})")
                    elif signal == "SHORT" and not xrp_1h_allow_short:
                        reasons_blocked.append(f"XRP 1H (${xrp_c1h:.4f}) < EMA100 (${xrp_ema100_1h:.4f})")
                    if not xrp_atr_ok:
                        reasons_blocked.append("Thiếu/lỗi dữ liệu XRP 5m ATR14 (fail-closed bảo vệ vốn)")
                    elif not xrp_atr_allow:
                        reasons_blocked.append(f"Bão giá XRP 5m ATR14 = {xrp_atr14_pct:.2f}% > 1.00%")

                    if reasons_blocked:
                        filter_msg = (
                            f"🛡️ [BỘ 3 LỌC BẢO VỆ VỐN] Đã chặn lệnh {signal} XRP/USDT tránh bẫy SL! "
                            f"Lý do: {'; '.join(reasons_blocked)}."
                        )
                        self.log(filter_msg, "WARNING")
                        await send_telegram_message(filter_msg)
                    else:
                        exec_tasks = []
                        if open_xrp_trade:
                            self.log(
                                f"[XRP 5m] Giữ nguyên lệnh {open_xrp_trade.side} XRP đang mở (Entry: {open_xrp_trade.entry_price:.4f}, TP: {open_xrp_trade.take_profit:.4f}), bỏ qua tín hiệu {signal} chồng lệnh.",
                                "INFO"
                            )
                        elif self.is_running:
                            exec_tasks.append(
                                self.execute_trade("XRP/USDT", "XRP", configured_risk, xrp_df, 1.0, side=signal)
                            )
                        # Fan-out song song sang Nick 2 (độc lập với trạng thái đang mở của Nick 1!)
                        if (
                            self.account_id == 1
                            and self.mirror_trader is not None
                            and acc2_on
                            and self.mirror_trader.is_running
                            and self.mirror_trader.exchange.api_key
                            and self.mirror_trader.exchange.secret_key
                        ):
                            exec_tasks.append(
                                self.mirror_trader.execute_trade("XRP/USDT", "XRP", configured_risk, xrp_df, 1.0, side=signal)
                            )
                        if exec_tasks:
                            res_list = await asyncio.gather(*exec_tasks, return_exceptions=True)
                            for r_err in res_list:
                                if isinstance(r_err, Exception):
                                    self.log(f"[XRP 5m] Lỗi cô lập trong luồng thực thi song song: {r_err}", "ERROR")
                return True
                        
            elif bot_mode == "SOL":
                from engine.strategies.sol_supertrend import check_sol_signal
                sol_df = await self._fetch_verified_closed_df(
                    "SOL/USDT", '4h', 500, expected_open_ms=expected_open_ms, min_rows=50, max_attempts=12
                )
                if sol_df is None:
                    return False

                last_time = int(sol_df["timestamp"].iloc[-2])
                if self.last_evaluated_candle_ms.get("SOL") == last_time:
                    return True

                self.log(f"Candle closed event received for {bot_mode}! Processing signals...")
                signal, det = check_sol_signal(sol_df, return_details=True)
                
                bar_utc = datetime.fromtimestamp(last_time / 1000, tz=timezone.utc).strftime("%d/%m %H:%M")
                c_p = det.get('close', 0.0)
                trend_cur = det.get('trend', 'UNKNOWN')
                sl_p = det.get('sl', 0.0)
                bars_since_flip = det.get('bars_since_flip', 999)
                if not isinstance(bars_since_flip, int) or bars_since_flip < 0:
                    bars_since_flip = 999
                self.log(
                    f"[SOL 4h] Close: {c_p:.2f} | Supertrend: {trend_cur} (SL: {sl_p:.2f}, giữ {bars_since_flip} nến) "
                    f"| Tín hiệu đảo chiều: {signal} [Bar {bar_utc} UTC]"
                )
                self.last_evaluated_candle_ms["SOL"] = last_time
                
                if signal in ["LONG", "SHORT"] and self.last_trade_time.get("SOL") != last_time:
                    self.last_trade_time["SOL"] = last_time
                    db_s2 = SessionLocal()
                    acc2_on = bool(getattr(db_s2.query(Settings).first(), "account2_enabled", True))
                    db_s2.close()
                    sol_tasks = []
                    if self.is_running:
                        if await self._sol_already_aligned_for_signal(self, signal, last_time):
                            self.log(
                                f"[SOL 4h] 🛡️ Bỏ qua đảo chiều lặp sang {signal} (đã khớp vị thế/lệnh {signal} cho nến Bar {bar_utc} UTC trước đó)."
                            )
                        else:
                            self.log(f"SOL Supertrend flipped to {signal}! Atomically closing existing position and opening new...")
                            self.last_sol_shield_check_ts = 0
                            sol_tasks.append(
                                self.execute_trade(
                                    "SOL/USDT", "SOL", configured_risk, sol_df, 1.0,
                                    side=signal, skip_pre_close=False,
                                    pre_close_reason=f"Đảo chiều Supertrend 4H sang {signal}",
                                )
                            )
                    if (
                        self.account_id == 1
                        and self.mirror_trader is not None
                        and acc2_on
                        and self.mirror_trader.is_running
                        and self.mirror_trader.exchange.api_key
                        and self.mirror_trader.exchange.secret_key
                    ):
                        if await self._sol_already_aligned_for_signal(self.mirror_trader, signal, last_time):
                            self.mirror_trader.log(
                                f"[SOL 4h] 🛡️ Bỏ qua đảo chiều lặp sang {signal} (đã khớp vị thế/lệnh {signal} cho nến Bar {bar_utc} UTC trước đó)."
                            )
                        else:
                            self.mirror_trader.last_sol_shield_check_ts = 0
                            sol_tasks.append(
                                self.mirror_trader.execute_trade(
                                    "SOL/USDT", "SOL", configured_risk, sol_df, 1.0,
                                    side=signal, skip_pre_close=False,
                                    pre_close_reason=f"Đảo chiều Supertrend 4H sang {signal}",
                                )
                            )
                    if sol_tasks:
                        res_sol = await asyncio.gather(*sol_tasks, return_exceptions=True)
                        for r_err in res_sol:
                            if isinstance(r_err, Exception):
                                self.log(f"[SOL 4h] Lỗi cô lập trong luồng đảo chiều song song: {r_err}", "ERROR")
                else:
                    # Đối soát trạng thái ngược trend (Bug #6): phòng trường hợp lag/outage >60p làm lỡ đúng cây nến lật chiều
                    mismatch_1 = False
                    mismatch_2 = False
                    if trend_cur in ("LONG", "SHORT"):
                        try:
                            mismatch_1 = await self._handle_sol_trend_mismatch(
                                self, trend_cur, bars_since_flip, sol_df, configured_risk, bar_utc
                            )
                        except Exception as e_mm1:
                            self.log(f"[SOL 4h] Lỗi đối soát ngược trend Nick 1: {e_mm1}", "ERROR")
                        if (
                            self.account_id == 1
                            and self.mirror_trader is not None
                            and self.mirror_trader.exchange.api_key
                            and self.mirror_trader.exchange.secret_key
                        ):
                            try:
                                mismatch_2 = await self._handle_sol_trend_mismatch(
                                    self.mirror_trader, trend_cur, bars_since_flip, sol_df, configured_risk, bar_utc
                                )
                            except Exception as e_mm2:
                                self.log(f"[SOL 4h] [NICK 2] Lỗi đối soát ngược trend: {e_mm2}", "ERROR")

                    # Nếu xu hướng vẫn khớp (không xảy ra xử lý ngược trend), kéo SL phòng hộ +15% ngay khi đóng nến 4H
                    if not mismatch_1:
                        self.last_sol_shield_check_ts = 0
                        try:
                            await self.manage_open_trades()
                        except Exception as e_s4:
                            self.log(f"[SOL 4h] Cảnh báo phụ khi đồng bộ SL phòng hộ sau đóng nến: {e_s4}", "WARNING")
                    if (
                        not mismatch_2
                        and self.account_id == 1
                        and self.mirror_trader is not None
                        and self.mirror_trader.exchange.api_key
                        and self.mirror_trader.exchange.secret_key
                    ):
                        self.mirror_trader.last_sol_shield_check_ts = 0
                        try:
                            await self.mirror_trader.manage_open_trades()
                        except Exception as e_s4_2:
                            self.log(f"[SOL 4h] [NICK 2] Cảnh báo phụ khi đồng bộ SL phòng hộ: {e_s4_2}", "WARNING")
                return True

            return True
                        
        except Exception as e:
            self.log(f"Error in engine loop: {e}", "ERROR")
            return False

    async def _sol_already_aligned_for_signal(self, eng: "TradingEngine", signal: str, bar_open_ms: int) -> bool:
        """Kiểm tra idempotent (chống mở trùng nếu bot-sol vừa restart trong 5 phút đầu sau khi đã đảo chiều):
        Trả True nếu tài khoản đã có vị thế thật cùng chiều, hoặc đã treo lệnh LIMIT vào cùng chiều,
        hoặc DB đã ghi nhận lệnh cùng chiều kể từ lúc đóng cây nến bar_open_ms.
        """
        if signal not in ("LONG", "SHORT"):
            return False
        has_keys = bool(eng.exchange.api_key and eng.exchange.secret_key)
        if has_keys:
            try:
                live_pos = await eng.exchange.get_symbol_position("SOL/USDT", allow_reset=False)
                if live_pos is not None and str(live_pos.get("side") or "").upper() == signal:
                    return True
            except Exception:
                pass
            try:
                live_ords = await eng.exchange.get_symbol_open_orders("SOL/USDT")
                if live_ords.get("ok"):
                    expected_side = "BUY" if signal == "LONG" else "SELL"
                    for o in live_ords.get("standard", []):
                        if (
                            str(o.get("type") or "").upper() == "LIMIT"
                            and str(o.get("side") or "").upper() == expected_side
                            and str(o.get("positionSide") or "BOTH").upper() in (signal, "BOTH")
                        ):
                            return True
            except Exception:
                pass

        try:
            bar_close_epoch = (bar_open_ms + 14400 * 1000) / 1000.0
            db_chk = SessionLocal()
            try:
                latest_t = (
                    db_chk.query(Trade)
                    .filter(
                        Trade.account_id == eng.account_id,
                        Trade.symbol == "SOL/USDT",
                        Trade.side == signal,
                    )
                    .order_by(Trade.id.desc())
                    .first()
                )
                if latest_t is not None and latest_t.entry_time is not None:
                    # Trade.entry_time lưu bằng datetime.now() (local time) -> dùng .timestamp() đồng bộ với phần còn lại của trader.py
                    et_epoch = latest_t.entry_time.timestamp()
                    if et_epoch >= bar_close_epoch - 60.0:
                        return True
            finally:
                db_chk.close()
        except Exception:
            pass
        return False

    async def _handle_sol_trend_mismatch(
        self,
        eng: "TradingEngine",
        trend_cur: str,
        bars_since_flip: int,
        sol_df: pd.DataFrame,
        configured_risk: float,
        bar_utc: str,
        source_label: str = "đóng nến 4H",
    ) -> bool:
        """Đối soát trạng thái sau khi đóng nến 4H (hoặc lúc khởi động bot-sol):
        Nếu tài khoản đang giữ vị thế thật SOL/USDT ngược chiều với Supertrend 4H hiện tại (do lag/outage >60p
        làm lỡ đúng cây nến lật màu):
        - Nếu lỡ <= 2 nến (<= 8-12h): đóng vị thế ngược & đảo chiều sang trend_cur (kèm cảnh báo Telegram).
        - Nếu lỡ > 2 nến (outage quá lâu): CHỈ đóng khẩn vị thế ngược bảo toàn vốn/lãi, KHÔNG đuổi sóng muộn!
        - Nếu tài khoản phẳng (không có vị thế) hoặc vị thế đang CÙNG chiều trend_cur: KHÔNG làm gì cả!
        """
        if trend_cur not in ("LONG", "SHORT"):
            return False
        if not (eng.exchange.api_key and eng.exchange.secret_key):
            return False

        live_pos = await eng.exchange.get_symbol_position("SOL/USDT", allow_reset=False)
        if live_pos is None:
            return False

        open_side = str(live_pos.get("side") or "").upper()
        if open_side not in ("LONG", "SHORT") or open_side == trend_cur:
            return False

        # Xác nhận kép sau 0.5s để loại trừ 100% tình huống vị thế đang được đóng dở
        await asyncio.sleep(0.5)
        live_pos2 = await eng.exchange.get_symbol_position("SOL/USDT", allow_reset=False)
        if live_pos2 is None or str(live_pos2.get("side") or "").upper() != open_side:
            return False

        amt_live = float(live_pos2.get("amount") or 0.0)
        entry_live = float(live_pos2.get("entry_price") or 0.0)
        close_px = float(sol_df["close"].iloc[-2]) if len(sol_df) >= 2 else 0.0
        safe_bars = bars_since_flip if isinstance(bars_since_flip, int) and bars_since_flip >= 0 else 999

        # Nếu bot đang ở chế độ TẠM DỪNG (STOPPED) hoặc Mirror Nick 2 đang TẮT: chỉ cảnh báo, không tự đặt lệnh
        if not eng.is_running:
            warn_paused = (
                f"⚠️ <b>{eng._tag_prefix} [SOL 4H] PHÁT HIỆN VỊ THẾ NGƯỢC TREND NHƯNG BOT ĐANG TẮT!</b>\n\n"
                f"<b>Vị thế đang mở:</b> {open_side} {amt_live} SOL (Entry: {entry_live:.2f})\n"
                f"<b>Supertrend 4H hiện tại:</b> {trend_cur} (đã lật {safe_bars} nến trước | Bar {bar_utc} UTC)\n"
                f"<b>Giá đóng nến 4H:</b> {close_px:.2f}\n"
                f"<i>Bot đang TẠM DỪNG nên không tự đóng/đảo chiều — vui lòng kiểm tra Binance ngay!</i>"
            )
            eng.log(
                f"[SOL 4h] ⚠️ Phát hiện vị thế {open_side} ngược Supertrend {trend_cur} (lỡ {safe_bars} nến, {source_label}) nhưng bot đang TẮT!",
                "WARNING",
            )
            await send_telegram_message(warn_paused)
            return False

        if safe_bars <= 2:
            eng.log(
                f"[SOL 4h] 🛡️ PHÁT HIỆN NGƯỢC TREND ({source_label}): đang giữ {open_side} {amt_live} SOL "
                f"nhưng Supertrend 4H đã là {trend_cur} (lỡ {safe_bars} nến) -> Tự động đóng {open_side} & đảo chiều sang {trend_cur}!",
                "WARNING",
            )
            alert_rev = (
                f"🛡️ <b>{eng._tag_prefix} [SOL 4H] KHÔI PHỤC LỠ NẾN ĐẢO CHIỀU SUPERTREND!</b>\n\n"
                f"<b>Nguyên nhân:</b> Phát hiện lúc {source_label} (Bar {bar_utc} UTC) vị thế đang ngược trend (lỡ {safe_bars} nến 4H)\n"
                f"<b>Vị thế cũ:</b> {open_side} {amt_live} SOL (Entry: {entry_live:.2f})\n"
                f"<b>Xu hướng mới:</b> {trend_cur} | Close 4H: {close_px:.2f}\n"
                f"<b>Hành động:</b> Đóng sạch {open_side} & đảo chiều sang {trend_cur} ngay lập tức!"
            )
            await send_telegram_message(alert_rev)
            eng.last_sol_shield_check_ts = 0
            await eng.execute_trade(
                "SOL/USDT",
                "SOL",
                configured_risk,
                sol_df,
                1.0,
                side=trend_cur,
                tag=f" (🛡️ Khôi phục lỡ nến lật {safe_bars} cây)",
                skip_pre_close=False,
                pre_close_reason=f"Khôi phục đảo chiều Supertrend 4H (lỡ {safe_bars} nến) sang {trend_cur}",
            )
            return True

        # Trường hợp outage quá lâu (> 2 nến = > 8-12h): CHỈ đóng khẩn vị thế ngược trend, KHÔNG đuổi sóng muộn!
        eng.log(
            f"[SOL 4h] 🚨 PHÁT HIỆN NGƯỢC TREND QUÁ LÂU ({source_label}): đang giữ {open_side} {amt_live} SOL "
            f"nhưng Supertrend 4H đã lật sang {trend_cur} từ {safe_bars} nến trước (> 2) -> CHỈ đóng khẩn bảo toàn vốn, KHÔNG đuổi sóng!",
            "ERROR",
        )
        async with eng._trade_lock:
            em_ok, em_note = await eng.exchange.emergency_close_symbol("SOL/USDT")
            if em_ok:
                await eng._finalize_closed_trades_in_db(
                    "SOL/USDT",
                    reason_note=f"Bảo vệ vốn: đóng vị thế ngược Supertrend 4H ({open_side} vs {trend_cur}, lỡ {safe_bars} nến)",
                )
        icon_em = "🛡️" if em_ok else "🚨"
        alert_close = (
            f"{icon_em} <b>{eng._tag_prefix} [SOL 4H] BẢO VỆ VỐN: ĐÓNG VỊ THẾ NGƯỢC SUPERTREND!</b>\n\n"
            f"<b>Nguyên nhân:</b> Phát hiện lúc {source_label} (Bar {bar_utc} UTC) đã lỡ nến lật chiều {safe_bars} cây (&gt; 2 nến)\n"
            f"<b>Vị thế ngược chiều:</b> {open_side} {amt_live} SOL (Entry: {entry_live:.2f})\n"
            f"<b>Supertrend 4H hiện tại:</b> {trend_cur} | Close 4H: {close_px:.2f}\n"
            f"<b>Hành động:</b> CHỈ đóng vị thế cũ, KHÔNG đuổi sóng muộn.\n"
            f"<b>Kết quả:</b> {em_note}"
        )
        await send_telegram_message(alert_close)
        return True

    async def check_sol_startup_mismatch(self):
        """Chạy 1 lần ngay khi bot-sol khởi động (sau 5 phút đầu của cây nến 4H) để phát hiện tức thì
        nếu VPS vừa sập/bảo trì xuyên qua giờ đóng nến 4H làm vị thế đang mở bị ngược Supertrend!
        KHÔNG bao giờ mở lệnh mới cho tài khoản đang phẳng; KHÔNG đụng chạm nếu vị thế đã khớp trend!
        """
        from engine.strategies.sol_supertrend import check_sol_signal
        sol_raw = await self.exchange.fetch_ohlcv("SOL/USDT", "4h", 500, fresh=True)
        if not sol_raw or len(sol_raw) < 50:
            self.log("[SOL 4h] Cảnh báo khởi động: không đủ dữ liệu nến 4H để đối soát trend.", "WARNING")
            return False

        sol_df = pd.DataFrame(sol_raw, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
        sol_df = sol_df.drop_duplicates(subset=['timestamp']).sort_values('timestamp').reset_index(drop=True)
        _, det = check_sol_signal(sol_df, return_details=True)
        trend_cur = det.get('trend', 'UNKNOWN')
        bars_since_flip = det.get('bars_since_flip', 999)
        if not isinstance(bars_since_flip, int) or bars_since_flip < 0:
            bars_since_flip = 999
        last_time = int(sol_df["timestamp"].iloc[-2])
        bar_utc = datetime.fromtimestamp(last_time / 1000, tz=timezone.utc).strftime("%d/%m %H:%M")

        if trend_cur not in ("LONG", "SHORT"):
            return False

        db = SessionLocal()
        try:
            st = db.query(Settings).first()
            configured_risk = float(st.risk_pct) if st and st.risk_pct is not None else 10.0
        finally:
            db.close()

        handled_1 = await self._handle_sol_trend_mismatch(
            self, trend_cur, bars_since_flip, sol_df, configured_risk, bar_utc, source_label="khởi động bot-sol"
        )
        handled_2 = False
        if (
            self.account_id == 1
            and self.mirror_trader is not None
            and self.mirror_trader.exchange.api_key
            and self.mirror_trader.exchange.secret_key
        ):
            handled_2 = await self._handle_sol_trend_mismatch(
                self.mirror_trader, trend_cur, bars_since_flip, sol_df, configured_risk, bar_utc, source_label="khởi động bot-sol"
            )
        if not handled_1 and not handled_2:
            self.log(
                f"[SOL 4h] ✅ Đối soát khởi động OK: không có vị thế ngược Supertrend 4H ({trend_cur}, giữ {bars_since_flip} nến, Bar {bar_utc} UTC)."
            )
        return handled_1 or handled_2

    def stop(self):
        self.is_running = False
        self.log("Trading Engine set to PASSIVE (Will catch signals but NOT execute).")
