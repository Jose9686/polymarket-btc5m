// The tested direction call for the next 20-60 s (the owner, 2026-12-07: "test out the guide on the backtest and we see how we
// can improve on it by using the other indicators"). research/guide_lab: the speed path alone was right 51.7% of the time at
// 30 s on the 5-s chart (holdout Oct 16-Dec 6); a ridge logistic on the owner's indicators (VWAP, EMA 9/21, RSI 7, Bollinger
// squeeze, CVD, MACD 3-10-16, opening range) plus the guide's own speed was right 52.9%. That is about BTC, not the bet: the
// same study found no version beat Polymarket's own price or made money after the fee. Pure logic, no DOM; the features
// match research/guide_lab/study.py (tests/guidemodel.test.mjs checks them against the Python on recorded seconds).
import { GUIDE_MODELS } from './guidemodel_coefs.js';
import { speedSeries, speedProjection } from './speed.js';

export { GUIDE_MODELS };

// pandas ewm(span=n, adjust=False) seeded with the first finite value; NaN until then
function ema(x, n, alpha = 2 / (n + 1)) {
  const out = new Array(x.length).fill(NaN);
  let s = NaN;
  for (let i = 0; i < x.length; i++) {
    const v = x[i];
    if (Number.isFinite(v)) s = Number.isFinite(s) ? s + alpha * (v - s) : v;
    out[i] = s;
  }
  return out;
}
const sum = (a, i0, i1) => { let s = 0; for (let i = Math.max(0, i0); i < i1; i++) s += a[i] || 0; return s; };
const fin = (v) => (Number.isFinite(v) ? v : 0);
function median(a) { const b = a.filter(Number.isFinite).sort((x, y) => x - y); const n = b.length; return !n ? NaN : n % 2 ? b[(n - 1) / 2] : (b[n / 2 - 1] + b[n / 2]) / 2; }

// c, vol, tb: 1-s closes (forward-filled), volume and taker-buy volume; element i is the second (t - n + i), so the last one
// is second t-1. t must be a multiple of 5 (and of the model's tf). Returns the feature object the coefficients name.
export function guideFeatures(c, vol, tb, t, spec) {
  const n = c.length, at = (sec) => n - (t - sec);                 // index of unix second sec
  // 5-s bars ending at seconds that are 4 mod 5
  const B = [];
  for (let i = 0; i < n; i++) if ((t - n + i + 1) % 5 === 0) B.push(c[i]);
  const k = B.length - 1, px = B[k];
  const e9 = ema(B, 9), e21 = ema(B, 21);
  const up = [NaN], dn = [NaN];
  for (let i = 1; i < B.length; i++) { const d = B[i] - B[i - 1]; up.push(Math.max(d, 0)); dn.push(Math.max(-d, 0)); }
  const ru = ema(up, 0, 1 / 7), rd = ema(dn, 0, 1 / 7);
  const rs = rd[k] === 0 ? NaN : ru[k] / rd[k];
  const rsi = Number.isFinite(rs) ? 100 - 100 / (1 + rs) : 50;
  const width = B.map((_, i) => {
    if (i < 19) return NaN;
    const w = B.slice(i - 19, i + 1), m = w.reduce((a, b) => a + b, 0) / 20, sd = Math.sqrt(w.reduce((a, b) => a + (b - m) ** 2, 0) / 20);
    return (4 * sd) / m;
  });
  const wk = width.slice(Math.max(0, k - 719), k + 1).filter(Number.isFinite);
  const squeeze = wk.length >= 100 ? Math.log(width[k] / median(wk)) : NaN;
  const w20 = B.slice(k - 19, k + 1), mid = w20.reduce((a, b) => a + b, 0) / 20, sd20 = Math.sqrt(w20.reduce((a, b) => a + (b - mid) ** 2, 0) / 20);
  const pctb = sd20 > 0 ? (px - mid) / (2 * sd20) : NaN;
  const m3 = ema(B, 3), m10 = ema(B, 10), macd = m3.map((v, i) => v - m10[i]), sig = ema(macd, 16);
  const ws = Math.floor((t - 1) / 300) * 300;
  const vw = (from) => { let v = 0, pv = 0; for (let i = Math.max(0, at(from)); i < n; i++) { v += vol[i] || 0; pv += (c[i] || 0) * (vol[i] || 0); } return pv / v; };
  const flow = (s) => { const v = sum(vol, n - s, n), b = sum(tb, n - s, n); return v > 0 ? (2 * b - v) / v : 0; };
  let orb = 0;
  if (t - ws >= 60) {
    const first = [];
    for (let s = ws + 4; s < ws + 60; s += 5) first.push(c[at(s)]);
    const hi = Math.max(...first), lo = Math.min(...first);
    orb = px > hi ? (px / hi - 1) * 1e4 : px < lo ? (px / lo - 1) * 1e4 : 0;
  }
  const x = {
    ema9_21: ((e9[k] - e21[k]) / px) * 1e4, rsi7: rsi - 50, bb_squeeze: squeeze, bb_pctb: pctb,
    macd_hist: ((macd[k] - sig[k]) / px) * 1e4, vwap_win: (px / vw(ws) - 1) * 1e4, vwap_1h: (px / vw(t - 3600) - 1) * 1e4,
    cvd30: flow(30), cvd60: flow(60), orb, mom30: (px / B[k - 6] - 1) * 1e4,
  };
  // the guide's own speed on the model's bar size (speed.js, the same code the chart draws)
  const tf = spec.tf, cand = [];
  for (let i = 0; i < n; i++) { const sec = t - n + i; if ((sec + 1) % tf === 0) cand.push({ time: sec + 1 - tf, close: c[i] }); }
  const pts = speedSeries(cand, { len: spec.len, ema: spec.ema });
  const last = pts.slice(-6), v = last.length ? last[last.length - 1].v : 0;
  let a = 0;
  if (last.length === 6) { const w = [-2.5, -1.5, -0.5, 0.5, 1.5, 2.5]; a = last.reduce((s, p, i) => s + w[i] * p.v, 0) / (17.5 * tf); }
  const pr = speedProjection(pts, { price: px, nowSec: t, horizon: spec.horizon });
  x.g_speed = v; x.g_accel = a;
  x.g_dir = pr ? (pr.dir === 'up' ? 1 : pr.dir === 'down' ? -1 : 0) : 0;
  x.g_turn = pr && pr.turn && x.g_dir !== 0 ? 1 : 0;   // the study counted a turn only on a call (dir != 0)
  for (const kk of Object.keys(x)) x[kk] = fin(x[kk]);
  return x;
}

export function guideProb(x, spec) {
  let z = spec.b[0];
  spec.cols.forEach((col, i) => { z += spec.b[i + 1] * (fin(x[col]) - spec.mu[i]) / spec.sd[i]; });
  return 1 / (1 + Math.exp(-Math.max(-30, Math.min(30, z))));
}

// Which model goes with the chart's candle size: tick and 1 s -> 20 s, 5 s -> 30 s, 15 s and slower -> 60 s.
export function modelFor(TF) { return GUIDE_MODELS[!TF || TF <= 1 ? '1s' : TF < 15 ? '5s' : '15s']; }

// trades [{ts (ms), price, size, side}] oldest first (Coinbase ticker: side = the taker's side) -> 1-s arrays for the hour
// before t. null when there is less than 10 minutes of trades or none in the last 10 s.
export function secondsFromTrades(trades, t, span = 3700) {
  if (!trades.length || trades[trades.length - 1].ts < (t - 10) * 1000 || trades[0].ts > (t - 600) * 1000) return null;
  const c = new Array(span).fill(NaN), vol = new Array(span).fill(0), tb = new Array(span).fill(0), t0 = t - span;
  for (const tr of trades) {
    const i = Math.floor(tr.ts / 1000) - t0;
    if (i < 0 || i >= span) continue;
    c[i] = tr.price; vol[i] += tr.size; if (tr.side === 'buy') tb[i] += tr.size;
  }
  let lastP = NaN;
  for (let i = 0; i < span; i++) { if (Number.isFinite(c[i])) lastP = c[i]; else c[i] = lastP; }
  const first = c.findIndex(Number.isFinite);
  if (first < 0) return null;
  for (let i = 0; i < first; i++) c[i] = c[first];          // before the page saw a trade: flat (affects only old bars)
  return { c, vol, tb };
}

// The call for now: { p: chance the price is higher after `horizon` s, dir, horizon, tested } or null.
export function guideCall(trades, nowSec, TF) {
  const spec = modelFor(TF), step = Math.max(5, spec.tf);
  const t = Math.floor(nowSec / step) * step;
  const s = secondsFromTrades(trades, t);
  if (!s) return null;
  const p = guideProb(guideFeatures(s.c, s.vol, s.tb, t, spec), spec);
  return { p, dir: p >= 0.5 ? 'up' : 'down', horizon: spec.horizon, at: t, tested: spec.holdout_hit, old: spec.old_guide_holdout };
}
