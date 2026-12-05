// Candles at the timeframe the owner picks on the window view (the owner, 2026-12-04: "5m 1m 30 sec 15 sec 1 sec and tick by tick ...
// I want the candles to be like that on my chart"). Pure functions, no DOM: btcview.js keeps every price tick it draws and
// rebuilds the candle series from them when the timeframe changes.
//
// tf = seconds per candle; 0 = tick by tick: one bar per tick, opening at the previous tick's price and closing at this one,
// stamped at the tick's own millisecond (Lightweight Charts takes fractional seconds), so every price change is its own bar.

export const TIMEFRAMES = [
  { tf: 0, label: 'tick' }, { tf: 1, label: '1s' }, { tf: 5, label: '5s' }, { tf: 15, label: '15s' },
  { tf: 30, label: '30s' }, { tf: 60, label: '1m' }, { tf: 300, label: '5m' },
];
export const tfLabel = (tf) => (TIMEFRAMES.find((x) => x.tf === tf) || { label: `${tf}s` }).label;

// The candle time a tick at atMs belongs to.
export function bucket(atMs, tf) {
  return tf > 0 ? Math.floor(atMs / 1000 / tf) * tf : Math.round(atMs) / 1000;
}

// Add one tick to the candle array (mutates it). Returns the candle that changed, or null when the tick is older than the
// last candle (a late tick never rewrites a closed bar). closeMs tracks which tick set the last close, so an older tick in
// the same bar moves its high/low but not its close.
export function addTick(arr, atMs, p, tf, state = { closeMs: 0 }) {
  if (!Number.isFinite(p) || !Number.isFinite(atMs)) return null;
  const time = bucket(atMs, tf), last = arr[arr.length - 1];
  if (last && last.time === time) {
    last.high = Math.max(last.high, p); last.low = Math.min(last.low, p);
    if (atMs >= state.closeMs) { last.close = p; state.closeMs = atMs; }
    return last;
  }
  if (last && time < last.time) return null;
  const open = last ? last.close : p;
  const c = { time, open, high: Math.max(open, p), low: Math.min(open, p), close: p };
  arr.push(c); state.closeMs = atMs;
  return c;
}

// Every kept tick [{ms, p}] (oldest first) -> candles at tf. Coinbase 1-minute candles ([time, low, high, open, close, vol],
// newest first, as Coinbase sends them) fill the time before the first tick when tf is a whole number of minutes, so a 5m
// chart is not empty after a reload.
export function buildCandles(ticks, tf, cbMinutes = []) {
  const out = [], st = { closeMs: 0 };
  const first = ticks.length ? ticks[0].ms : Infinity;
  if (tf >= 60 && tf % 60 === 0 && Array.isArray(cbMinutes)) {
    const rows = cbMinutes.filter((r) => Array.isArray(r) && r[0] * 1000 + 60000 <= first).sort((a, b) => a[0] - b[0]);
    for (const [t, lo, hi, op, cl] of rows) {
      const time = Math.floor(t / tf) * tf, last = out[out.length - 1];
      if (last && last.time === time) { last.high = Math.max(last.high, +hi); last.low = Math.min(last.low, +lo); last.close = +cl; }
      else out.push({ time, open: +op, high: +hi, low: +lo, close: +cl });
    }
  }
  for (const t of ticks) addTick(out, t.ms, t.p, tf, st);
  return { candles: out, state: st };
}

// Keep the tick store bounded: drop ticks older than keepMs before the newest, and never more than maxN.
export function trimTicks(ticks, keepMs = 60 * 60 * 1000, maxN = 120000) {
  if (!ticks.length) return ticks;
  const cut = ticks[ticks.length - 1].ms - keepMs;
  let i = 0; while (i < ticks.length && ticks[i].ms < cut) i++;
  if (ticks.length - i > maxN) i = ticks.length - maxN;
  if (i) ticks.splice(0, i);
  return ticks;
}
