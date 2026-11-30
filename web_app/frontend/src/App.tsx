import { useState } from 'react';
import ChartWidget from './components/ChartWidget';
import ControlPanel from './components/ControlPanel';
import TradeHistory from './components/TradeHistory';
import VirtualWalletBar from './components/VirtualWalletBar';
import LinkBotPanel from './components/LinkBotPanel';
import Account2Card from './components/Account2Card';
import { Activity } from 'lucide-react';

function App() {
  const [activeTab, setActiveTab] = useState('XRPUSDT');
  const [focusedTrade, setFocusedTrade] = useState<any>(null);
  const isLink = activeTab === 'LINKUSDT';

  return (
    <div className="min-h-screen bg-[#0B0E14] text-gray-200 font-sans p-4 md:p-6">
      <div className="max-w-7xl mx-auto space-y-6">
        <header className="flex flex-wrap items-center justify-between gap-2 border-b border-gray-800 pb-4">
          <div className="flex items-center space-x-3">
            <div className="p-2 bg-blue-600 rounded-lg">
              <Activity className="w-6 h-6 text-white" />
            </div>
            <h1 className="text-xl md:text-2xl font-bold text-white tracking-wide">Quant Command Center</h1>
          </div>
          <div className="text-xs md:text-sm font-mono text-gray-500">
            v2.0 | Quant 3-Bot (SOL 4H • XRP 5m • LINK 30m)
          </div>
        </header>

        <div className="space-y-6">
          <VirtualWalletBar activeSymbol={activeTab} onSelectSymbol={(sym) => setActiveTab(sym)} />

          <div className="flex flex-wrap gap-2">
            {[
              { id: 'XRPUSDT', label: 'XRP (5m Bắt Đáy)' },
              { id: 'SOLUSDT', label: 'SOL (4H Cưỡi Sóng)' },
              { id: 'LINKUSDT', label: 'LINK (30m Funding)' },
            ].map((tab) => (
              <button
                key={tab.id}
                onClick={() => setActiveTab(tab.id)}
                className={`px-4 py-2 rounded-md font-semibold text-sm transition-colors ${
                  activeTab === tab.id
                    ? tab.id === 'LINKUSDT'
                      ? 'bg-indigo-600 text-white'
                      : 'bg-blue-600 text-white'
                    : 'bg-gray-800 text-gray-400 hover:bg-gray-700'
                }`}
              >
                {tab.label}
              </button>
            ))}
          </div>

          {isLink ? (
            <LinkBotPanel />
          ) : (
            <>
              <ControlPanel symbol={activeTab} />
              <Account2Card apiPrefix={activeTab === 'XRPUSDT' ? '/api/xrp' : '/api/sol'} />
              <div className="w-full">
                <ChartWidget symbol={activeTab} focusedTrade={focusedTrade} />
              </div>
              <div className="mt-8">
                <TradeHistory onTradeClick={(trade: any) => setFocusedTrade(trade)} focusedTrade={focusedTrade} symbol={activeTab} />
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  );
}

export default App;
