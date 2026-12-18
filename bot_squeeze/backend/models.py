from datetime import datetime
from sqlalchemy import Boolean, Column, DateTime, Float, Integer, String, Text
from database import Base


class SqueezeSettings(Base):
    __tablename__ = "squeeze_settings"

    id = Column(Integer, primary_key=True, index=True)
    execution_mode = Column(String, default="LIVE")        # "LIVE" or "PAPER"
    allocation_pct = Column(Float, default=100.0)          # % of total balance used as equity base
    wave_risk_pct = Column(Float, default=4.0)             # Gói 2 (LONG): 4.0% total equity risked per 12H wave
    max_coin_risk_pct = Column(Float, default=2.4)         # Gói 2 (LONG): Cap 2.4% per single coin inside a wave
    short_wave_risk_pct = Column(Float, nullable=True, default=2.5)      # Gói 2 (SHORT): 2.5% per SHORT 12H wave
    short_max_coin_risk_pct = Column(Float, nullable=True, default=1.5)  # Gói 2 (SHORT): Cap 1.5% per coin in SHORT wave
    sl_pct = Column(Float, default=1.5)                    # Hard SL = 1.5%
    tp_pct = Column(Float, default=22.5)                   # Hard TP = 22.5% (RR 1:15)
    min_breadth = Column(Integer, default=2)               # Raw Don30 breadth >= 2 across 30 coins
    max_open_waves = Column(Integer, default=6)            # Max concurrent active waves
    paper_balance_usd = Column(Float, default=2500.0)
    is_active = Column(Boolean, default=True)
    account2_enabled = Column(Boolean, default=True)
    updated_at = Column(DateTime, default=datetime.utcnow)


class SqueezeWave(Base):
    __tablename__ = "squeeze_waves"

    id = Column(Integer, primary_key=True, index=True)
    candle_open_ms = Column(Integer, index=True)           # Closed 12H candle open timestamp (ms)
    side = Column(String)                                  # "LONG" or "SHORT"
    raw_breadth = Column(Integer, default=0)               # Number of 30-coin raw Don30 breakouts
    tbr_passed_count = Column(Integer, default=0)          # Number of 27-coin tradable TBR-confirmed breakouts
    raw_symbols = Column(Text, default="")                 # Comma-separated raw 30-coin symbols
    entered_symbols = Column(Text, default="")             # Comma-separated entered 27-coin symbols
    created_at = Column(DateTime, default=datetime.utcnow)


class SqueezeTrade(Base):
    __tablename__ = "squeeze_trades"

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, default=1, index=True)    # 1 = Nick 1, 2 = Nick 2
    mode = Column(String, default="LIVE")                  # "LIVE" or "PAPER"
    wave_candle_ms = Column(Integer, index=True)           # Identifies which 12H wave this trade belongs to
    symbol = Column(String, index=True)                    # Raw symbol e.g. "ETHUSDT" (strictly from TRADABLE_27)
    side = Column(String)                                  # "LONG" or "SHORT"
    entry_time = Column(DateTime, default=datetime.utcnow)
    exit_time = Column(DateTime, nullable=True)
    entry_price = Column(Float)
    exit_price = Column(Float, nullable=True)
    size = Column(Float)
    notional_usd = Column(Float, default=0.0)
    leverage = Column(Integer, default=10)
    risk_pct_used = Column(Float, default=0.0)             # Actual % equity risked on this coin
    stop_loss = Column(Float)
    take_profit = Column(Float)
    status = Column(String, default="OPEN", index=True)    # "OPEN", "CLOSED", "CANCELED"
    exit_reason = Column(String, nullable=True)            # "TP", "SL", "MANUAL", "EMERGENCY"
    pnl = Column(Float, default=0.0)
    fees_and_funding = Column(Float, default=0.0)
    r_multiple = Column(Float, default=0.0)
    signal_vrat = Column(Float, default=0.0)
    signal_tbr = Column(Float, default=0.0)
    signal_breadth = Column(Integer, default=0)
    entry_order_id = Column(String, nullable=True)
    sl_order_id = Column(String, nullable=True)
    tp_order_id = Column(String, nullable=True)
    tp_type = Column(String, default="TAKE_PROFIT (LIMIT)")


class SqueezeLog(Base):
    __tablename__ = "squeeze_logs"

    id = Column(Integer, primary_key=True, index=True)
    timestamp = Column(DateTime, default=datetime.utcnow, index=True)
    level = Column(String, default="INFO")
    message = Column(Text)
