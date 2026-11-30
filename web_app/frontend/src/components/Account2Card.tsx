import React, { useEffect, useState } from 'react';
import axios from 'axios';

interface Account2Status {
  configured: boolean;
  enabled: boolean;
  label: string;
  symbol: string;
  total_balance: number;
  free_balance: number;
  effective_capital: number;
  risk_pct: number;
  allocation_pct: number;
  risk_usd: number;
  notional_usd: number;
  min_notional_usd: number;
  open_trade: {
    id: number;
    side: string;
    entry_price: number;
    mark_price: number;
    stop_loss: number;
    take_profit: number | null;
    size: number;
    upnl_usd: number;
    entry_time: string | null;
  } | null;
  live_position: {
    side: string;
    amount: number;
    entry_price: number;
    mark_price: number;
    unrealized_pnl: number;
  } | null;
  stats: {
    closed_count: number;
    wins: number;
    total_pnl: number;
  };
}

interface Props {
  apiPrefix: '/api/xrp' | '/api/sol' | '/api/link';
}

const Account2Card: React.FC<Props> = ({ apiPrefix }) => {
  const [data, setData] = useState<Account2Status | null>(null);
  const [busy, setBusy] = useState(false);

  const loadStatus = async () => {
    try {
      const res = await axios.get(`${apiPrefix}/account2/status`);
      setData(res.data);
    } catch (e) {
      console.error('Failed to fetch Account 2 status:', e);
    }
  };

  useEffect(() => {
    setData(null);
    loadStatus();
    const timer = setInterval(loadStatus, 5000);
    return () => clearInterval(timer);
  }, [apiPrefix]);

  const handleToggle = async () => {
    if (!data) return;
    const nextEnabled = !data.enabled;
    if (nextEnabled) {
      if (!confirm(`Xác nhận BẬT Mirror ${data.symbol} cho ${data.label}?`)) return;
    }
    setBusy(true);
    try {
      const res = await axios.post(`${apiPrefix}/account2/toggle`, { enabled: nextEnabled });
      if (res.data?.status === 'error') alert(res.data.message);
      await loadStatus();
    } finally {
      setBusy(false);
    }
  };

  const handleClose = async () => {
    if (!data) return;
    if (!confirm(`Xác nhận CHỈ ĐÓNG vị thế ${data.symbol} của ${data.label}? (Tuyệt đối KHÔNG đụng Nick 1!)`)) return;
    setBusy(true);
    try {
      const res = await axios.post(`${apiPrefix}/account2/close_position`);
      alert(res.data?.message || 'Đã đóng vị thế Nick 2!');
      await loadStatus();
    } finally {
      setBusy(false);
    }
  };

  if (!data) return null;

  const hasPos = Boolean(data.open_trade || data.live_position);
  const posSide = data.open_trade?.side || data.live_position?.side || '';
  const posEntry = data.open_trade?.entry_price ?? data.live_position?.entry_price ?? 0;
  const posMark = data.open_trade?.mark_price ?? data.live_position?.mark_price ?? 0;
  const posSize = data.open_trade?.size ?? data.live_position?.amount ?? 0;
  const posUpnl = data.open_trade?.upnl_usd ?? data.live_position?.unrealized_pnl ?? 0;
  const belowMin = data.configured && data.notional_usd < data.min_notional_usd;

  return (
    <div className="bg-[#131823] border border-purple-500/35 rounded-xl p-4 space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <span className="px-2.5 py-0.5 rounded-full text-xs font-bold bg-purple-500/20 text-purple-300 border border-purple-500/40">
            👥 {data.label}
          </span>
          <span className="text-xs font-mono text-gray-400">{data.symbol} • Copy 1:1 Nick 1</span>
          {data.configured ? (
            <span
              className={`px-2 py-0.5 rounded-full text-[11px] font-bold ${
                data.enabled
                  ? 'bg-emerald-500/20 text-emerald-300 border border-emerald-500/40'
                  : 'bg-gray-700 text-gray-300'
              }`}
            >
              {data.enabled ? 'MIRROR ĐANG BẬT' : 'ĐANG TẮT'}
            </span>
          ) : (
            <span className="px-2 py-0.5 rounded-full text-[11px] font-bold bg-gray-800 text-gray-400">
              CHƯA CẤU HÌNH API
            </span>
          )}
        </div>

        {data.configured && (
          <div className="flex items-center gap-2">
            {hasPos && (
              <button
                disabled={busy}
                onClick={handleClose}
                className="px-3 py-1.5 rounded-lg bg-rose-700 hover:bg-rose-600 text-white text-xs font-semibold transition"
              >
                ✕ Đóng Riêng Nick 2
              </button>
            )}
            <button
              disabled={busy}
              onClick={handleToggle}
              className={`px-3 py-1.5 rounded-lg text-white text-xs font-semibold transition ${
                data.enabled ? 'bg-gray-700 hover:bg-gray-600' : 'bg-purple-600 hover:bg-purple-500'
              }`}
            >
              {data.enabled ? '⏸ Tắt Nick 2' : '▶ Bật Nick 2'}
            </button>
          </div>
        )}
      </div>

      {data.configured && (
        <>
          <div className="grid grid-cols-2 md:grid-cols-4 gap-3 text-xs">
            <div className="bg-gray-900/70 border border-gray-800 rounded-lg p-2.5">
              <div className="text-gray-400">Tổng Ví Nick 2 (Equity)</div>
              <div className="font-bold font-mono text-white text-sm mt-0.5">
                ${data.total_balance.toLocaleString()}
              </div>
              <div className="text-[11px] text-gray-500">Khả dụng: ${data.free_balance.toLocaleString()}</div>
            </div>
            <div className="bg-gray-900/70 border border-gray-800 rounded-lg p-2.5">
              <div className="text-gray-400">Vốn Bot Này ({data.allocation_pct}%)</div>
              <div className="font-bold font-mono text-purple-300 text-sm mt-0.5">
                ${data.effective_capital.toLocaleString()}
              </div>
              <div className="text-[11px] text-gray-500">Tự chia theo Nick 1</div>
            </div>
            <div className="bg-gray-900/70 border border-gray-800 rounded-lg p-2.5">
              <div className="text-gray-400">Risk / Lệnh ({data.risk_pct}%)</div>
              <div className="font-bold font-mono text-amber-300 text-sm mt-0.5">
                ${data.risk_usd.toLocaleString()}
              </div>
              <div className="text-[11px] text-gray-500">Notional ~${data.notional_usd.toLocaleString()}</div>
            </div>
            <div className="bg-gray-900/70 border border-gray-800 rounded-lg p-2.5">
              <div className="text-gray-400">PnL Đã Chốt (Nick 2)</div>
              <div
                className={`font-bold font-mono text-sm mt-0.5 ${
                  data.stats.total_pnl >= 0 ? 'text-emerald-400' : 'text-rose-400'
                }`}
              >
                {data.stats.total_pnl >= 0 ? '+' : ''}${data.stats.total_pnl.toFixed(2)}
              </div>
              <div className="text-[11px] text-gray-500">{data.stats.closed_count} lệnh đã đóng</div>
            </div>
          </div>

          {belowMin && (
            <div className="text-xs bg-amber-500/10 border border-amber-500/30 text-amber-200 rounded-lg px-3 py-2">
              ℹ️ Ví Nick 2 hiện có <b>${data.total_balance.toFixed(2)}</b> → Notional dự kiến (~${data.notional_usd.toFixed(2)})
              nhỏ hơn ngưỡng tối thiểu Binance (<b>${data.min_notional_usd}</b>). Bot sẽ tự bỏ qua sạch sẽ trên Nick 2 cho đến khi nạp thêm USDT.
            </div>
          )}

          {hasPos ? (
            <div className="bg-purple-950/30 border border-purple-500/30 rounded-lg px-3 py-2 flex flex-wrap items-center justify-between gap-2 text-xs font-mono">
              <div className="flex flex-wrap items-center gap-3">
                <span
                  className={`px-2 py-0.5 rounded font-bold ${
                    posSide === 'LONG' ? 'bg-emerald-500/20 text-emerald-300' : 'bg-rose-500/20 text-rose-300'
                  }`}
                >
                  ĐANG MỞ: {posSide}
                </span>
                <span className="text-gray-300">
                  Entry <b className="text-white">${posEntry}</b> → Mark <b className="text-white">${posMark}</b>
                </span>
                <span className="text-gray-400">Size: {posSize}</span>
                {data.open_trade && (
                  <span className="text-gray-400">
                    SL <b className="text-rose-400">${data.open_trade.stop_loss}</b>
                    {data.open_trade.take_profit ? (
                      <>
                        {' / '}TP <b className="text-emerald-400">${data.open_trade.take_profit}</b>
                      </>
                    ) : null}
                  </span>
                )}
              </div>
              <div className={`font-bold text-sm ${posUpnl >= 0 ? 'text-emerald-400' : 'text-rose-400'}`}>
                uPnL: {posUpnl >= 0 ? '+' : ''}${Number(posUpnl).toFixed(2)}
              </div>
            </div>
          ) : (
            <div className="text-xs text-gray-500">
              Vị thế Nick 2 ({data.symbol}): <b>TRỐNG</b> — sẽ tự động vào lệnh song song ngay khi Nick 1 có tín hiệu mới.
            </div>
          )}
        </>
      )}
    </div>
  );
};

export default Account2Card;
