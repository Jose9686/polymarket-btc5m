// Turning Polymarket observations into chart bars.
//
// THE AGGREGATION METHOD (also in app/README.md):
// - Polymarket's CLOB /prices-history returns timestamped price samples {t, p}, one
//   per `fidelity` minutes. It has no OHLC and no volume.
// - A bar of timeframe T covers [k*T, (k+1)*T) in UTC. Its open is the first sample in
//   that interval, close the last, high/low the max/min of the samples, and n the
//   number of samples. Highs and lows are therefore the extremes of the SAMPLES, not of
//   every trade; with one sample per bar, open = high = low = close.
// - An interval with no sample produces NO bar. Gaps are never filled or interpolated,
//   so an EMA(50) on 5-minute bars is 50 five-minute bars that actually had a price.
// - Volume comes only from real trade executions (data-api /trades). A bar inside the
//   span the trade history covers gets the summed size (0 when nothing traded); a bar
//   before that span gets volume = null ("unknown"), never 0.
// - Tick mode: one bar per real trade, in order, nothing aggregated.

export const TIMEFRAMES = [
  { id: 'tick', label: 'Tick', sec: 0, fidelity: null },
  { id: '1m', label: '1m', sec: 60, fidelity: 1 },
  { id: '5m', label: '5m', sec: 300, fidelity: 1 },
  { id: '15m', label: '15m', sec: 900, fidelity: 1 },
  { id: '30m', label: '30m', sec: 1800, fidelity: 5 },
  { id: '1h', label: '1H', sec: 3600, fidelity: 5 },
  { id: '4h', label: '4H', sec: 14400, fidelity: 15 },
  { id: '1d', label: '1D', sec: 86400, fidelity: 60 },
];
export const tfById = (id) => TIMEFRAMES.find((t) => t.id === id) || TIMEFRAMES[2];
export const SECONDS_PER_YEAR = 365 * 86400;

const bucket = (t, sec) => Math.floor(t / sec) * sec;

// Sort, drop invalid values and exact duplicate timestamps (keep the last).
export function cleanSamples(samples) {
  const ok = samples.filter((s) => Number.isFinite(s.t) && Number.isFinite(s.p) && s.p >= 0 && s.p <= 1);
  ok.sort((a, b) => a.t - b.t);
  const out = [];
  for (const s of ok) {
    if (out.length && out[out.length - 1].t === s.t) out[out.length - 1] = s;
    else out.push(s);
  }
  return out;
}

export function samplesToBars(samples, sec) {
  const bars = [];
  let cur = null;
  for (const s of samples) {
    const b = bucket(s.t, sec);
    if (!cur || cur.time !== b) {
      cur = { time: b, open: s.p, high: s.p, low: s.p, close: s.p, n: 1, lastT: s.t };
      bars.push(cur);
    } else {
      if (s.p > cur.high) cur.high = s.p;
      if (s.p < cur.low) cur.low = s.p;
      cur.close = s.p; cur.n++; cur.lastT = s.t;
    }
  }
  return bars;
}

// trades: [{t, price, size}] for the selected outcome only. coverageStart: earliest time the
// fetched trade history is complete from (null = no trade history at all).
export function attachVolume(bars, trades, sec, coverageStart) {
  let j = 0;
  const sorted = trades.slice().sort((a, b) => a.t - b.t);
  for (const bar of bars) {
    if (coverageStart === null || coverageStart === undefined || bar.time < coverageStart) { bar.volume = null; bar.pv = null; continue; }
    let v = 0, pv = 0;
    while (j < sorted.length && sorted[j].t < bar.time) j++;
    let k = j;
    while (k < sorted.length && sorted[k].t < bar.time + sec) { v += sorted[k].size; pv += sorted[k].price * sorted[k].size; k++; }
    bar.volume = v; bar.pv = pv;
  }
  return bars;
}

export function tradesToTickBars(trades) {
  return trades.slice().sort((a, b) => a.t - b.t || (a.seq ?? 0) - (b.seq ?? 0)).map((tr) => ({
    time: tr.t, open: tr.price, high: tr.price, low: tr.price, close: tr.price, n: 1,
    volume: tr.size, pv: tr.price * tr.size, side: tr.side,
  }));
}

// Put the other outcome's close on each bar that shares its interval (no carry-forward).
export function attachComplement(bars, compBars) {
  const m = new Map(compBars.map((b) => [b.time, b.close]));
  for (const b of bars) b.comp = m.has(b.time) ? m.get(b.time) : null;
  return bars;
}

// Apply one live observation to the bar array. Returns 'update' | 'append' | 'stale'.
// A tick older than the forming bar is ignored (it would rewrite a finished bar).
export function applyPrice(bars, sec, t, p) {
  const b = bucket(t, sec), last = bars[bars.length - 1];
  if (last && b < last.time) return 'stale';
  if (last && b === last.time) {
    if (t < last.lastT) return 'stale';
    if (p > last.high) last.high = p;
    if (p < last.low) last.low = p;
    last.close = p; last.n++; last.lastT = t;
    return 'update';
  }
  const volKnown = last && last.volume !== null && last.volume !== undefined;
  bars.push({ time: b, open: p, high: p, low: p, close: p, n: 1, lastT: t, volume: volKnown ? 0 : null, pv: volKnown ? 0 : null, comp: null, book: null });
  return 'append';
}

// A live trade adds to the forming bar's volume, only if volume is being tracked there.
export function applyTradeVolume(bars, sec, t, price, size) {
  const last = bars[bars.length - 1];
  if (!last || bucket(t, sec) !== last.time || last.volume === null || last.volume === undefined) return false;
  last.volume += size; last.pv += price * size;
  return true;
}

// Quality facts the UI shows and the indicator gates use.
export function dataQuality(bars, samples, sec) {
  const gaps = [];
  for (let i = 1; i < samples.length; i++) gaps.push(samples[i].t - samples[i - 1].t);
  gaps.sort((a, b) => a - b);
  const medianSpacing = gaps.length ? gaps[gaps.length >> 1] : null;
  const ns = bars.map((b) => b.n).sort((a, b) => a - b);
  const medianN = ns.length ? ns[ns.length >> 1] : 0;
  let missing = 0;
  for (let i = 1; i < bars.length; i++) missing += Math.max(0, Math.round((bars[i].time - bars[i - 1].time) / sec) - 1);
  return { medianSpacing, medianN, missingIntervals: missing, bars: bars.length, first: bars[0]?.time ?? null, last: bars[bars.length - 1]?.time ?? null };
}
