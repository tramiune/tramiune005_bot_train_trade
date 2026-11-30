export function calculateEMA(data: any[], period: number, key: string = 'close') {
    if (data.length === 0) return [];
    const k = 2 / (period + 1);
    const emaData = [];
    let sum = 0;
    for (let i = 0; i < Math.min(period, data.length); i++) {
        sum += data[i][key];
    }
    if (data.length < period) return [];
    let currentEma = sum / period;
    emaData.push({ time: data[period - 1].time, value: currentEma });
    for (let i = period; i < data.length; i++) {
        currentEma = (data[i][key] - currentEma) * k + currentEma;
        emaData.push({ time: data[i].time, value: currentEma });
    }
    return emaData;
}

export function calculateSMA(data: any[], period: number, key: string = 'close') {
    if (data.length < period) return [];
    const smaData = [];
    for (let i = period - 1; i < data.length; i++) {
        let sum = 0;
        for (let j = 0; j < period; j++) {
            sum += data[i - j][key];
        }
        smaData.push({ time: data[i].time, value: sum / period });
    }
    return smaData;
}

export function calculateBB(data: any[], period: number = 20, stdDevMult: number = 2.0) {
    if (data.length < period) return { upper: [], lower: [], mid: [] };
    const upper = [];
    const lower = [];
    const mid = [];
    
    for (let i = period - 1; i < data.length; i++) {
        let sum = 0;
        for (let j = 0; j < period; j++) {
            sum += data[i - j].close;
        }
        const mean = sum / period;
        
        let sumSq = 0;
        for (let j = 0; j < period; j++) {
            const diff = data[i - j].close - mean;
            sumSq += diff * diff;
        }
        const stdDev = Math.sqrt(sumSq / period);
        
        mid.push({ time: data[i].time, value: mean });
        upper.push({ time: data[i].time, value: mean + (stdDev * stdDevMult) });
        lower.push({ time: data[i].time, value: mean - (stdDev * stdDevMult) });
    }
    return { upper, lower, mid };
}

export function calculateATR(data: any[], period: number = 20) {
    if (data.length < 2) return [];
    const atrData = [];
    let trSum = 0;
    const trValues = [];
    
    // First TR requires prev close, so i=0 doesn't have TR
    for (let i = 1; i < data.length; i++) {
        const high = data[i].high;
        const low = data[i].low;
        const prevClose = data[i-1].close;
        
        const tr1 = high - low;
        const tr2 = Math.abs(high - prevClose);
        const tr3 = Math.abs(low - prevClose);
        const tr = Math.max(tr1, tr2, tr3);
        trValues.push(tr);
    }
    
    // Initial ATR is simple average of first 'period' TRs
    if (trValues.length < period) return [];
    
    for (let i = 0; i < period; i++) {
        trSum += trValues[i];
    }
    let currentAtr = trSum / period;
    // atrData matches data[period] (which is index period)
    atrData.push({ time: data[period].time, value: currentAtr });
    
    for (let i = period; i < trValues.length; i++) {
        // SMA of TR for Keltner Channel in this specific strategy
        // Wait, strategy uses rolling mean or Wilder's moving average?
        // df['atr'] = df['tr'].rolling(window=period).mean() -> It's SMA of TR!
        let sum = 0;
        for (let j = 0; j < period; j++) {
            sum += trValues[i - j];
        }
        currentAtr = sum / period;
        atrData.push({ time: data[i+1].time, value: currentAtr });
    }
    
    return atrData;
}

export function calculateKC(data: any[], period: number = 20, mult: number = 1.5) {
    const sma = calculateSMA(data, period, 'close');
    const atr = calculateATR(data, period);
    
    if (sma.length === 0 || atr.length === 0) return { upper: [], lower: [], mid: [] };
    
    const upper = [];
    const lower = [];
    
    // Find intersection of times
    const smaMap = new Map(sma.map(item => [item.time, item.value]));
    
    for (const atrItem of atr) {
        if (smaMap.has(atrItem.time)) {
            const mean = smaMap.get(atrItem.time)!;
            upper.push({ time: atrItem.time, value: mean + (mult * atrItem.value) });
            lower.push({ time: atrItem.time, value: mean - (mult * atrItem.value) });
        }
    }
    
    return { upper, lower, mid: sma };
}

export function calculateNadarayaWatson(data: any[], h: number = 8.0, mult: number = 3.0) {
    if (data.length < 30) return { upper: [], lower: [], baseline: [] };
    
    const n = data.length;
    const windowSize = 500;
    const weights = new Float64Array(windowSize);
    const twoH2 = 2 * h * h;
    for (let k = 0; k < windowSize; k++) {
        weights[k] = Math.exp(-(k * k) / twoH2);
    }
    
    const out = new Float64Array(n);
    const absDiff = new Float64Array(n);
    
    for (let i = 0; i < n; i++) {
        let sum = 0;
        let wSum = 0;
        const maxK = Math.min(i, windowSize - 1);
        for (let k = 0; k <= maxK; k++) {
            sum += data[i - k].close * weights[k];
            wSum += weights[k];
        }
        out[i] = sum / wSum;
        absDiff[i] = Math.abs(data[i].close - out[i]);
    }
    
    const upper: any[] = [];
    const lower: any[] = [];
    const baseline: any[] = [];
    
    let rollingDiffSum = 0;
    for (let i = 0; i < n; i++) {
        rollingDiffSum += absDiff[i];
        if (i >= windowSize) {
            rollingDiffSum -= absDiff[i - windowSize];
        }
        
        if (i >= 30) {
            const count = Math.min(i + 1, windowSize);
            const mae = (rollingDiffSum / count) * mult;
            const time = data[i].time;
            baseline.push({ time, value: out[i] });
            upper.push({ time, value: out[i] + mae });
            lower.push({ time, value: out[i] - mae });
        }
    }
    
    return { upper, lower, baseline };
}

export function calculateSupertrend(data: any[], period: number = 17, mult: number = 4.4) {
    if (data.length < period + 2) return { supertrend: [] };
    
    const n = data.length;
    const tr = new Float64Array(n);
    tr[0] = data[0].high - data[0].low;
    for (let i = 1; i < n; i++) {
        const hl = data[i].high - data[i].low;
        const hc = Math.abs(data[i].high - data[i - 1].close);
        const lc = Math.abs(data[i].low - data[i - 1].close);
        tr[i] = Math.max(hl, hc, lc);
    }
    
    const atr = new Float64Array(n);
    atr[0] = tr[0];
    for (let i = 1; i < n; i++) {
        atr[i] = (atr[i - 1] * (period - 1) + tr[i]) / period;
    }
    
    const finalUb = new Float64Array(n);
    const finalLb = new Float64Array(n);
    const trend = new Int8Array(n);
    trend.fill(1);
    
    for (let i = 1; i < n; i++) {
        const hl2 = (data[i].high + data[i].low) / 2;
        const basicUb = hl2 + mult * atr[i];
        const basicLb = hl2 - mult * atr[i];
        
        if (basicUb < finalUb[i - 1] || data[i - 1].close > finalUb[i - 1]) {
            finalUb[i] = basicUb;
        } else {
            finalUb[i] = finalUb[i - 1];
        }
        
        if (basicLb > finalLb[i - 1] || data[i - 1].close < finalLb[i - 1]) {
            finalLb[i] = basicLb;
        } else {
            finalLb[i] = finalLb[i - 1];
        }
        
        if (trend[i - 1] === 1 && data[i].close < finalLb[i]) {
            trend[i] = -1;
        } else if (trend[i - 1] === -1 && data[i].close > finalUb[i]) {
            trend[i] = 1;
        } else {
            trend[i] = trend[i - 1];
        }
    }
    
    const supertrend: any[] = [];
    for (let i = period; i < n; i++) {
        supertrend.push({
            time: data[i].time,
            value: trend[i] === 1 ? finalLb[i] : finalUb[i],
            color: trend[i] === 1 ? '#22c55e' : '#ef4444'
        });
    }
    
    return { supertrend };
}

export function calculatePineRSI(closes: number[], n: number = 14): Float64Array {
    const len = closes.length;
    const out = new Float64Array(len);
    out.fill(NaN);
    if (len <= n) return out;
    
    let sumUp = 0;
    let sumDn = 0;
    for (let i = 1; i <= n; i++) {
        const diff = closes[i] - closes[i - 1];
        if (diff > 0) sumUp += diff;
        else sumDn += -diff;
    }
    
    let au = sumUp / n;
    let ad = sumDn / n;
    out[n] = ad === 0 ? 100 : 100 - 100 / (1 + au / ad);
    
    for (let i = n + 1; i < len; i++) {
        const diff = closes[i] - closes[i - 1];
        const up = diff > 0 ? diff : 0;
        const dn = diff < 0 ? -diff : 0;
        au = (au * (n - 1) + up) / n;
        ad = (ad * (n - 1) + dn) / n;
        out[i] = ad === 0 ? 100 : 100 - 100 / (1 + au / ad);
    }
    return out;
}

export interface StrategyTrade {
    time: number;
    side: 'LONG' | 'SHORT';
    entry: number;
    sl: number;
    tp: number;
    tp2?: number;
    exit_time?: number;
    exit_price?: number;
    pnl?: number;
}

export function detectStrategyTrades(candles: any[], symbol: string): StrategyTrade[] {
    if (!candles || candles.length < 50) return [];
    const n = candles.length;
    const trades: StrategyTrade[] = [];
    
    if (symbol === 'XRPUSDT') {
        if (n < 50) return [];
        const closes = candles.map(c => c.close);
        const nw = calculateNadarayaWatson(candles, 8.0, 3.0);
        if (nw.lower.length === 0) return [];
        
        const lowerMap = new Map<number, number>();
        const upperMap = new Map<number, number>();
        for (const item of nw.lower) lowerMap.set(item.time, item.value);
        for (const item of nw.upper) upperMap.set(item.time, item.value);
        
        const rsi = calculatePineRSI(closes, 14);
        
        const volSMA = new Float64Array(n);
        const atrPct14 = new Float64Array(n);
        let volSum = 0;
        let rngSum = 0;
        for (let i = 0; i < n; i++) {
            volSum += candles[i].volume;
            if (i >= 20) {
                volSum -= candles[i - 20].volume;
                volSMA[i] = volSum / 20;
            } else {
                volSMA[i] = volSum / (i + 1);
            }
            const rngPct = candles[i].close > 0 ? ((candles[i].high - candles[i].low) / candles[i].close) * 100 : 0;
            rngSum += rngPct;
            if (i >= 14) {
                const oldRng = candles[i - 14].close > 0 ? ((candles[i - 14].high - candles[i - 14].low) / candles[i - 14].close) * 100 : 0;
                rngSum -= oldRng;
                atrPct14[i] = rngSum / 14;
            } else {
                atrPct14[i] = rngSum / (i + 1);
            }
        }
        
        let lastExitIdx = 0;
        for (let i = 35; i < n; i++) {
            if (i <= lastExitIdx) continue;
            
            const prevTime = candles[i - 1].time;
            const curTime = candles[i].time;
            const prevLower = lowerMap.get(prevTime);
            const curLower = lowerMap.get(curTime);
            const prevUpper = upperMap.get(prevTime);
            const curUpper = upperMap.get(curTime);
            
            if (curLower === undefined || prevLower === undefined || curUpper === undefined || prevUpper === undefined) continue;
            
            const crossDn = candles[i].close < curLower && candles[i - 1].close >= prevLower;
            const crossUp = candles[i].close > curUpper && candles[i - 1].close <= prevUpper;
            const volOk = candles[i].volume <= volSMA[i] * 2.4;
            const atrOk = atrPct14[i] <= 1.00;
            
            let side: 'LONG' | 'SHORT' | null = null;
            if (crossDn && rsi[i] < 20 && volOk && atrOk) side = 'LONG';
            else if (crossUp && rsi[i] > 80 && volOk && atrOk) side = 'SHORT';
            
            if (side) {
                const entry = candles[i].close;
                const initSl = side === 'LONG' ? entry * (1 - 0.0055) : entry * (1 + 0.0055);
                const beTrig = side === 'LONG' ? entry * (1 + 0.060) : entry * (1 - 0.060);
                const beSl = side === 'LONG' ? entry * (1 + 0.0020) : entry * (1 - 0.0020);
                const tp1 = side === 'LONG' ? entry * (1 + 0.179) : entry * (1 - 0.179);
                const lockSl = side === 'LONG' ? entry * (1 + 0.150) : entry * (1 - 0.150);
                const tp2 = side === 'LONG' ? entry * (1 + 0.340) : entry * (1 - 0.340);
                
                let curSl = initSl;
                let stage = 0; // 0: initial, 1: BE (+0.20%), 2: TP1 hit & locked (+15.0%)
                let exitTime: number | undefined = undefined;
                let exitPrice: number | undefined = undefined;
                let pnl = 0;
                
                for (let j = i + 1; j < n; j++) {
                    const hi = candles[j].high;
                    const lo = candles[j].low;
                    if (side === 'LONG') {
                        if (lo <= curSl) {
                            exitTime = candles[j].time;
                            exitPrice = curSl;
                            pnl = stage === 2 ? 1 : (stage === 1 ? 0.2 : -1);
                            lastExitIdx = j;
                            break;
                        }
                        if (stage < 2 && hi >= tp1) {
                            stage = 2;
                            curSl = lockSl;
                        } else if (stage === 0 && hi >= beTrig) {
                            stage = 1;
                            curSl = beSl;
                        }
                        if (stage === 2 && hi >= tp2) {
                            exitTime = candles[j].time;
                            exitPrice = tp2;
                            pnl = 2;
                            lastExitIdx = j;
                            break;
                        }
                    } else {
                        if (hi >= curSl) {
                            exitTime = candles[j].time;
                            exitPrice = curSl;
                            pnl = stage === 2 ? 1 : (stage === 1 ? 0.2 : -1);
                            lastExitIdx = j;
                            break;
                        }
                        if (stage < 2 && lo <= tp1) {
                            stage = 2;
                            curSl = lockSl;
                        } else if (stage === 0 && lo <= beTrig) {
                            stage = 1;
                            curSl = beSl;
                        }
                        if (stage === 2 && lo <= tp2) {
                            exitTime = candles[j].time;
                            exitPrice = tp2;
                            pnl = 2;
                            lastExitIdx = j;
                            break;
                        }
                    }
                }
                
                trades.push({
                    time: curTime,
                    side,
                    entry,
                    sl: initSl,
                    tp: tp1,
                    tp2,
                    exit_time: exitTime,
                    exit_price: exitPrice,
                    pnl
                });
            }
        }
    } else if (symbol === 'SOLUSDT') {
        const period = 17;
        const mult = 4.4;
        const tr = new Float64Array(n);
        tr[0] = candles[0].high - candles[0].low;
        for (let i = 1; i < n; i++) {
            const hl = candles[i].high - candles[i].low;
            const hc = Math.abs(candles[i].high - candles[i - 1].close);
            const lc = Math.abs(candles[i].low - candles[i - 1].close);
            tr[i] = Math.max(hl, hc, lc);
        }
        
        const atr = new Float64Array(n);
        atr[0] = tr[0];
        for (let i = 1; i < n; i++) {
            atr[i] = (atr[i - 1] * (period - 1) + tr[i]) / period;
        }
        
        const finalUb = new Float64Array(n);
        const finalLb = new Float64Array(n);
        const trend = new Int8Array(n);
        trend.fill(1);
        
        for (let i = 1; i < n; i++) {
            const hl2 = (candles[i].high + candles[i].low) / 2;
            const basicUb = hl2 + mult * atr[i];
            const basicLb = hl2 - mult * atr[i];
            
            if (basicUb < finalUb[i - 1] || candles[i - 1].close > finalUb[i - 1]) finalUb[i] = basicUb;
            else finalUb[i] = finalUb[i - 1];
            
            if (basicLb > finalLb[i - 1] || candles[i - 1].close < finalLb[i - 1]) finalLb[i] = basicLb;
            else finalLb[i] = finalLb[i - 1];
            
            if (trend[i - 1] === 1 && candles[i].close < finalLb[i]) trend[i] = -1;
            else if (trend[i - 1] === -1 && candles[i].close > finalUb[i]) trend[i] = 1;
            else trend[i] = trend[i - 1];
        }
        
        // Always-In-The-Market Sequential Loop (Zero Gaps)
        let currentTrade: StrategyTrade | null = null;
        
        for (let i = period + 1; i < n; i++) {
            const isFlip = trend[i] !== trend[i - 1];
            
            if (isFlip) {
                // 1. Close current active trade if exists
                if (currentTrade) {
                    const exitPrice = candles[i].close;
                    currentTrade.exit_time = candles[i].time;
                    currentTrade.exit_price = exitPrice;
                    if (currentTrade.side === 'LONG') {
                        currentTrade.pnl = ((exitPrice - currentTrade.entry) / currentTrade.entry) * 100;
                    } else {
                        currentTrade.pnl = ((currentTrade.entry - exitPrice) / currentTrade.entry) * 100;
                    }
                    trades.push(currentTrade);
                }
                
                // 2. Open new opposite trade immediately at the exact same candle
                const entry = candles[i].close;
                const side = trend[i] === 1 ? 'LONG' : 'SHORT';
                const sl = side === 'LONG' ? (finalLb[i] || entry * 0.957) : (finalUb[i] || entry * 1.043);
                const tp = side === 'LONG' ? entry * 1.172 : entry * 0.828;
                
                currentTrade = {
                    time: candles[i].time,
                    side,
                    entry,
                    sl,
                    tp,
                    exit_time: undefined,
                    exit_price: undefined,
                    pnl: 0
                };
            }
        }
        
        // Add the currently active open trade (running to current candle)
        if (currentTrade) {
            const curPrice = candles[n - 1].close;
            if (currentTrade.side === 'LONG') {
                currentTrade.pnl = ((curPrice - currentTrade.entry) / currentTrade.entry) * 100;
            } else {
                currentTrade.pnl = ((currentTrade.entry - curPrice) / currentTrade.entry) * 100;
            }
            trades.push(currentTrade);
        }
    }
    
    return trades;
}
