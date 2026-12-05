// The indicator library. Each definition is self-contained, so adding an
// indicator means adding one object here; the engine, menu, settings window,
// legends and panes all read these definitions and need no changes.
//
// Definition shape:
//   id, name, short            identity; short is what the legend shows
//   category                   trend | momentum | volatility | volume | polymarket
//   placement                  'overlay' (on the price pane) or 'pane' (own panel)
//   inputs                     [{key, label, type: int|float|source|select, default, min, max, options}]
//   plots                      [{key, title, type: line|histogram, color, width, style, when(p)}]  when: drawn only if true
//   levels                     [{key, title, input, color}]  horizontal lines whose price is an input
//   requires                   [] of 'volume' | 'ohlc' | 'complement' | 'book' | 'endDate' | 'trades'
//   warmup(p)                  bars needed before the first value exists
//   stable(p)                  bars after which a recursive value no longer depends on its seed
//   init(p, ctx) -> state      fresh streaming state (only steppers and plain data, so it clones)
//   step(s, bar, p, ctx)       -> {plotKey: number|null}
//   format                     'price' (cents) | 'number' | 'percent' | 'volume'

import { SMA, EMA, RMA, WMA, StDev, Extreme, Lag, isNum } from './core.js';

const SOURCES = ['close', 'open', 'high', 'low', 'hl2', 'hlc3', 'ohlc4'];
export function src(bar, key) {
  switch (key) {
    case 'open': return bar.open;
    case 'high': return bar.high;
    case 'low': return bar.low;
    case 'hl2': return (bar.high + bar.low) / 2;
    case 'hlc3': return (bar.high + bar.low + bar.close) / 3;
    case 'ohlc4': return (bar.open + bar.high + bar.low + bar.close) / 4;
    default: return bar.close;
  }
}
const vol = (bar) => (isNum(bar.volume) ? bar.volume : null);

const length = (d, label = 'Length') => ({ key: 'length', label, type: 'int', default: d, min: 1, max: 2000 });
const source = { key: 'source', label: 'Source', type: 'source', default: 'close', options: SOURCES };
const line = (key, title, color, extra = {}) => ({ key, title, type: 'line', color, width: 2, style: 'solid', ...extra });
const hist = (key, title, color, extra = {}) => ({ key, title, type: 'histogram', color, ...extra });

function maOf(type, n) {
  return type === 'EMA' ? new EMA(n) : type === 'WMA' ? new WMA(n) : type === 'RMA' ? new RMA(n) : new SMA(n);
}

export const INDICATORS = [
  // ---------------- Trend ----------------
  {
    id: 'sma', name: 'Simple Moving Average', short: 'SMA', category: 'trend', placement: 'overlay',
    inputs: [length(20), source], plots: [line('ma', 'SMA', '#f0b90b')], format: 'price',
    warmup: (p) => p.length, stable: (p) => p.length,
    init: (p) => ({ ma: new SMA(p.length) }),
    step: (s, b, p) => ({ ma: s.ma.next(src(b, p.source)) }),
  },
  {
    id: 'ema', name: 'Exponential Moving Average', short: 'EMA', category: 'trend', placement: 'overlay',
    inputs: [length(50), source], plots: [line('ma', 'EMA', '#2962ff')], format: 'price',
    warmup: (p) => p.length, stable: (p) => p.length * 3,
    init: (p) => ({ ma: new EMA(p.length) }),
    step: (s, b, p) => ({ ma: s.ma.next(src(b, p.source)) }),
  },
  {
    id: 'wma', name: 'Weighted Moving Average', short: 'WMA', category: 'trend', placement: 'overlay',
    inputs: [length(20), source], plots: [line('ma', 'WMA', '#e040fb')], format: 'price',
    warmup: (p) => p.length, stable: (p) => p.length,
    init: (p) => ({ ma: new WMA(p.length) }),
    step: (s, b, p) => ({ ma: s.ma.next(src(b, p.source)) }),
  },
  {
    id: 'bb', name: 'Bollinger Bands', short: 'BB', category: 'trend', placement: 'overlay',
    inputs: [length(20), source, { key: 'mult', label: 'StdDev', type: 'float', default: 2, min: 0.1, max: 10, step: 0.1 }],
    plots: [line('basis', 'Basis', '#ff6d00', { width: 1 }), line('upper', 'Upper', '#2196f3', { width: 1 }), line('lower', 'Lower', '#2196f3', { width: 1 })],
    format: 'price', warmup: (p) => p.length, stable: (p) => p.length,
    init: (p) => ({ ma: new SMA(p.length), sd: new StDev(p.length) }),
    step: (s, b, p) => {
      const x = src(b, p.source), m = s.ma.next(x), d = s.sd.next(x);
      if (m === null || d === null) return { basis: null, upper: null, lower: null };
      return { basis: m, upper: m + p.mult * d, lower: m - p.mult * d };
    },
  },
  {
    id: 'vwap', name: 'Volume Weighted Average Price', short: 'VWAP', category: 'trend', placement: 'overlay',
    inputs: [{ key: 'anchor', label: 'Anchor period', type: 'select', default: 'session', options: ['session', 'week', 'all'] }],
    plots: [line('vwap', 'VWAP', '#26c6da')], requires: ['volume'], format: 'price',
    warmup: () => 1, stable: () => 1,
    init: () => ({ key: null, pv: 0, v: 0 }),
    step: (s, b, p) => {
      // Real VWAP: sum(price x size) / sum(size) over actual Polymarket trades, reset each anchor period (UTC).
      if (!isNum(b.volume)) { s.key = null; s.pv = 0; s.v = 0; return { vwap: null }; }
      const day = Math.floor(b.time / 86400);
      const key = p.anchor === 'all' ? 0 : p.anchor === 'week' ? Math.floor((day + 3) / 7) : day;
      if (key !== s.key) { s.key = key; s.pv = 0; s.v = 0; }
      s.pv += b.pv || 0; s.v += b.volume;
      return { vwap: s.v > 0 ? s.pv / s.v : null };
    },
  },

  // ---------------- Momentum ----------------
  {
    id: 'rsi', name: 'Relative Strength Index', short: 'RSI', category: 'momentum', placement: 'pane',
    inputs: [length(14), source,
      { key: 'ob', label: 'Overbought', type: 'float', default: 70, min: 0, max: 100 },
      { key: 'os', label: 'Oversold', type: 'float', default: 30, min: 0, max: 100 }],
    plots: [line('rsi', 'RSI', '#7e57c2')], levels: [{ key: 'ob', title: 'Overbought', input: 'ob', color: '#787b86' }, { key: 'os', title: 'Oversold', input: 'os', color: '#787b86' }],
    format: 'number', range: [0, 100],
    warmup: (p) => p.length + 1, stable: (p) => p.length * 10,
    init: (p) => ({ prev: null, up: new RMA(p.length), dn: new RMA(p.length) }),
    step: (s, b, p) => {
      const x = src(b, p.source);
      if (s.prev === null) { s.prev = x; return { rsi: null }; }
      const ch = x - s.prev; s.prev = x;
      const u = s.up.next(Math.max(ch, 0)), d = s.dn.next(Math.max(-ch, 0));
      if (u === null || d === null) return { rsi: null };
      // A window with no movement at all has no defined RSI (TradingView prints 100 there); left empty.
      if (u === 0 && d === 0) return { rsi: null };
      if (d === 0) return { rsi: 100 };
      return { rsi: 100 - 100 / (1 + u / d) };
    },
  },
  {
    id: 'macd', name: 'Moving Average Convergence Divergence', short: 'MACD', category: 'momentum', placement: 'pane',
    inputs: [{ key: 'fast', label: 'Fast length', type: 'int', default: 12, min: 1, max: 500 },
      { key: 'slow', label: 'Slow length', type: 'int', default: 26, min: 1, max: 500 },
      { key: 'signal', label: 'Signal smoothing', type: 'int', default: 9, min: 1, max: 500 }, source],
    plots: [hist('hist', 'Histogram', '#26a69a', { colorDown: '#ef5350' }), line('macd', 'MACD', '#2962ff', { width: 1 }), line('sig', 'Signal', '#ff6d00', { width: 1 })],
    format: 'number',
    warmup: (p) => Math.max(p.fast, p.slow) + p.signal - 1, stable: (p) => Math.max(p.fast, p.slow) * 3 + p.signal * 3,
    init: (p) => ({ f: new EMA(p.fast), sl: new EMA(p.slow), sg: new EMA(p.signal) }),
    step: (s, b, p) => {
      const x = src(b, p.source), f = s.f.next(x), sl = s.sl.next(x);
      if (f === null || sl === null) return { macd: null, sig: null, hist: null };
      const m = f - sl, g = s.sg.next(m);
      return { macd: m, sig: g, hist: g === null ? null : m - g };
    },
  },
  {
    id: 'stoch', name: 'Stochastic Oscillator', short: 'Stoch', category: 'momentum', placement: 'pane',
    inputs: [{ key: 'k', label: '%K length', type: 'int', default: 14, min: 1, max: 500 },
      { key: 'smoothK', label: '%K smoothing', type: 'int', default: 1, min: 1, max: 100 },
      { key: 'd', label: '%D smoothing', type: 'int', default: 3, min: 1, max: 100 },
      { key: 'ob', label: 'Upper band', type: 'float', default: 80 }, { key: 'os', label: 'Lower band', type: 'float', default: 20 }],
    plots: [line('k', '%K', '#2962ff', { width: 1 }), line('d', '%D', '#ff6d00', { width: 1 })],
    levels: [{ key: 'ob', title: 'Upper', input: 'ob', color: '#787b86' }, { key: 'os', title: 'Lower', input: 'os', color: '#787b86' }],
    requires: ['ohlc'], format: 'number', range: [0, 100],
    warmup: (p) => p.k + p.smoothK + p.d - 2, stable: (p) => p.k + p.smoothK + p.d - 2,
    init: (p) => ({ hh: new Extreme(p.k, Math.max), ll: new Extreme(p.k, Math.min), sk: new SMA(p.smoothK), sd: new SMA(p.d) }),
    step: (s, b) => {
      const hh = s.hh.next(b.high), ll = s.ll.next(b.low);
      // A flat window (high == low) has no defined %K; it is left empty rather than invented.
      const raw = hh === null || ll === null || hh === ll ? null : (100 * (b.close - ll)) / (hh - ll);
      const k = s.sk.next(raw);
      return { k, d: s.sd.next(k) };
    },
  },
  {
    id: 'roc', name: 'Rate of Change', short: 'ROC', category: 'momentum', placement: 'pane',
    inputs: [length(9), source], plots: [line('roc', 'ROC', '#2962ff')], levels: [{ key: 'zero', title: 'Zero', value: 0, color: '#787b86' }],
    format: 'percent', warmup: (p) => p.length + 1, stable: (p) => p.length + 1,
    init: (p) => ({ lag: new Lag(p.length) }),
    step: (s, b, p) => { const x = src(b, p.source), o = s.lag.next(x); return { roc: o === null || o === 0 ? null : (100 * (x - o)) / o }; },
  },
  {
    id: 'mom', name: 'Momentum', short: 'Mom', category: 'momentum', placement: 'pane',
    inputs: [length(10), source], plots: [line('mom', 'Momentum', '#2962ff')], levels: [{ key: 'zero', title: 'Zero', value: 0, color: '#787b86' }],
    format: 'price', warmup: (p) => p.length + 1, stable: (p) => p.length + 1,
    init: (p) => ({ lag: new Lag(p.length) }),
    step: (s, b, p) => { const x = src(b, p.source), o = s.lag.next(x); return { mom: o === null ? null : x - o }; },
  },

  // ---------------- Volatility ----------------
  {
    id: 'atr', name: 'Average True Range', short: 'ATR', category: 'volatility', placement: 'pane',
    inputs: [length(14)], plots: [line('atr', 'ATR', '#b71c1c')], requires: ['ohlc'], format: 'price',
    warmup: (p) => p.length, stable: (p) => p.length * 10,
    init: (p) => ({ prev: null, rma: new RMA(p.length) }),
    step: (s, b) => {
      const tr = s.prev === null ? b.high - b.low : Math.max(b.high - b.low, Math.abs(b.high - s.prev), Math.abs(b.low - s.prev));
      s.prev = b.close;
      return { atr: s.rma.next(tr) };
    },
  },
  {
    id: 'hv', name: 'Historical Volatility', short: 'HV', category: 'volatility', placement: 'pane',
    inputs: [length(10)], plots: [line('hv', 'HV', '#2962ff')], format: 'percent',
    warmup: (p) => p.length + 1, stable: (p) => p.length + 1,
    init: (p) => ({ prev: null, sd: new StDev(p.length) }),
    step: (s, b, p, ctx) => {
      // Annualised stdev of log returns, 24/7 calendar (Polymarket never closes).
      const r = s.prev !== null && s.prev > 0 && b.close > 0 ? Math.log(b.close / s.prev) : null;
      s.prev = b.close;
      const d = s.sd.next(r);
      return { hv: d === null ? null : 100 * d * Math.sqrt(ctx.barsPerYear) };
    },
  },
  {
    id: 'bbw', name: 'Bollinger Band Width', short: 'BBW', category: 'volatility', placement: 'pane',
    inputs: [length(20), source, { key: 'mult', label: 'StdDev', type: 'float', default: 2, min: 0.1, max: 10, step: 0.1 }],
    plots: [line('bbw', 'BBW', '#2962ff')], format: 'number', warmup: (p) => p.length, stable: (p) => p.length,
    init: (p) => ({ ma: new SMA(p.length), sd: new StDev(p.length) }),
    step: (s, b, p) => {
      const x = src(b, p.source), m = s.ma.next(x), d = s.sd.next(x);
      return { bbw: m === null || d === null || m === 0 ? null : (2 * p.mult * d) / m };
    },
  },

  // ---------------- Volume (only from real Polymarket trades) ----------------
  {
    id: 'volume', name: 'Volume', short: 'Vol', category: 'volume', placement: 'pane',
    inputs: [{ key: 'maLength', label: 'MA length (0 = off)', type: 'int', default: 0, min: 0, max: 500 }],
    plots: [hist('vol', 'Volume', 'rgba(38,166,154,0.6)', { colorDown: 'rgba(239,83,80,0.6)' }), line('ma', 'Volume MA', '#2962ff', { width: 1, when: (p) => p.maLength > 0 })],
    requires: ['volume'], format: 'volume', warmup: () => 1, stable: () => 1,
    init: (p) => ({ ma: p.maLength > 0 ? new SMA(p.maLength) : null }),
    step: (s, b) => { const v = vol(b); return { vol: v, ma: s.ma ? s.ma.next(v) : null }; },
  },
  {
    id: 'volma', name: 'Volume Moving Average', short: 'Vol MA', category: 'volume', placement: 'pane',
    inputs: [length(20)], plots: [line('ma', 'Vol MA', '#2962ff')], requires: ['volume'], format: 'volume',
    warmup: (p) => p.length, stable: (p) => p.length,
    init: (p) => ({ ma: new SMA(p.length) }),
    step: (s, b) => ({ ma: s.ma.next(vol(b)) }),
  },
  {
    id: 'rvol', name: 'Relative Volume', short: 'RVOL', category: 'volume', placement: 'pane',
    inputs: [length(20)], plots: [hist('rvol', 'RVOL', 'rgba(41,98,255,0.6)')], levels: [{ key: 'one', title: '1x', value: 1, color: '#787b86' }],
    requires: ['volume'], format: 'number', warmup: (p) => p.length + 1, stable: (p) => p.length + 1,
    // Current bar's volume divided by the average of the n bars BEFORE it.
    init: (p) => ({ ma: new SMA(p.length), prevMa: null }),
    step: (s, b) => {
      const v = vol(b), prev = s.prevMa;
      s.prevMa = s.ma.next(v);
      return { rvol: v === null || prev === null || prev === 0 ? null : v / prev };
    },
  },
  {
    id: 'obv', name: 'On-Balance Volume', short: 'OBV', category: 'volume', placement: 'pane',
    inputs: [], plots: [line('obv', 'OBV', '#2962ff')], requires: ['volume'], format: 'volume',
    warmup: () => 1, stable: () => 1,
    init: () => ({ prev: null, obv: null }),
    step: (s, b) => {
      const v = vol(b);
      if (v === null) { s.prev = null; s.obv = null; return { obv: null }; } // restart after a coverage gap
      if (s.obv === null) s.obv = 0;
      else if (b.close > s.prev) s.obv += v;
      else if (b.close < s.prev) s.obv -= v;
      s.prev = b.close;
      return { obv: s.obv };
    },
  },

  // ---------------- Polymarket-specific ----------------
  {
    id: 'prob', name: 'Implied Probability', short: 'Prob', category: 'polymarket', placement: 'pane',
    inputs: [source], plots: [line('p', 'Probability', '#f0b90b')], levels: [{ key: 'half', title: '50%', value: 50, color: '#787b86' }],
    format: 'percent', range: [0, 100], warmup: () => 1, stable: () => 1,
    init: () => ({}), step: (s, b, p) => ({ p: 100 * src(b, p.source) }),
  },
  {
    id: 'pmom', name: 'Probability Momentum', short: 'P Mom', category: 'polymarket', placement: 'pane',
    inputs: [length(10)], plots: [line('pm', 'Δ pp', '#00bcd4')], levels: [{ key: 'zero', title: 'Zero', value: 0, color: '#787b86' }],
    format: 'pp', warmup: (p) => p.length + 1, stable: (p) => p.length + 1,
    init: (p) => ({ lag: new Lag(p.length) }),
    step: (s, b) => { const o = s.lag.next(b.close); return { pm: o === null ? null : 100 * (b.close - o) }; },
  },
  {
    id: 'proc', name: 'Probability Rate of Change', short: 'P ROC', category: 'polymarket', placement: 'pane',
    inputs: [length(10)], plots: [line('pr', 'pp / hour', '#ab47bc')], levels: [{ key: 'zero', title: 'Zero', value: 0, color: '#787b86' }],
    format: 'pph', warmup: (p) => p.length + 1, stable: (p) => p.length + 1,
    // Percentage points per hour, divided by the REAL time between the two bars, so a gap is not mistaken for speed.
    init: (p) => ({ lagP: new Lag(p.length), lagT: new Lag(p.length) }),
    step: (s, b) => {
      const op = s.lagP.next(b.close), ot = s.lagT.next(b.time);
      return { pr: op === null || b.time === ot ? null : (100 * (b.close - op)) / ((b.time - ot) / 3600) };
    },
  },
  {
    id: 'pacc', name: 'Probability Acceleration', short: 'P Accel', category: 'polymarket', placement: 'pane',
    inputs: [length(10)], plots: [hist('pa', 'Δ momentum (pp)', 'rgba(0,188,212,0.7)', { colorDown: 'rgba(239,83,80,0.7)' })],
    format: 'pp', warmup: (p) => 2 * p.length + 1, stable: (p) => 2 * p.length + 1,
    // Change in n-bar probability momentum over the last n bars (a second difference).
    init: (p) => ({ lag: new Lag(p.length), mlag: new Lag(p.length) }),
    step: (s, b) => {
      const o = s.lag.next(b.close), m = o === null ? null : 100 * (b.close - o), mo = s.mlag.next(m);
      return { pa: m === null || mo === null ? null : m - mo };
    },
  },
  {
    id: 'yesno', name: 'YES/NO Price Comparison', short: 'YES/NO', category: 'polymarket', placement: 'pane',
    inputs: [], requires: ['complement'],
    plots: [line('a', 'This outcome', '#26a69a'), line('b', 'Other outcome', '#ef5350'), line('sum', 'Sum', '#787b86', { width: 1, style: 'dashed' })],
    format: 'price', warmup: () => 1, stable: () => 1,
    init: () => ({}),
    step: (s, b) => ({ a: b.close, b: isNum(b.comp) ? b.comp : null, sum: isNum(b.comp) ? b.close + b.comp : null }),
  },
  {
    id: 'spread', name: 'Bid/Ask Spread', short: 'Spread', category: 'polymarket', placement: 'pane', live: true,
    inputs: [], requires: ['book'], plots: [line('sp', 'Spread (¢)', '#ff9800')], format: 'cents',
    warmup: () => 1, stable: () => 1, init: () => ({}),
    step: (s, b) => ({ sp: b.book && isNum(b.book.spread) ? 100 * b.book.spread : null }),
  },
  {
    id: 'obi', name: 'Order Book Imbalance', short: 'OBI', category: 'polymarket', placement: 'pane', live: true,
    inputs: [{ key: 'range', label: 'Depth range (¢ from mid)', type: 'float', default: 5, min: 0.1, max: 100 }],
    requires: ['book'], plots: [hist('obi', 'Imbalance', 'rgba(38,166,154,0.7)', { colorDown: 'rgba(239,83,80,0.7)' })],
    levels: [{ key: 'zero', title: 'Zero', value: 0, color: '#787b86' }], format: 'number', range: [-1, 1],
    warmup: () => 1, stable: () => 1, init: () => ({}),
    step: (s, b, p) => {
      const d = b.book && b.book.depth ? b.book.depth(p.range / 100) : null;
      return { obi: d && d.bid + d.ask > 0 ? (d.bid - d.ask) / (d.bid + d.ask) : null };
    },
  },
  {
    id: 'liq', name: 'Liquidity Changes', short: 'ΔLiq', category: 'polymarket', placement: 'pane', live: true,
    inputs: [length(5), { key: 'range', label: 'Depth range (¢ from mid)', type: 'float', default: 5, min: 0.1, max: 100 }],
    requires: ['book'], plots: [hist('dl', 'Δ depth %', 'rgba(41,98,255,0.7)', { colorDown: 'rgba(239,83,80,0.7)' })], format: 'percent',
    warmup: (p) => p.length + 1, stable: (p) => p.length + 1,
    init: (p) => ({ lag: new Lag(p.length) }),
    step: (s, b, p) => {
      const d = b.book && b.book.depth ? b.book.depth(p.range / 100) : null, tot = d ? d.bid + d.ask : null, o = s.lag.next(tot);
      return { dl: tot === null || o === null || o === 0 ? null : (100 * (tot - o)) / o };
    },
  },
  {
    id: 'depth', name: 'Market Depth', short: 'Depth', category: 'polymarket', placement: 'pane', live: true,
    inputs: [{ key: 'range', label: 'Depth range (¢ from mid)', type: 'float', default: 5, min: 0.1, max: 100 }],
    requires: ['book'], plots: [line('bid', 'Bid depth $', '#26a69a'), line('ask', 'Ask depth $', '#ef5350')], format: 'volume',
    warmup: () => 1, stable: () => 1, init: () => ({}),
    step: (s, b, p) => {
      const d = b.book && b.book.depth ? b.book.depth(p.range / 100) : null;
      return { bid: d ? d.bid : null, ask: d ? d.ask : null };
    },
  },
  {
    // Net dollars of single trades >= the minimum in each bar, + when the trade favors the charted outcome
    // (buying it, or selling the other one), - when it goes against it. Both outcomes' trades count.
    // A sell at p counts size x (1 - p), the cost of the same position bought on the other side (js/whales.js).
    id: 'wflow', name: 'Whale Flow', short: 'Whales', category: 'polymarket', placement: 'pane',
    inputs: [{ key: 'minUsd', label: 'Min trade size ($)', type: 'float', default: 500, min: 100, max: 1000000 },
      { key: 'cum', label: 'Show running total', type: 'select', default: 'no', options: ['no', 'yes'] }],
    requires: ['trades'],
    plots: [hist('net', 'Net whale $', 'rgba(38,166,154,0.75)', { colorDown: 'rgba(239,83,80,0.75)' }), line('cum', 'Running total', '#f0b90b', { width: 1, when: (p) => p.cum === 'yes' })],
    levels: [{ key: 'zero', title: 'Zero', value: 0, color: '#787b86' }], format: 'volume',
    warmup: () => 1, stable: () => 1,
    init: () => ({ cum: 0 }),
    step: (s, b, p) => {
      if (!Array.isArray(b.flow)) return { net: null, cum: null };
      let net = 0;
      for (const v of b.flow) if (Math.abs(v) >= p.minUsd) net += v;
      s.cum += net;
      return { net, cum: s.cum };
    },
  },
  {
    id: 'ttr', name: 'Time to Resolution', short: 'TTR', category: 'polymarket', placement: 'pane',
    inputs: [{ key: 'unit', label: 'Unit', type: 'select', default: 'days', options: ['hours', 'days'] }],
    requires: ['endDate'], plots: [line('t', 'Time left', '#90a4ae')], format: 'number',
    warmup: () => 1, stable: () => 1, init: () => ({}),
    step: (s, b, p, ctx) => {
      const h = (ctx.endTs - b.time) / 3600;
      return { t: p.unit === 'hours' ? h : h / 24 };
    },
  },
];

export const CATEGORIES = [
  { id: 'trend', label: 'Trend' }, { id: 'momentum', label: 'Momentum' }, { id: 'volatility', label: 'Volatility' },
  { id: 'volume', label: 'Volume' }, { id: 'polymarket', label: 'Polymarket' }, { id: 'custom', label: 'Custom' },
];

const BY_ID = new Map(INDICATORS.map((d) => [d.id, d]));
export const getIndicator = (id) => BY_ID.get(id);

// Register an indicator at runtime (the "custom" category). Same shape as above.
export function registerIndicator(def) {
  if (BY_ID.has(def.id)) throw new Error(`indicator ${def.id} already exists`);
  INDICATORS.push({ category: 'custom', ...def }); BY_ID.set(def.id, INDICATORS[INDICATORS.length - 1]);
}

export function defaultParams(def) {
  const p = {};
  for (const i of def.inputs) p[i.key] = i.default;
  return p;
}
export function defaultStyles(def) {
  const s = {};
  for (const pl of def.plots) s[pl.key] = { color: pl.color, colorDown: pl.colorDown, width: pl.width ?? 2, style: pl.style ?? 'solid', visible: true };
  for (const lv of def.levels || []) s['level:' + lv.key] = { color: lv.color, width: 1, style: 'dashed', visible: true };
  return s;
}

// "RSI (14)", "MACD (12, 26, 9)" — numeric inputs only, like TradingView's legend.
export function paramLabel(def, p) {
  // Thresholds are not shown, nor an optional length switched off (0), as in TradingView.
  const nums = def.inputs.filter((i) => (i.type === 'int' || i.type === 'float') && !['ob', 'os'].includes(i.key) && !(i.min === 0 && p[i.key] === 0)).map((i) => p[i.key]);
  const srcIn = def.inputs.find((i) => i.type === 'source');
  if (srcIn && p.source && p.source !== 'close') nums.push(p.source);
  return nums.length ? `(${nums.join(', ')})` : '';
}
