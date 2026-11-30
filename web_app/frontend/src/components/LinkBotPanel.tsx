import React, { useEffect, useRef, useState } from 'react';
import axios from 'axios';
import { createChart, ColorType, CandlestickSeries, LineSeries } from 'lightweight-charts';
import type { IChartApi, ISeriesApi, IPriceLine, UTCTimestamp } from 'lightweight-charts';
import Account2Card from './Account2Card';

const API = '/api/link';
const VN_OFFSET_SEC = 7 * 3600;

const shiftVnSeries = (arr: any[] | undefined): any[] =>
  (arr || []).map((item) => ({ ...item, time: (item.time + VN_OFFSET_SEC) as UTCTimestamp }));

const formatVnTime = (iso?: string | null): string => {
  if (!iso) return '';
  const safeIso = iso.endsWith('Z') || iso.includes('+') ? iso : `${iso}Z`;
  return new Date(safeIso).toLocaleString('vi-VN', {
    timeZone: 'Asia/Ho_Chi_Minh',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    day: '2-digit',
    month: '2-digit',
  });
};

interface LinkStatus {
  running: boolean;
  status: string;
  symbol: string;
  timeframe: string;
  has_binance_keys: boolean;
  mark_price: number | null;
  binance_total_usd: number;
  binance_free_usd: number;
  settings: {
    execution_mode: 'PAPER' | 'LIVE';
    capital_mode: 'FIXED_USD' | 'ALLOC_PCT';
    fixed_capital_usd: number;
    paper_balance_usd: number;
    allocation_pct: number;
    risk_pct: number;
    use_funding_filter: boolean;
    sl_pct: number;
    tp_pct: number;
  };
  sizing_preview: {
    effective_capital_usd: number;
    risk_per_trade_usd: number;
    notional_per_trade_usd: number;
    effective_leverage: number;
  };
  indicators: {
    ready?: boolean;
    close?: number;
    nw_upper?: number;
    nw_mid?: number;
    nw_lower?: number;
    rsi?: number;
    vol_ratio?: number;
    funding_rate_pct?: number;
    funding_long_ok?: boolean;
    funding_short_ok?: boolean;
    final_signal?: string;
  };
  open_trade: {
    id: number;
    mode: string;
    side: string;
    entry_price: number;
    mark_price: number;
    stop_loss: number;
    take_profit: number;
    size: number;
    notional_usd: number;
    risk_usd: number;
    leverage: number;
    upnl_usd: number;
    upnl_r: number;
    entry_time: string | null;
  } | null;
  stats: {
    closed_count: number;
    wins: number;
    win_rate_pct: number;
    total_pnl_usd: number;
    total_r: number;
  };
}

const LinkBotPanel: React.FC = () => {
  const [data, setData] = useState<LinkStatus | null>(null);
  const [trades, setTrades] = useState<any[]>([]);
  const [logs, setLogs] = useState<any[]>([]);
  const [saveMsg, setSaveMsg] = useState('');
  const [busy, setBusy] = useState(false);

  // Editable settings synced once on load
  const [loadedSettings, setLoadedSettings] = useState(false);
  const [execMode, setExecMode] = useState<'PAPER' | 'LIVE'>('LIVE');
  const [capMode, setCapMode] = useState<'FIXED_USD' | 'ALLOC_PCT'>('ALLOC_PCT');
  const [fixedUsd, setFixedUsd] = useState<number>(1500);
  const [allocPct, setAllocPct] = useState<number>(100);
  const [riskPct, setRiskPct] = useState<number>(2.5);
  const [useFunding, setUseFunding] = useState<boolean>(true);

  const chartWrapRef = useRef<HTMLDivElement>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const candleRef = useRef<ISeriesApi<'Candlestick'> | null>(null);
  const upperRef = useRef<ISeriesApi<'Line'> | null>(null);
  const midRef = useRef<ISeriesApi<'Line'> | null>(null);
  const lowerRef = useRef<ISeriesApi<'Line'> | null>(null);
  const priceLinesRef = useRef<IPriceLine[]>([]);

  const fetchAll = async () => {
    try {
      const [stRes, trRes, lgRes] = await Promise.all([
        axios.get(`${API}/status`),
        axios.get(`${API}/trades`),
        axios.get(`${API}/logs?limit=40`),
      ]);
      const st: LinkStatus = stRes.data;
      setData(st);
      setTrades(trRes.data || []);
      setLogs(lgRes.data || []);
      if (!loadedSettings && st?.settings) {
        setExecMode(st.settings.execution_mode);
        setCapMode(st.settings.capital_mode);
        setFixedUsd(st.settings.fixed_capital_usd);
        setAllocPct(st.settings.allocation_pct);
        setRiskPct(st.settings.risk_pct);
        setUseFunding(st.settings.use_funding_filter);
        setLoadedSettings(true);
      }
    } catch (e) {
      console.error('Failed to load LINK bot status', e);
    }
  };

  const fetchChart = async () => {
    try {
      const res = await axios.get(`${API}/klines?limit=300`);
      const d = res.data;
      if (d?.candles?.length && candleRef.current) {
        candleRef.current.setData(shiftVnSeries(d.candles));
        upperRef.current?.setData(shiftVnSeries(d.nw_upper));
        midRef.current?.setData(shiftVnSeries(d.nw_mid));
        lowerRef.current?.setData(shiftVnSeries(d.nw_lower));
      }
    } catch (e) {
      console.error('Failed to load LINK klines', e);
    }
  };

  useEffect(() => {
    if (!chartWrapRef.current) return;
    const container = chartWrapRef.current;
    const chart = createChart(container, {
      layout: {
        background: { type: ColorType.Solid, color: '#0F141E' },
        textColor: '#9CA3AF',
      },
      grid: {
        vertLines: { color: '#1F2937' },
        horzLines: { color: '#1F2937' },
      },
      width: container.clientWidth,
      height: 420,
      timeScale: { timeVisible: true, secondsVisible: false },
      rightPriceScale: { borderColor: '#374151' },
    });

    const cSeries = chart.addSeries(CandlestickSeries, {
      upColor: '#10B981',
      downColor: '#EF4444',
      borderVisible: false,
      wickUpColor: '#10B981',
      wickDownColor: '#EF4444',
    });
    const uSeries = chart.addSeries(LineSeries, { color: '#FB7185', lineWidth: 2 });
    const mSeries = chart.addSeries(LineSeries, { color: '#FCD34D', lineWidth: 1, lineStyle: 2 });
    const lSeries = chart.addSeries(LineSeries, { color: '#34D399', lineWidth: 2 });

    chartRef.current = chart;
    candleRef.current = cSeries;
    upperRef.current = uSeries;
    midRef.current = mSeries;
    lowerRef.current = lSeries;

    const ro = new ResizeObserver(() => {
      if (container && chartRef.current) {
        chartRef.current.applyOptions({ width: container.clientWidth });
      }
    });
    ro.observe(container);

    fetchChart();
    const chartTimer = setInterval(fetchChart, 30000);
    return () => {
      clearInterval(chartTimer);
      ro.disconnect();
      chart.remove();
      chartRef.current = null;
    };
  }, []);

  useEffect(() => {
    fetchAll();
    const t = setInterval(fetchAll, 5000);
    return () => clearInterval(t);
  }, [loadedSettings]);

  // Draw open position Entry/SL/TP lines on chart
  useEffect(() => {
    const cs = candleRef.current;
    if (!cs) return;
    priceLinesRef.current.forEach((pl) => {
      try { cs.removePriceLine(pl); } catch { /* ignore */ }
    });
    priceLinesRef.current = [];
    const pos = data?.open_trade;
    if (!pos) return;
    priceLinesRef.current.push(
      cs.createPriceLine({ price: pos.entry_price, color: '#60A5FA', lineWidth: 1, title: `ENTRY ${pos.side}` }),
      cs.createPriceLine({ price: pos.stop_loss, color: '#EF4444', lineWidth: 1, lineStyle: 2, title: 'SL -2%' }),
      cs.createPriceLine({ price: pos.take_profit, color: '#10B981', lineWidth: 1, lineStyle: 2, title: 'TP +24%' })
    );
  }, [data?.open_trade?.id, data?.open_trade?.entry_price, data?.open_trade?.stop_loss, data?.open_trade?.take_profit]);

  const toggleRun = async () => {
    if (!data) return;
    if (!data.running && data.settings.execution_mode === 'LIVE') {
      if (!confirm('Xác nhận BẬT BOT LINK ở chế độ LIVE (đặt lệnh thật trên Binance)?')) return;
    }
    setBusy(true);
    try {
      const res = await axios.post(`${API}/${data.running ? 'stop' : 'start'}`);
      if (res.data?.status === 'error') alert(res.data.message);
      await fetchAll();
    } finally {
      setBusy(false);
    }
  };

  const handleSave = async () => {
    setBusy(true);
    try {
      const res = await axios.post(`${API}/settings`, {
        execution_mode: execMode,
        capital_mode: capMode,
        fixed_capital_usd: fixedUsd,
        allocation_pct: allocPct,
        risk_pct: riskPct,
        use_funding_filter: useFunding,
      });
      if (res.data?.status === 'error') {
        alert(res.data.message);
      } else {
        setSaveMsg('Đã lưu cài đặt LINK!');
        setTimeout(() => setSaveMsg(''), 3000);
        await fetchAll();
      }
    } finally {
      setBusy(false);
    }
  };

  const handleClosePos = async () => {
    if (!confirm('Xác nhận ĐÓNG vị thế LINKUSDT hiện tại và hủy SL/TP của riêng LINK?')) return;
    setBusy(true);
    try {
      const res = await axios.post(`${API}/close_position`);
      alert(res.data?.message || 'Đã đóng vị thế LINK!');
      await fetchAll();
    } finally {
      setBusy(false);
    }
  };

  const ind = data?.indicators || {};
  const openPos = data?.open_trade;
  const stats = data?.stats;
  const preview = data?.sizing_preview;

  return (
    <div className="space-y-5">
      {/* Header & Controls Strip */}
      <div className="bg-[#131823] border border-gray-800 rounded-xl p-4 flex flex-wrap items-center justify-between gap-4">
        <div>
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-lg font-bold text-white">Bot LINK/USDT 30m — NW(8, 3.0) + RSI(30/70) + Lọc Funding</h2>
            <span className={`px-2.5 py-0.5 rounded-full text-xs font-bold border ${
              data?.settings.execution_mode === 'LIVE'
                ? 'bg-rose-500/20 text-rose-300 border-rose-500/40'
                : 'bg-amber-500/20 text-amber-300 border-amber-500/40'
            }`}>
              {data?.settings.execution_mode === 'LIVE' ? '🚀 LIVE BINANCE' : '📝 PAPER'}
            </span>
            <span className={`px-2.5 py-0.5 rounded-full text-xs font-bold ${
              data?.running ? 'bg-emerald-500/20 text-emerald-300 border border-emerald-500/40' : 'bg-gray-700 text-gray-300'
            }`}>
              {data?.status || 'LOADING'}
            </span>
          </div>
          <p className="text-xs text-gray-400 mt-1">
            Độc lập hoàn toàn với SOL & XRP • SL cứng -2% (STOP_MARKET) / TP +24% (TAKE_PROFIT_MARKET) • Đòn bẩy Cross 20x
          </p>
        </div>
        <button
          disabled={busy || !data}
          onClick={toggleRun}
          className={`px-4 py-2 rounded-lg font-semibold text-sm text-white transition ${
            data?.running ? 'bg-rose-600 hover:bg-rose-500' : 'bg-emerald-600 hover:bg-emerald-500'
          }`}
        >
          {data?.running ? '⏸ Tạm Dừng Bot LINK' : '▶ Bật Bot LINK'}
        </button>
      </div>

      {/* Live Indicators & Funding Strip */}
      <div className="grid grid-cols-2 md:grid-cols-6 gap-3">
        <div className="bg-[#131823] border border-gray-800 rounded-xl p-3">
          <div className="text-xs text-gray-400">Giá LINK Live</div>
          <div className="text-lg font-bold font-mono text-white mt-1">
            {data?.mark_price ? `$${data.mark_price.toFixed(4)}` : '--'}
          </div>
          <div className="text-[11px] text-gray-500">Đóng 30m: {ind.close ? `$${ind.close}` : '--'}</div>
        </div>
        <div className="bg-[#131823] border border-gray-800 rounded-xl p-3">
          <div className="text-xs text-gray-400">Biên Nadaraya-Watson</div>
          <div className="text-sm font-semibold font-mono text-indigo-300 mt-1">
            {ind.nw_lower && ind.nw_upper ? `${ind.nw_lower} .. ${ind.nw_upper}` : '--'}
          </div>
          <div className="text-[11px] text-gray-500">h=8.0 • mult=3.0</div>
        </div>
        <div className="bg-[#131823] border border-gray-800 rounded-xl p-3">
          <div className="text-xs text-gray-400">RSI(14) 30m</div>
          <div className="text-lg font-bold font-mono text-white mt-1">
            {ind.rsi !== undefined && ind.rsi !== null ? ind.rsi.toFixed(2) : '--'}
          </div>
          <div className="text-[11px] text-gray-500">Long &lt;30 | Short &gt;70</div>
        </div>
        <div className="bg-[#131823] border border-gray-800 rounded-xl p-3">
          <div className="text-xs text-gray-400">Volume / SMA20</div>
          <div className="text-lg font-bold font-mono text-white mt-1">
            {ind.vol_ratio !== undefined && ind.vol_ratio !== null ? `${ind.vol_ratio.toFixed(2)}x` : '--'}
          </div>
          <div className="text-[11px] text-gray-500">Yêu cầu ≤ 2.40x</div>
        </div>
        <div className="bg-[#131823] border border-gray-800 rounded-xl p-3">
          <div className="text-xs text-gray-400">Funding 8h gần nhất</div>
          <div className="text-lg font-bold font-mono text-cyan-300 mt-1">
            {ind.funding_rate_pct !== undefined && ind.funding_rate_pct !== null
              ? `${ind.funding_rate_pct >= 0 ? '+' : ''}${ind.funding_rate_pct.toFixed(4)}%`
              : '--'}
          </div>
          <div className="text-[11px] mt-0.5">
            {!data?.settings.use_funding_filter ? (
              <span className="text-gray-400">Lọc đang TẮT</span>
            ) : (
              <>
                <span className={ind.funding_long_ok ? 'text-emerald-400' : 'text-rose-400'}>
                  L:{ind.funding_long_ok ? '✓' : '✕'}
                </span>
                {' | '}
                <span className={ind.funding_short_ok ? 'text-emerald-400' : 'text-rose-400'}>
                  S:{ind.funding_short_ok ? '✓' : '✕'}
                </span>
              </>
            )}
          </div>
        </div>
        <div className="bg-[#131823] border border-gray-800 rounded-xl p-3">
          <div className="text-xs text-gray-400">Tổng PnL (LINK)</div>
          <div className={`text-lg font-bold font-mono mt-1 ${(stats?.total_pnl_usd ?? 0) >= 0 ? 'text-emerald-400' : 'text-rose-400'}`}>
            {(stats?.total_pnl_usd ?? 0) >= 0 ? '+' : ''}${(stats?.total_pnl_usd ?? 0).toFixed(2)}
          </div>
          <div className="text-[11px] text-gray-500">
            {stats?.closed_count ?? 0} lệnh • {(stats?.total_r ?? 0) >= 0 ? '+' : ''}{stats?.total_r ?? 0}R
          </div>
        </div>
      </div>

      {/* Nick 2 Mirror Card */}
      <Account2Card apiPrefix="/api/link" />

      {/* Settings + Open Position */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
        <div className="bg-[#131823] border border-gray-800 rounded-xl p-4 lg:col-span-2 space-y-4">
          <div className="flex items-center justify-between">
            <h3 className="font-semibold text-white">Cấu Hình Riêng Bot LINK</h3>
            {saveMsg && <span className="text-xs text-emerald-400 font-medium">{saveMsg}</span>}
          </div>
          <div className="grid grid-cols-2 md:grid-cols-3 gap-3 text-sm">
            <div>
              <label className="block text-xs text-gray-400 mb-1">Chế độ</label>
              <select
                value={execMode}
                onChange={(e) => setExecMode(e.target.value as 'PAPER' | 'LIVE')}
                className="w-full bg-gray-900 border border-gray-700 rounded-lg px-2.5 py-2 text-white text-xs"
              >
                <option value="LIVE">🚀 LIVE (Binance thật)</option>
                <option value="PAPER">📝 PAPER (Giả lập)</option>
              </select>
            </div>
            <div>
              <label className="block text-xs text-gray-400 mb-1">Nguồn vốn (LIVE)</label>
              <select
                value={capMode}
                onChange={(e) => setCapMode(e.target.value as 'FIXED_USD' | 'ALLOC_PCT')}
                className="w-full bg-gray-900 border border-gray-700 rounded-lg px-2.5 py-2 text-white text-xs"
              >
                <option value="ALLOC_PCT">% Tổng ví Binance</option>
                <option value="FIXED_USD">Vốn cố định riêng ($)</option>
              </select>
            </div>
            <div>
              <label className="block text-xs text-gray-400 mb-1">% Phân bổ ví Binance</label>
              <input
                type="number"
                step="1"
                min="1"
                max="100"
                value={allocPct}
                onChange={(e) => setAllocPct(Number(e.target.value))}
                className="w-full bg-gray-900 border border-gray-700 rounded-lg px-2.5 py-2 text-white font-mono text-xs"
              />
            </div>
            <div>
              <label className="block text-xs text-gray-400 mb-1">Risk / lệnh (%)</label>
              <input
                type="number"
                step="0.1"
                min="0.5"
                max="30"
                value={riskPct}
                onChange={(e) => setRiskPct(Number(e.target.value))}
                className="w-full bg-gray-900 border border-gray-700 rounded-lg px-2.5 py-2 text-white font-mono text-xs"
              />
            </div>
            <div>
              <label className="block text-xs text-gray-400 mb-1">Vốn cố định ($)</label>
              <input
                type="number"
                step="50"
                min="10"
                value={fixedUsd}
                onChange={(e) => setFixedUsd(Number(e.target.value))}
                className="w-full bg-gray-900 border border-gray-700 rounded-lg px-2.5 py-2 text-white font-mono text-xs"
              />
            </div>
            <div className="flex flex-col justify-end">
              <label className="flex items-center gap-2 bg-gray-900 border border-gray-700 rounded-lg px-2.5 py-2 cursor-pointer">
                <input
                  type="checkbox"
                  checked={useFunding}
                  onChange={(e) => setUseFunding(e.target.checked)}
                  className="w-4 h-4 accent-indigo-500"
                />
                <span className="text-xs font-medium text-cyan-300">Bật Lọc Funding</span>
              </label>
            </div>
          </div>

          <div className="bg-gray-900/80 border border-gray-800 rounded-lg p-3 grid grid-cols-2 md:grid-cols-4 gap-3 text-xs">
            <div>
              <div className="text-gray-400">Vốn hiệu dụng LINK</div>
              <div className="font-bold font-mono text-white text-sm mt-0.5">
                ${(preview?.effective_capital_usd ?? 0).toLocaleString()}
              </div>
            </div>
            <div>
              <div className="text-gray-400">Rủi ro 1 lệnh (SL 2%)</div>
              <div className="font-bold font-mono text-amber-300 text-sm mt-0.5">
                ${(preview?.risk_per_trade_usd ?? 0).toLocaleString()}
              </div>
            </div>
            <div>
              <div className="text-gray-400">Size 1 lệnh (Notional)</div>
              <div className="font-bold font-mono text-indigo-300 text-sm mt-0.5">
                ${(preview?.notional_per_trade_usd ?? 0).toLocaleString()}
              </div>
            </div>
            <div>
              <div className="text-gray-400">Đòn bẩy thực (Equity)</div>
              <div className="font-bold font-mono text-emerald-300 text-sm mt-0.5">
                {preview?.effective_leverage ?? 0}x
              </div>
            </div>
          </div>

          <button
            disabled={busy}
            onClick={handleSave}
            className="px-4 py-2 rounded-lg bg-indigo-600 hover:bg-indigo-500 text-white text-xs font-semibold"
          >
            💾 Lưu Cài Đặt Bot LINK
          </button>
        </div>

        {/* Active Position Card */}
        <div className="bg-[#131823] border border-gray-800 rounded-xl p-4 flex flex-col justify-between space-y-3">
          <div>
            <div className="flex items-center justify-between mb-2">
              <h3 className="font-semibold text-white">Vị Thế Đang Mở (LINK)</h3>
              <span className={`text-xs px-2 py-0.5 rounded font-bold ${
                openPos
                  ? (openPos.side === 'LONG' ? 'bg-emerald-500/20 text-emerald-300' : 'bg-rose-500/20 text-rose-300')
                  : 'bg-gray-800 text-gray-400'
              }`}>
                {openPos ? `${openPos.mode} ${openPos.side}` : 'TRỐNG'}
              </span>
            </div>
            {openPos ? (
              <div className="text-xs text-gray-300 space-y-1.5 font-mono">
                <div className="flex justify-between">
                  <span className="text-gray-400">Entry → Mark:</span>
                  <span className="text-white">${openPos.entry_price} → ${openPos.mark_price}</span>
                </div>
                <div className="flex justify-between">
                  <span className="text-gray-400">SL (-2%) / TP (+24%):</span>
                  <span>
                    <span className="text-rose-400">${openPos.stop_loss}</span> /{' '}
                    <span className="text-emerald-400">${openPos.take_profit}</span>
                  </span>
                </div>
                <div className="flex justify-between">
                  <span className="text-gray-400">Size / Notional:</span>
                  <span className="text-white">{openPos.size} LINK (${openPos.notional_usd})</span>
                </div>
                <div className="flex justify-between pt-2 border-t border-gray-800 text-sm font-bold">
                  <span className="text-gray-400">uPnL:</span>
                  <span className={openPos.upnl_usd >= 0 ? 'text-emerald-400' : 'text-rose-400'}>
                    {openPos.upnl_usd >= 0 ? '+' : ''}${openPos.upnl_usd.toFixed(2)} ({openPos.upnl_r >= 0 ? '+' : ''}{openPos.upnl_r}R)
                  </span>
                </div>
              </div>
            ) : (
              <p className="text-xs text-gray-400">
                Chưa có lệnh LINK nào đang mở. Bot tự động quét đúng mỗi khi đóng nến 30m (:00 và :30).
              </p>
            )}
          </div>
          {openPos && (
            <button
              disabled={busy}
              onClick={handleClosePos}
              className="w-full py-2 rounded-lg bg-rose-700 hover:bg-rose-600 text-white text-xs font-semibold"
            >
              ✕ Đóng Vị Thế LINK Hiện Tại
            </button>
          )}
        </div>
      </div>

      {/* Chart */}
      <div className="bg-[#131823] border border-gray-800 rounded-xl p-4">
        <div className="flex flex-wrap items-center justify-between gap-2 mb-2">
          <h3 className="font-semibold text-white text-sm">Biểu Đồ LINK/USDT 30m (Giờ VN UTC+7) + Dải Nadaraya-Watson (h=8, mult=3.0)</h3>
          <div className="flex items-center gap-4 text-xs">
            <span className="text-rose-400">━ NW Upper</span>
            <span className="text-amber-300">━ NW Mid</span>
            <span className="text-emerald-400">━ NW Lower</span>
          </div>
        </div>
        <div ref={chartWrapRef} className="w-full h-[420px]" />
      </div>

      {/* Trades & Logs */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <div className="bg-[#131823] border border-gray-800 rounded-xl p-4">
          <h3 className="font-semibold text-white text-sm mb-3">Lịch Sử Lệnh Bot LINK</h3>
          <div className="overflow-x-auto max-h-72">
            <table className="w-full text-xs text-left">
              <thead className="text-gray-400 border-b border-gray-800">
                <tr>
                  <th className="py-2 pr-2">#</th>
                  <th className="py-2 pr-2">Mode</th>
                  <th className="py-2 pr-2">Chiều</th>
                  <th className="py-2 pr-2">Entry → Exit</th>
                  <th className="py-2 pr-2">PnL ($)</th>
                  <th className="py-2">Lý do</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-gray-800/60 font-mono">
                {trades.length === 0 ? (
                  <tr>
                    <td colSpan={6} className="py-6 text-center text-gray-500 font-sans">Chưa có lệnh nào</td>
                  </tr>
                ) : (
                  trades.map((t) => (
                    <tr key={t.id}>
                      <td className="py-2 pr-2 text-gray-500">#{t.id}</td>
                      <td className="py-2 pr-2">{t.mode}</td>
                      <td className={`py-2 pr-2 font-bold ${t.side === 'LONG' ? 'text-emerald-400' : 'text-rose-400'}`}>{t.side}</td>
                      <td className="py-2 pr-2">{t.entry_price} → {t.exit_price ?? '...'}</td>
                      <td className={`py-2 pr-2 font-bold ${(t.pnl_usd ?? 0) >= 0 ? 'text-emerald-400' : 'text-rose-400'}`}>
                        {t.pnl_usd !== null && t.pnl_usd !== undefined ? `${t.pnl_usd >= 0 ? '+' : ''}$${t.pnl_usd.toFixed(2)}` : '--'}
                      </td>
                      <td className="py-2 text-gray-400">{t.status === 'OPEN' ? 'OPEN' : (t.exit_reason || 'CLOSED')}</td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </div>

        <div className="bg-[#131823] border border-gray-800 rounded-xl p-4">
          <h3 className="font-semibold text-white text-sm mb-3">Nhật Ký Đóng Nến 30m (Bot LINK)</h3>
          <div className="space-y-1.5 text-xs font-mono max-h-72 overflow-y-auto text-gray-300">
            {logs.length === 0 ? (
              <div className="text-gray-500 font-sans">Chưa có log</div>
            ) : (
              logs.map((l) => (
                <div key={l.id} className="border-b border-gray-800/60 pb-1">
                  <span className="text-gray-500">[{formatVnTime(l.timestamp)}]</span>{' '}
                  <span className={l.level === 'ERROR' ? 'text-rose-400' : l.level === 'WARNING' ? 'text-amber-300' : 'text-gray-300'}>
                    {l.message}
                  </span>
                </div>
              ))
            )}
          </div>
        </div>
      </div>
    </div>
  );
};

export default LinkBotPanel;
