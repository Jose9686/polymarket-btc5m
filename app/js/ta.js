// Short-timeframe indicators for the window view (the owner, 2026-12-07, a pasted guide: VWAP and bands, 9/21 EMA, fast RSI (7),
// anchored VWAP, volume profile, Bollinger (20, 2) squeeze, cumulative volume delta, fast MACD (3-10-16), opening range,
// big trades). Pure functions over arrays, so they test without a browser and recompute in well under a millisecond on the
// ~2,400 candles the chart keeps.
//
// candles: [{time (s), open, high, low, close}] oldest first, at whatever timeframe the chart shows.
// trades:  [{ts (ms), price, size, side}] from Coinbase's public ticker feed. side is the TAKER's side: 'buy' = a buyer lifted
//          the ask, 'sell' = a seller hit the bid. Prices are Coinbase's; the page adds its Chainlink basis before drawing.
// Every output is [{time, value}] (Lightweight Charts' shape). A GUIDE: none of these is a tested edge on BTC 5-minute windows.

const fin = (x) => typeof x === 'number' && Number.isFinite(x);

// EMA seeded with the SMA of its first n closes.
export function emaSeries(candles, n) {
  const out = [], k = 2 / (n + 1);
  let e = null, sum = 0;
  for (let i = 0; i < candles.length; i++) {
    const c = candles[i].close;
    if (!fin(c)) continue;
    if (e == null) { sum += c; if (i + 1 >= n) { e = sum / n; out.push({ time: candles[i].time, value: e }); } continue; }
    e += k * (c - e); out.push({ time: candles[i].time, value: e });
  }
  return out;
}

// Wilder RSI.
export function rsiSeries(candles, n = 7) {
  const out = [];
  let ag = 0, al = 0;
  for (let i = 1; i < candles.length; i++) {
    const d = candles[i].close - candles[i - 1].close, g = Math.max(d, 0), l = Math.max(-d, 0);
    if (i <= n) { ag += g / n; al += l / n; if (i < n) continue; }
    else { ag = (ag * (n - 1) + g) / n; al = (al * (n - 1) + l) / n; }
    out.push({ time: candles[i].time, value: al === 0 ? (ag === 0 ? 50 : 100) : 100 - 100 / (1 + ag / al) });
  }
  return out;
}

// MACD with Raschke's fast settings by default: line = EMA(fast) - EMA(slow), signal = EMA(line, sig), hist = line - signal.
export function macdSeries(candles, fast = 3, slow = 10, sig = 16) {
  const f = new Map(emaSeries(candles, fast).map((p) => [p.time, p.value]));
  const line = emaSeries(candles, slow).filter((p) => f.has(p.time)).map((p) => ({ time: p.time, close: f.get(p.time) - p.value }));
  const s = new Map(emaSeries(line, sig).map((p) => [p.time, p.value]));
  const macd = line.map((p) => ({ time: p.time, value: p.close }));
  const signal = [], hist = [];
  for (const p of line) if (s.has(p.time)) { signal.push({ time: p.time, value: s.get(p.time) }); hist.push({ time: p.time, value: p.close - s.get(p.time) }); }
  return { macd, signal, hist };
}

// Bollinger bands (n, k) and squeezes: a bar whose band width is the narrowest of the last `look` bars starts a squeeze
// (the first bar of each run is returned in `squeeze`).
export function bollSeries(candles, n = 20, k = 2, look = 60) {
  const mid = [], up = [], lo = [], widths = [], squeeze = [];
  let inSq = false;
  for (let i = n - 1; i < candles.length; i++) {
    let s = 0, s2 = 0;
    for (let j = i - n + 1; j <= i; j++) { s += candles[j].close; s2 += candles[j].close ** 2; }
    const m = s / n, sd = Math.sqrt(Math.max(0, s2 / n - m * m)), t = candles[i].time;
    mid.push({ time: t, value: m }); up.push({ time: t, value: m + k * sd }); lo.push({ time: t, value: m - k * sd });
    const w = m ? (2 * k * sd) / m : 0;
    widths.push(w);
    const recent = widths.slice(-look);
    const tight = recent.length >= Math.min(look, 20) && w > 0 && w <= Math.min(...recent);
    if (tight && !inSq) squeeze.push({ time: t, value: m });
    inSq = tight;
  }
  return { mid, up, lo, squeeze };
}

const bucketOf = (ts, tf) => { const s = Math.floor(ts / 1000); return tf > 0 ? Math.floor(s / tf) * tf : s; };

// Volume-weighted average price of every trade from `fromMs`, with volume-weighted standard-deviation bands, one point per
// candle bucket (tf seconds; 0 = per second). shift moves Coinbase prices onto the chart's level.
export function vwapSeries(trades, fromMs, tf = 5, shift = 0) {
  const vwap = [], u1 = [], d1 = [], u2 = [], d2 = [];
  let pv = 0, v = 0, p2v = 0, last = null;
  const flush = () => {
    if (last == null || v <= 0) return;
    const m = pv / v, sd = Math.sqrt(Math.max(0, p2v / v - m * m));
    vwap.push({ time: last, value: m + shift }); u1.push({ time: last, value: m + sd + shift }); d1.push({ time: last, value: m - sd + shift });
    u2.push({ time: last, value: m + 2 * sd + shift }); d2.push({ time: last, value: m - 2 * sd + shift });
  };
  for (const t of trades) {
    if (t.ts < fromMs || !fin(t.price) || !(t.size > 0)) continue;
    const b = bucketOf(t.ts, tf);
    if (last != null && b !== last) flush();
    last = b; pv += t.price * t.size; v += t.size; p2v += t.price * t.price * t.size;
  }
  flush();
  return { vwap, u1, d1, u2, d2 };
}

// Cumulative volume delta from `fromMs`: running (taker-buy size - taker-sell size), one point per candle bucket.
export function cvdSeries(trades, fromMs, tf = 5) {
  const out = [];
  let cvd = 0, last = null;
  for (const t of trades) {
    if (t.ts < fromMs || !(t.size > 0)) continue;
    const b = bucketOf(t.ts, tf);
    if (last != null && b !== last) out.push({ time: last, value: cvd });
    last = b; cvd += t.side === 'buy' ? t.size : t.side === 'sell' ? -t.size : 0;
  }
  if (last != null) out.push({ time: last, value: cvd });
  return out;
}

// Volume at price from `fromMs`, in buckets of `step` dollars. rows sorted by price; poc = the busiest row's price.
export function volumeProfile(trades, fromMs, step = 5, shift = 0) {
  const m = new Map();
  for (const t of trades) {
    if (t.ts < fromMs || !fin(t.price) || !(t.size > 0)) continue;
    const p = Math.floor((t.price + shift) / step) * step;
    const r = m.get(p) || { price: p, buy: 0, sell: 0, vol: 0 };
    r.vol += t.size; if (t.side === 'buy') r.buy += t.size; else if (t.side === 'sell') r.sell += t.size;
    m.set(p, r);
  }
  const rows = [...m.values()].sort((a, b) => a.price - b.price);
  const poc = rows.reduce((a, r) => (!a || r.vol > a.vol ? r : a), null);
  return { rows, poc: poc ? poc.price + step / 2 : null, step };
}

// High and low of the first `secs` seconds from startSec, once those seconds have passed (null before).
export function openingRange(candles, startSec, secs = 60, nowSec = Infinity) {
  if (nowSec < startSec + secs) return null;
  let hi = -Infinity, lo = Infinity;
  for (const c of candles) if (c.time >= startSec && c.time < startSec + secs) { hi = Math.max(hi, c.high ?? c.close); lo = Math.min(lo, c.low ?? c.close); }
  return hi >= lo ? { hi, lo } : null;
}

// Trades of at least minSize, newest last.
export const bigTrades = (trades, fromMs, minSize = 1) => trades.filter((t) => t.ts >= fromMs && t.size >= minSize);
