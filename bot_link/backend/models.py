from datetime import datetime, timezone
from sqlalchemy import Boolean, Column, DateTime, Float, Integer, String
from database import Base


class LinkTrade(Base):
    __tablename__ = "link_trades"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, default=1, index=True)  # 1 = Nick 1, 2 = Nick 2 (Chị)
    symbol = Column(String, default="LINK/USDT", index=True)
    mode = Column(String, default="PAPER")  # "PAPER" or "LIVE"
    side = Column(String)  # "LONG" or "SHORT"
    entry_price = Column(Float)
    exit_price = Column(Float, nullable=True)
    stop_loss = Column(Float)
    take_profit = Column(Float)
    size = Column(Float)  # LINK quantity
    notional_usd = Column(Float, default=0.0)
    risk_usd = Column(Float, default=0.0)
    leverage = Column(Integer, default=1)
    funding_at_entry = Column(Float, nullable=True)
    funding_paid_usd = Column(Float, default=0.0)
    fee_usd = Column(Float, default=0.0)
    pnl_usd = Column(Float, nullable=True)
    pnl_r = Column(Float, nullable=True)
    exit_reason = Column(String, nullable=True)  # "TP", "SL", "MANUAL", "SYNC"
    status = Column(String, default="OPEN")  # "OPEN", "CLOSED"
    entry_time = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    exit_time = Column(DateTime, nullable=True)
    last_funding_check_ms = Column(Integer, default=0)


class LinkSettings(Base):
    __tablename__ = "link_settings"

    id = Column(Integer, primary_key=True, index=True)
    # PAPER = giả lập 100% trên giá thật Binance (không bắn lệnh sàn)
    # LIVE  = đặt lệnh thật trên Binance Futures (chỉ chạy khi có API Key + bạn tự bật)
    execution_mode = Column(String, default="PAPER")
    # FIXED_USD = tách vốn riêng (vd: $1,300 riêng cho LINK, không dính số dư SOL/XRP)
    # ALLOC_PCT = tính theo % tổng Wallet Balance trên Binance (vd: 33% hoặc 40%)
    capital_mode = Column(String, default="FIXED_USD")
    fixed_capital_usd = Column(Float, default=1300.0)  # ~33tr VND (1/3 của 100tr)
    paper_balance_usd = Column(Float, default=1300.0)
    allocation_pct = Column(Float, default=33.0)
    risk_pct = Column(Float, default=3.0)  # % rủi ro chiều LONG (và mặc định nếu short_risk_pct=None)
    short_risk_pct = Column(Float, nullable=True, default=1.5)  # % rủi ro chiều SHORT (Kelly bất đối xứng)
    # Công tắc bật/tắt lọc Funding Crowding (L <= +0.0105%, S >= +0.0095%)
    use_funding_filter = Column(Boolean, default=True)
    sl_pct = Column(Float, default=2.0)
    tp_pct = Column(Float, default=24.0)
    is_active = Column(Boolean, default=False)
    account2_enabled = Column(Boolean, default=True)
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class LinkLog(Base):
    __tablename__ = "link_logs"

    id = Column(Integer, primary_key=True, index=True)
    level = Column(String, default="INFO")  # INFO, WARNING, ERROR
    message = Column(String)
    timestamp = Column(DateTime, default=lambda: datetime.now(timezone.utc))
