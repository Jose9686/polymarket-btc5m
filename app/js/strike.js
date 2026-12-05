// Strike metrics for a recurring Up/Down window (pure logic, no DOM).
//
// The STRIKE is the window's price to beat: the Chainlink price of the coin at the window's start,
// which is what Polymarket settles the window on (Up wins if Chainlink at the end is >= the strike).
// Every metric is computed from the underlying's ticks (Chainlink BTC/USD for btc-updown-*), one
// tick at a time, in arrival order. Nothing is sampled per bar or per frame.
//
// Two groups:
//   window metrics  - from the window's first tick at or after its start until now (or its end)
//   trend metrics   - over a lookback (default the last 60 s; 0 = the whole window so far)
//
// The definitions below are the ones the panel shows in its tooltips. Change one, change both.

export const STRIKE_DEFAULTS = { bandBps: 5, lookbackSec: 60 };

export const DEFINITIONS = {
  distance: 'Strike distance: price now minus the strike, in dollars and in basis points of the strike (1 bp = 0.01%). Positive = Up is winning right now.',
  crossings: 'Strike-price crossing count: how many times the price has moved from one side of the strike to the other since the window opened. A tick exactly at the strike keeps the side it came from, so touching the strike is not a crossing.',
  thresholds: 'Threshold crossing count: crossings of the two threshold lines, strike + band and strike - band (band in bp, settable). Each line counts on its own; the total is both added. Shows how often the price breaks out of, or falls back into, the band around the strike.',
  frequency: 'Crossing frequency: strike crossings per minute of window elapsed so far (crossings ÷ minutes since the first tick of the window).',
  zcr: 'Zero-crossing rate: strike crossings ÷ tick-to-tick steps. The share of ticks on which (price - strike) changed sign. 0 = it never changed side; high = it flips on many ticks.',
  timeSide: 'Time above / below strike: seconds the price has spent above and below the strike, weighting each tick by how long it stood until the next one (the latest tick stands until now). Shown with the share of the window so far.',
  lastCross: 'Last crossing time: the tick time (UTC) of the most recent strike crossing, which way it went, and how long ago.',
  persistence: 'Directional persistence: of the tick-to-tick moves in the lookback, the share that went the same way as the move before them (unchanged ticks skipped). 50% is a coin flip, above 50% moves keep going, below 50% they reverse. Also the current run: how many moves in a row the same way.',
  efficiency: 'Directional efficiency ratio (Kaufman): |net change| ÷ total distance travelled, over the lookback. 1 = a straight line, 0 = all back-and-forth with no net progress.',
  velocity: 'Directional velocity: the slope of a least-squares line through every tick in the lookback, in dollars per second and bp per minute. Positive = rising.',
  bias: 'Directional bias: (up-ticks - down-ticks) ÷ (up-ticks + down-ticks) in the lookback, from -100% (every move down) to +100% (every move up). Counts moves, not their size.',
  strength: 'Trend strength: R² of that least-squares line, 0 to 1, with its direction. How much of the price path a straight line explains: under 0.2 weak, 0.2-0.5 moderate, over 0.5 strong.',
};

const sgn = (x) => (x > 0 ? 1 : x < 0 ? -1 : 0);

export class StrikeTracker {
  // start, end: window bounds in unix SECONDS. Ticks are {ts: ms, price}.
  constructor({ start, end, strike = null, strikeSource = null, bandBps = STRIKE_DEFAULTS.bandBps, lookbackSec = STRIKE_DEFAULTS.lookbackSec } = {}) {
    this.startMs = start * 1000; this.endMs = end * 1000;
    this.bandBps = bandBps; this.lookbackSec = lookbackSec;
    this.ticks = [];
    this.strike = strike; this.strikeSource = strikeSource;
    this.reset();
  }

  setStrike(price, source) {
    if (!(price > 0)) return false;
    if (price === this.strike && source === this.strikeSource) return false;
    this.strike = price; this.strikeSource = source;
    this.rebuild();
    return true;
  }
  setBand(bps) { if (bps >= 0 && bps !== this.bandBps) { this.bandBps = bps; this.rebuild(); } }
  setLookback(sec) { this.lookbackSec = Math.max(0, sec); }

  reset() {
    this.side = 0; this.crossings = 0; this.lastCross = null; // {ts, dir}
    this.lineSide = [0, 0]; this.lineCross = [0, 0];          // [upper, lower]
    this.time = { above: 0, below: 0, at: 0 };
    this.steps = 0;
  }
  rebuild() { this.reset(); const t = this.ticks; this.ticks = []; for (const x of t) this.push(x.ts, x.price); }

  get first() { return this.ticks[0] || null; }
  get last() { return this.ticks[this.ticks.length - 1] || null; }
  lines() {
    if (!this.strike) return null;
    const b = this.bandBps / 1e4;
    return [this.strike * (1 + b), this.strike * (1 - b)];
  }

  // One tick. Returns true when it was used (in the window, in order, not a duplicate).
  push(ts, price) {
    if (!(price > 0) || !Number.isFinite(ts) || ts < this.startMs || ts > this.endMs) return false;
    const prev = this.last;
    if (prev && (ts < prev.ts || (ts === prev.ts && price === prev.price))) return false;
    this.ticks.push({ ts, price });
    if (prev) this.steps++;
    if (!this.strike) return true;
    // time: the previous tick stood from its time until this one
    if (prev) this.addTime(prev.price, ts - prev.ts);
    const s = sgn(price - this.strike);
    if (s) {
      if (this.side && s !== this.side) { this.crossings++; this.lastCross = { ts, dir: s, price }; }
      this.side = s;
    }
    const L = this.lines();
    for (let i = 0; i < 2; i++) {
      const ls = sgn(price - L[i]);
      if (ls) { if (this.lineSide[i] && ls !== this.lineSide[i]) this.lineCross[i]++; this.lineSide[i] = ls; }
    }
    return true;
  }

  addTime(price, ms, into = this.time) {
    const s = sgn(price - this.strike);
    into[s > 0 ? 'above' : s < 0 ? 'below' : 'at'] += ms;
  }

  // Everything the panel shows, as of nowMs (clamped to the window's end).
  metrics(nowMs = Date.now()) {
    const now = Math.min(nowMs, this.endMs), last = this.last, K = this.strike;
    const out = { strike: K, strikeSource: this.strikeSource, ticks: this.ticks.length, price: last?.price ?? null, lastTs: last?.ts ?? null,
      bandBps: this.bandBps, lookbackSec: this.lookbackSec, startMs: this.startMs, endMs: this.endMs, ended: nowMs >= this.endMs };
    if (!last) return out;
    const elapsedMs = Math.max(0, now - this.first.ts);
    if (K) {
      out.distance = last.price - K;
      out.distanceBps = (out.distance / K) * 1e4;
      out.side = sgn(out.distance) || this.side;
      out.crossings = this.crossings;
      out.lastCross = this.lastCross;
      out.lines = this.lines();
      out.lineCross = this.lineCross.slice();
      out.thresholdCrossings = this.lineCross[0] + this.lineCross[1];
      out.frequency = elapsedMs > 0 ? this.crossings / (elapsedMs / 60000) : null;
      out.zcr = this.steps > 0 ? this.crossings / this.steps : null;
      const t = { ...this.time };
      this.addTime(last.price, Math.max(0, now - last.ts), t);
      out.time = t;
      out.elapsedMs = elapsedMs;
    }
    Object.assign(out, this.trend(now));
    return out;
  }

  // Trend metrics over the lookback. The last tick before the lookback is the anchor (the price
  // standing when the lookback began), so a quiet stretch still measures from the right level.
  trend(now) {
    const T = this.ticks, from = this.lookbackSec > 0 ? now - this.lookbackSec * 1000 : -Infinity;
    let i = T.length - 1;
    while (i > 0 && T[i - 1].ts >= from) i--;
    if (i > 0 && T[i].ts > from) i--; // anchor
    const seg = T.slice(i);
    const res = { trendTicks: seg.length };
    if (seg.length < 2) return res;
    let up = 0, down = 0, path = 0, same = 0, pairs = 0, prevDir = 0, run = 0, runDir = 0;
    for (let j = 1; j < seg.length; j++) {
      const d = seg[j].price - seg[j - 1].price, s = sgn(d);
      path += Math.abs(d);
      if (!s) continue;
      if (s > 0) up++; else down++;
      if (prevDir) { pairs++; if (s === prevDir) same++; }
      run = s === runDir ? run + 1 : 1; runDir = s;
      prevDir = s;
    }
    const net = seg[seg.length - 1].price - seg[0].price;
    res.persistence = pairs ? same / pairs : null;
    res.run = run; res.runDir = runDir;
    res.efficiency = path > 0 ? Math.abs(net) / path : null;
    res.net = net;
    res.bias = up + down ? (up - down) / (up + down) : null;
    // least squares price = a + b * seconds
    const t0 = seg[0].ts, n = seg.length;
    let sx = 0, sy = 0;
    for (const x of seg) { sx += (x.ts - t0) / 1000; sy += x.price; }
    const mx = sx / n, my = sy / n;
    let sxx = 0, sxy = 0, syy = 0;
    for (const x of seg) { const dx = (x.ts - t0) / 1000 - mx, dy = x.price - my; sxx += dx * dx; sxy += dx * dy; syy += dy * dy; }
    if (sxx > 0) {
      res.velocity = sxy / sxx;
      const ref = this.strike || seg[0].price;
      res.velocityBpsMin = (res.velocity / ref) * 1e4 * 60;
      res.strength = syy > 0 ? (sxy * sxy) / (sxx * syy) : 0;
      res.strengthDir = sgn(res.velocity);
    }
    return res;
  }
}

// The price to beat, best source first:
//   'manual'      typed in the panel (always wins while set)
//   'polymarket'  Polymarket's own published open price for the window (crypto-price API or Gamma)
//   'open-tick'   the Chainlink tick stamped in the window's first second
//   'first-tick'  the first Chainlink tick after the start (approximate, the panel says by how much)
//   'twap60'      the average of Chainlink over the minute before the start: polymarket.com's own rule
//                 (Chainlink BTC/USD TWAP 60 s), computed from the same ticks
export const STRIKE_RANK = { manual: 4, polymarket: 3, twap60: 2.5, 'open-tick': 2, 'first-tick': 1 };
export function strikeFromTicks(ticks, startSec) {
  const s = startSec * 1000;
  const t = ticks.find((x) => x.ts >= s);
  if (!t) return null;
  return t.ts < s + 1000 ? { price: t.price, source: 'open-tick', ts: t.ts } : { price: t.price, source: 'first-tick', ts: t.ts, lateMs: t.ts - s };
}
