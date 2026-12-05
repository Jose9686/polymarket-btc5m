// node --test app/tests/window_model.test.mjs
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { MODEL_DEFAULTS, ncdf, sigma5mBps, model, cone, oddsGap, twap, SignalEngine, coinbaseCloses, priceAt, rangeOf, bps } from '../js/window_model.js';

const close = (a, b, eps = 1e-6) => assert.ok(Math.abs(a - b) <= eps, `${a} vs ${b}`);

test('ncdf matches the normal CDF', () => {
  close(ncdf(0), 0.5, 1e-6); close(ncdf(1), 0.8413447, 1e-6); close(ncdf(-1.96), 0.0249979, 1e-6); close(ncdf(3), 0.9986501, 1e-6);
  assert.equal(ncdf(Infinity), 1); assert.equal(ncdf(-Infinity), 0);
});

test('sigma5mBps = population stdev of 1-min log returns x sqrt(5), like the paper trader', () => {
  assert.equal(sigma5mBps([1, 2, 3]), null); // fewer than 30 returns
  const closes = Array.from({ length: 61 }, (_, i) => 100000 * Math.exp(0.0005 * (i % 2 ? 1 : -1)));
  // returns alternate +-0.001 -> pstdev 0.001 (mean ~0)
  close(sigma5mBps(closes), 0.001 * Math.sqrt(5) * 1e4, 0.05);
});

test('model: at the strike with no drift P(Up) = 50%; the expected move grows with sqrt(time)', () => {
  const m = model({ price: 100000, strike: 100000, sig5Bps: 10, secsLeft: 300 });
  close(m.pUp, 0.5, 1e-6);
  close(m.expMove, 100000 * 10 / 1e4, 1e-6); // full window left = sigma5m
  const m2 = model({ price: 100000, strike: 100000, sig5Bps: 10, secsLeft: 75 });
  close(m2.expMove, m.expMove / 2, 1e-6);
});

test('model: 1 sigma above the strike is 84%; drift carry-over moves the projection', () => {
  const m = model({ price: 100100, strike: 100000, sig5Bps: 10, secsLeft: 300 });
  close(m.pUp, ncdf(100 / (100100 * 0.001)), 1e-9);
  const d = model({ price: 100000, strike: 100000, sig5Bps: 10, secsLeft: 100, driftPerSec: 1, carry: 0.2 });
  close(d.projEnd, 100000 + 0.2 * 100, 1e-9);
  assert.ok(d.pUp > 0.5);
  assert.equal(model({ price: 1, strike: 1, sig5Bps: null, secsLeft: 10 }), null);
});

test('model: by default the drift carry-over is 0 (research/btc5m_pup: any carry-over scored worse out of sample)', () => {
  assert.equal(MODEL_DEFAULTS.carry, 0);
  const a = model({ price: 100050, strike: 100000, sig5Bps: 10, secsLeft: 120, driftPerSec: 3, avgSec: 60 });
  const b = model({ price: 100050, strike: 100000, sig5Bps: 10, secsLeft: 120, avgSec: 60 });
  close(a.pUp, b.pUp, 1e-12);
  close(a.projEnd, 100050, 1e-9);
});

test('model at the close: certain side, no division by zero', () => {
  assert.equal(model({ price: 100001, strike: 100000, sig5Bps: 10, secsLeft: 0 }).pUp, 1);
  assert.equal(model({ price: 99999, strike: 100000, sig5Bps: 10, secsLeft: -3 }).pUp, 0);
});

test('cone widens with sqrt(dt) around the drifting mid', () => {
  const c = cone({ price: 100000, nowSec: 0, endSec: 100, sigSec: 1e-5, drift: 0.5, n: 4 });
  assert.equal(c.length, 5);
  close(c[0].u1, c[0].mid); close(c[4].mid, 100050);
  close(c[4].u1 - c[4].mid, 100000 * 1e-5 * 10); close(c[4].u2 - c[4].mid, 2 * 100000 * 1e-5 * 10);
  assert.deepEqual(cone({ price: 1, nowSec: 5, endSec: 5, sigSec: 1, drift: 0 }), []);
});

test('oddsGap flags 5+ points and names the side Polymarket prices below the model', () => {
  const u = oddsGap(0.55, 0.62); close(u.gap, -7); assert.equal(u.flag, true); assert.equal(u.cheaper, 'Up');
  const g = oddsGap(0.70, 0.65); close(g.gap, 5); assert.equal(g.flag, true); assert.equal(g.cheaper, 'Down');
  assert.equal(oddsGap(0.50, 0.53).flag, false);
  assert.equal(oddsGap(null, 0.5), null);
});

test('twap weights each tick by how long it stood', () => {
  const t = [{ ts: 0, price: 10 }, { ts: 1000, price: 20 }, { ts: 4000, price: 30 }];
  close(twap(t, 0, 4000), (10 * 1 + 20 * 3) / 4);
  close(twap(t, 0, 6000), (10 + 60 + 60) / 6);
  close(twap(t, 2000, 4000), 20); // tick before the start stands from the start
});

test('priceAt / rangeOf / coinbaseCloses / bps', () => {
  const t = [{ ts: 1, price: 5 }, { ts: 3, price: 7 }, { ts: 9, price: 6 }];
  assert.equal(priceAt(t, 0), null); assert.equal(priceAt(t, 3).price, 7); assert.equal(priceAt(t, 8).price, 7);
  assert.deepEqual(rangeOf(t, 0, 9), { hi: 7, lo: 5 });
  assert.deepEqual(coinbaseCloses([[180, 0, 0, 0, 3], [60, 0, 0, 0, 1], [120, 0, 0, 0, 2]], 180), [1, 2]);
  close(bps(100.1, 100), 10);
});

const base = { startMs: 0, endMs: 300000 };
const ctx = (o) => ({ sig5Bps: 20, cbMoveBps: 0, clMoveBps: 0, leadBps: 0, back30Bps: 0, upAsk: 0.5, downAsk: 0.5, upBid: 0.49, downBid: 0.49, ...o });

test('S1: second 1-20, |Coinbase move| >= max(10, 0.5 sigma), Chainlink not the other way, ask <= 60c', () => {
  let e = new SignalEngine(base);
  assert.deepEqual(e.step(ctx({ nowMs: 5000, cbMoveBps: 9 })), []);              // under 10 bp
  assert.deepEqual(e.step(ctx({ nowMs: 6000, cbMoveBps: 12, clMoveBps: -1 })), []); // Chainlink says Down
  const [b] = e.step(ctx({ nowMs: 7000, cbMoveBps: 12, clMoveBps: 2, upAsk: 0.58 }));
  assert.equal(b.type, 'BUY'); assert.equal(b.side, 'Up'); assert.equal(b.kind, 'S1');
  assert.deepEqual(e.step(ctx({ nowMs: 8000, cbMoveBps: -30, clMoveBps: -3 })), []); // one position per window
  e = new SignalEngine(base);
  assert.deepEqual(e.step(ctx({ nowMs: 7000, sig5Bps: 30, cbMoveBps: 12 })), []);   // threshold 15
  assert.deepEqual(e.step(ctx({ nowMs: 7000, cbMoveBps: -20, downAsk: 0.65 })), []); // ask above the cap
  assert.deepEqual(e.step(ctx({ nowMs: 21000, cbMoveBps: 40 })), []);                // after second 20
});

test('S1 stop sells at a held-side bid of 30c and the window takes no new entry', () => {
  const e = new SignalEngine(base);
  e.step(ctx({ nowMs: 3000, cbMoveBps: -15, clMoveBps: -1 }));
  assert.equal(e.state().text, 'HOLD DOWN (S1)');
  assert.deepEqual(e.step(ctx({ nowMs: 60000, downBid: 0.31 })), []);
  const [s] = e.step(ctx({ nowMs: 61000, downBid: 0.30 }));
  assert.equal(s.type, 'SELL');
  assert.equal(e.state().text, 'SOLD (stop)');
  assert.deepEqual(e.step(ctx({ nowMs: 150000, leadBps: 40, upAsk: 0.96 })), []);
});

test('S2: seconds 120-270, lead 25 bp before 210 s and 15 after, no 3 bp pull-back, ask 95-98c', () => {
  const e = new SignalEngine(base);
  assert.deepEqual(e.step(ctx({ nowMs: 150000, leadBps: 20, upAsk: 0.96 })), []);            // needs 25 before 210 s
  assert.deepEqual(e.step(ctx({ nowMs: 150000, leadBps: 30, back30Bps: -4, upAsk: 0.96 })), []); // pulled back 4 bp
  assert.deepEqual(e.step(ctx({ nowMs: 150000, leadBps: 30, upAsk: 0.99 })), []);            // ask above 98c
  assert.deepEqual(e.step(ctx({ nowMs: 150000, leadBps: 30, upAsk: null })), []);            // no book, no S2
  const [b] = e.step(ctx({ nowMs: 220000, leadBps: -16, back30Bps: -1, downAsk: 0.955 }));
  assert.equal(b.side, 'Down'); assert.equal(b.kind, 'S2');
  assert.equal(e.state().text, 'HOLD DOWN (S2)');
  assert.deepEqual(e.step(ctx({ nowMs: 230000, downBid: 0.1 })), []); // S2 has no stop
});

test('nothing after the window ends', () => {
  const e = new SignalEngine(base);
  assert.deepEqual(e.step(ctx({ nowMs: 300001, leadBps: 50, upAsk: 0.96 })), []);
});

// Both venues settle on the average of the last 60 seconds (Polymarket US: 60 BRTI prices; polymarket.com: Chainlink TWAP 60 s).
test('model: a 60-second average finish moves less than the close, and firms up inside the last minute', () => {
  const base = { price: 100_010, strike: 100_000, sig5Bps: 20, driftPerSec: 0 };
  const close = model({ ...base, secsLeft: 120 }), avg = model({ ...base, secsLeft: 120, avgSec: 60 });
  assert.ok(avg.expMove < close.expMove && avg.pUp > close.pUp, `${avg.expMove} vs ${close.expMove}`);
  // 30 s left, the first 30 s of the minute averaged 100,020: half the result is already fixed above the strike
  const late = model({ ...base, price: 100_000, secsLeft: 30, avgSec: 60, soFar: { sum: 100_020 * 30, n: 30 } });
  assert.ok(Math.abs(late.projEnd - 100_010) < 1e-6, `projEnd ${late.projEnd}`);
  assert.ok(late.pUp > 0.65, `pUp ${late.pUp}`);
  const done = model({ ...base, price: 99_000, secsLeft: 0, avgSec: 60, soFar: { sum: 100_020 * 60, n: 60 } });
  assert.equal(done.pUp, 1);
});

import { appBasis, appModel } from '../js/window_model.js';
test("appBasis: the app's target minus Coinbase's average over the minute before the start", () => {
  const S = 1763380200000, tk = [];
  for (let s = -70; s <= 5; s++) tk.push({ ts: S + s * 1000, price: 64000 + (s < 0 ? 0 : 10) });
  close(appBasis(tk, S, 64012.5), 12.5, 1e-6);
  assert.equal(appBasis(tk.filter((x) => x.ts >= S - 30000), S, 64012.5), null, 'minute not covered: not measured');
  assert.equal(appBasis(tk, S, 64500), null, 'a $500 gap is a bad print');
});
test("appModel: the app's odds from Coinbase + gap against the app's target, Chainlink not needed", () => {
  const S = 1763380200000, E = S + 300000, now = S + 120000, tk = [];
  for (let s = -120; s <= 120; s++) tk.push({ ts: S + s * 1000, price: 64000 });
  const m = appModel({ cbTicks: tk, target: 63990, basis: 0, sig5Bps: 10, nowMs: now, endMs: E, carry: 0 });
  close(m.dist, 10, 1e-9);
  assert.ok(m.pUp > 0.5 && m.pUp < 0.99, String(m.pUp));
  const m2 = appModel({ cbTicks: tk, target: 63990, basis: -20, sig5Bps: 10, nowMs: now, endMs: E, carry: 0 });
  assert.ok(m2.pUp < 0.5, 'a -$20 gap puts the same Coinbase price under the target');
  assert.equal(appModel({ cbTicks: tk, target: 63990, sig5Bps: 10, nowMs: now + 10000, endMs: E }), null, 'Coinbase quiet 10 s: no price');
});
