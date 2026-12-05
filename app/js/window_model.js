// The "BTC 5m Window Strike" indicator, ported from the owner's TradingView Pine script (v6) to the data
// Polymarket actually settles on. Pure logic, no DOM, so node can test it.
//
//   strike     Chainlink price at the window's open (Polymarket's price to beat)
//   sigma      std of 1-minute log returns over the last hour x sqrt(5), in bps: the paper trader's
//              sigma5m_bps (paper/poly5m_papertrade.py), from Coinbase 1-minute candles
//   P(Up)      normal CDF of (projected end - strike) / (price x sigma per second x sqrt(seconds left))
//   projected  price now + shrunk drift: the last 60 s of Chainlink, per second, x carry-over (default 0:
//              research/btc5m_pup measured that any carry-over (0.1, 0.2, 0.5) makes P(Up) worse out of sample;
//              0.2 cost 0.0058 Brier on the 2026-10-08..22 holdout. Settable, for experiments.)
//   signals    the paper trader's S1 and S2 rules, with the real Polymarket book for the ask checks
//
// Every number is an estimate from a random-walk model, not a forecast. The signals are the paper
// trader's rules and are UNPROVEN: the trader has no 7-day verdict yet.

// Bump when a default changes so a stored setting from the old default is replaced (btcview.js).
export const MODEL_VERSION = 2;
export const MODEL_DEFAULTS = { avgSec: 60, carry: 0, driftSec: 60, gapPts: 5, s1StopBid: 0.30, roundStep: 500 };
export const S1 = { t0: 1, t1: 20, minBps: 10, volMult: 0.5, cap: 0.60 };
export const S2 = { t0: 120, t1: 270, lo: 0.95, hi: 0.98, earlyBps: 25, lateBps: 15, lateFrom: 210, againstBps: 3, lookback: 30 };
const EPS = 1e-9;

// Abramowitz-Stegun 26.2.17, the same approximation as the Pine script (error < 7.5e-8).
export function ncdf(x) {
  if (!Number.isFinite(x)) return x > 0 ? 1 : 0;
  const t = 1 / (1 + 0.2316419 * Math.abs(x));
  const d = 0.3989423 * Math.exp(-x * x / 2);
  const p = d * t * (0.3193815 + t * (-0.3565638 + t * (1.781478 + t * (-1.821256 + t * 1.330274))));
  return x >= 0 ? 1 - p : p;
}

export const bps = (now, ref) => (now == null || !ref ? null : (now / ref - 1) * 1e4);

// closes: 1-minute closes, oldest first (up to 61). null below 30 returns, like the paper trader.
export function sigma5mBps(closes) {
  const r = [];
  for (let i = 1; i < closes.length; i++) if (closes[i - 1] > 0 && closes[i] > 0) r.push(Math.log(closes[i] / closes[i - 1]));
  if (r.length < 30) return null;
  const m = r.reduce((a, b) => a + b, 0) / r.length;
  const v = r.reduce((a, b) => a + (b - m) ** 2, 0) / r.length; // population, = statistics.pstdev
  return Math.sqrt(v) * Math.sqrt(5) * 1e4;
}

// Price at or before ts in a time-ordered tick list [{ts, price}], or null.
export function priceAt(ticks, ts) {
  let lo = 0, hi = ticks.length - 1, ans = null;
  while (lo <= hi) { const mid = (lo + hi) >> 1; if (ticks[mid].ts <= ts) { ans = ticks[mid]; lo = mid + 1; } else hi = mid - 1; }
  return ans;
}

// The model at one moment.
//   price, strike   dollars;  sig5Bps  sigma over 5 minutes in bps;  secsLeft  seconds to the close
//   driftPerSec     $/s of recent drift (before carry-over)
//   avgSec          the settlement price is the average of the last avgSec seconds (both venues: 60).
//                   0 = the price at the close. soFar = {sum, n} of the 1-second prices already inside
//                   that last minute. The average moves less than the price, and in the last minute part
//                   of it is already fixed, so the odds firm up faster than a close-price model says.
export function model({ price, strike, sig5Bps, secsLeft, driftPerSec = 0, carry = MODEL_DEFAULTS.carry, avgSec = 0, soFar = null }) {
  if (!(price > 0) || !(strike > 0) || !(sig5Bps > 0)) return null;
  const left = Math.max(0, secsLeft);
  const sigSec = sig5Bps / 1e4 / Math.sqrt(300); // fraction per second
  const drift = (driftPerSec || 0) * carry;
  const sd1 = price * sigSec; // dollars per sqrt(second)
  let projEnd, expMove;
  if (avgSec > 0 && left <= avgSec) {
    // inside the averaging minute: done seconds are fixed, the rest average a random walk from now
    const k = soFar?.n > 0 ? Math.min(soFar.n, avgSec - left) : avgSec - left;
    const doneMean = soFar?.n > 0 ? soFar.sum / soFar.n : price;
    const futMean = price + drift * left / 2;
    projEnd = (k * doneMean + left * futMean) / (k + left || 1);
    expMove = (left / (k + left || 1)) * sd1 * Math.sqrt(Math.max(left, 1e-9) / 3);
  } else if (avgSec > 0) {
    // before it: walk to the start of the minute, then the average of a walk over avgSec seconds
    projEnd = price + drift * (left - avgSec / 2);
    expMove = sd1 * Math.sqrt(left - avgSec + avgSec / 3);
  } else {
    projEnd = price + drift * left;
    expMove = left <= 0 ? 0 : sd1 * Math.sqrt(Math.max(1, left)); // 1 sigma to the close, dollars
  }
  const z = !(expMove > 1e-9) ? (projEnd > strike ? Infinity : projEnd < strike ? -Infinity : 0) : (projEnd - strike) / expMove;
  return { pUp: ncdf(z), z, projEnd, expMove, sigSec, drift, dist: price - strike, distBps: bps(price, strike) };
}

// The dashed path and the cone from now to the window's end: n+1 points {t (s), mid, u1, d1, u2, d2}.
export function cone({ price, nowSec, endSec, sigSec, drift, n = 10 }) {
  const out = [];
  if (!(price > 0) || !(sigSec > 0) || endSec <= nowSec) return out;
  for (let i = 0; i <= n; i++) {
    const t = nowSec + ((endSec - nowSec) * i) / n, dt = t - nowSec;
    const mid = price + drift * dt, sd = price * sigSec * Math.sqrt(dt);
    out.push({ t, mid, u1: mid + sd, d1: mid - sd, u2: mid + 2 * sd, d2: mid - 2 * sd });
  }
  return out;
}

// Polymarket's odds vs the model, in percentage points (Polymarket - model). Flag at |gap| >= gapPts.
export function oddsGap(polyUp, pUp, gapPts = MODEL_DEFAULTS.gapPts) {
  if (polyUp == null || pUp == null || !Number.isFinite(polyUp) || !Number.isFinite(pUp)) return null;
  const gap = (polyUp - pUp) * 100;
  const flag = Math.abs(gap) >= gapPts - EPS;
  return { gap, flag, cheaper: !flag ? null : gap < 0 ? 'Up' : 'Down' }; // the side Polymarket prices below the model
}

// Time-weighted average of the window's ticks up to nowMs. Chainlink has no volume, so this is the
// stand-in for the Pine script's VWAP, and the page says so.
export function twap(ticks, startMs, nowMs) {
  let area = 0, span = 0, prev = null;
  for (const t of ticks) {
    if (t.ts < startMs) { prev = t; continue; }
    if (t.ts > nowMs) break;
    if (prev) { const a = Math.max(prev.ts, startMs); area += prev.price * (t.ts - a); span += t.ts - a; }
    prev = t;
  }
  if (prev && prev.ts <= nowMs) { const a = Math.max(prev.ts, startMs); area += prev.price * (nowMs - a); span += nowMs - a; }
  return span > 0 ? area / span : prev ? prev.price : null;
}

// The paper trader's signals for one window, fed as things happen. One position per window, like
// the Pine script: S1 can fire in seconds 1-20, else S2 in 120-270; an S1 position is sold when the
// held side's best bid falls to the stop (0.30, the S1_taker_stop30 variant).
export class SignalEngine {
  constructor({ startMs, endMs, stopBid = MODEL_DEFAULTS.s1StopBid } = {}) {
    Object.assign(this, { startMs, endMs, stopBid });
    this.pos = null;      // {side:'Up'|'Down', kind:'S1'|'S2', ts, ask, why}
    this.events = [];     // [{type:'BUY'|'SELL', side, kind, ts, why}]
    this.stopped = null;
  }

  // ctx: {nowMs, cbMoveBps, clMoveBps, sig5Bps, leadBps, back30Bps, upAsk, downAsk, upBid, downBid}
  step(ctx) {
    const el = (ctx.nowMs - this.startMs) / 1000;
    const out = [];
    if (ctx.nowMs > this.endMs) return out;
    if (!this.pos && !this.stopped) {
      const s1 = this.s1(el, ctx);
      const s2 = !s1 ? this.s2(el, ctx) : null;
      const hit = s1 || s2;
      if (hit) { this.pos = { ...hit, ts: ctx.nowMs }; out.push({ type: 'BUY', ...this.pos }); }
    } else if (this.pos?.kind === 'S1' && this.stopBid > 0) {
      const bid = this.pos.side === 'Up' ? ctx.upBid : ctx.downBid;
      if (bid != null && bid <= this.stopBid + EPS) {
        out.push({ type: 'SELL', side: this.pos.side, kind: 'S1', ts: ctx.nowMs, why: `${this.pos.side} bid ${(bid * 100).toFixed(1)}¢ ≤ stop ${(this.stopBid * 100).toFixed(0)}¢` });
        this.stopped = this.pos; this.pos = null;
      }
    }
    this.events.push(...out);
    return out;
  }

  s1(el, c) {
    if (!(el >= S1.t0 && el <= S1.t1) || c.sig5Bps == null || c.cbMoveBps == null || c.clMoveBps == null) return null;
    const thr = Math.max(S1.minBps, S1.volMult * c.sig5Bps);
    if (Math.abs(c.cbMoveBps) < thr) return null;
    const side = c.cbMoveBps > 0 ? 'Up' : 'Down';
    if ((c.clMoveBps < 0 && side === 'Up') || (c.clMoveBps > 0 && side === 'Down')) return null; // Chainlink says the other way
    const ask = side === 'Up' ? c.upAsk : c.downAsk;
    if (ask != null && ask > S1.cap + EPS) return null; // the paper trader will not pay above 60¢
    return { side, kind: 'S1', ask: ask ?? null, why: `Coinbase ${c.cbMoveBps.toFixed(1)} bp from its open in second ${el.toFixed(0)} (threshold ${thr.toFixed(1)}), Chainlink ${c.clMoveBps.toFixed(1)} bp` };
  }

  s2(el, c) {
    if (!(el >= S2.t0 && el <= S2.t1) || c.leadBps == null || c.leadBps === 0) return null;
    const side = c.leadBps > 0 ? 'Up' : 'Down';
    const need = el < S2.lateFrom ? S2.earlyBps : S2.lateBps;
    if (c.back30Bps == null || (side === 'Up' ? c.back30Bps : -c.back30Bps) < -S2.againstBps) return null;
    if (Math.abs(c.leadBps) < need) return null;
    const ask = side === 'Up' ? c.upAsk : c.downAsk;
    if (ask == null || ask < S2.lo - EPS || ask > S2.hi + EPS) return null;
    return { side, kind: 'S2', ask, why: `Chainlink ${c.leadBps.toFixed(1)} bp from the strike at second ${el.toFixed(0)} (needs ${need}), ${side} ask ${(ask * 100).toFixed(1)}¢` };
  }

  // What the badge says now.
  state() {
    if (this.pos) return { text: `HOLD ${this.pos.side.toUpperCase()} (${this.pos.kind})`, side: this.pos.side };
    if (this.stopped) return { text: 'SOLD (stop)', side: null, sold: true };
    return { text: 'WAIT', side: null };
  }
}

// Coinbase 1-minute candles [[time, low, high, open, close, volume], ...] newest first -> closes oldest first.
export function coinbaseCloses(rows, beforeSec = Infinity, n = 61) {
  return (Array.isArray(rows) ? rows : []).filter((r) => r[0] < beforeSec).sort((a, b) => a[0] - b[0]).slice(-n).map((r) => +r[4]);
}

// High / low of the previous window from ticks, or null.
export function rangeOf(ticks, fromMs, toMs) {
  let hi = -Infinity, lo = Infinity;
  for (const t of ticks) if (t.ts >= fromMs && t.ts < toMs) { hi = Math.max(hi, t.price); lo = Math.min(lo, t.price); }
  return hi > -Infinity ? { hi, lo } : null;
}

export function session(utcHour) { return utcHour < 7 ? 'Asia' : utcHour < 13 ? 'Europe' : utcHour < 21 ? 'US' : 'Late US'; }

// ---------------- the app's own odds (Polymarket US / Kalshi: 60-second BRTI average) ----------------
// the owner trades on Polymarket US. Its target is the exchange's own number (the BRTI average of the minute before
// the start), so it needs no check. The live price in BRTI terms is Coinbase (~40 ms, the biggest BRTI venue)
// plus the Coinbase-to-BRTI gap, measured once a window: target minus Coinbase's average over that same minute.
// A gap over $100 is a bad print, not a gap. null = not measurable (page opened after the start).
export function appBasis(cbTicks, startMs, target) {
  if (!(target > 0) || !cbTicks?.length) return null;
  const a = startMs - 60000;
  if (cbTicks[0].ts > a + 3000 || cbTicks[cbTicks.length - 1].ts < startMs - 3000) return null; // the whole minute must be covered
  const avg = twap(cbTicks, a, startMs);
  if (!(avg > 0)) return null;
  const g = target - avg;
  return Math.abs(g) <= 100 ? g : null;
}
// The model's fair chance in the app's terms. cbTicks: [{ts, price}] Coinbase trades, newest last.
export function appModel({ cbTicks, target, basis = 0, sig5Bps, nowMs, endMs, driftSec = 60, carry = MODEL_DEFAULTS.carry, avgSec = MODEL_DEFAULTS.avgSec }) {
  const last = cbTicks?.[cbTicks.length - 1];
  if (!last || !(target > 0) || nowMs - last.ts > 5000) return null; // Coinbase quiet for 5 s: no live price
  const b = basis || 0, price = last.price + b, left = (endMs - nowMs) / 1000;
  const p0 = priceAt(cbTicks, nowMs - driftSec * 1000);
  const drift = p0 && nowMs - p0.ts >= driftSec * 500 ? (last.price - p0.price) / ((nowMs - p0.ts) / 1000) : 0;
  const k = Math.max(0, Math.min(avgSec, avgSec - left));
  const soFar = k >= 1 ? { sum: (twap(cbTicks, endMs - avgSec * 1000, nowMs) + b) * k, n: k } : null;
  return model({ price, strike: target, sig5Bps, secsLeft: left, driftPerSec: drift, carry, avgSec, soFar });
}
