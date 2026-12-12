import { test } from 'node:test';
import assert from 'node:assert/strict';
import { emaSeries, rsiSeries, macdSeries, bollSeries, vwapSeries, cvdSeries, volumeProfile, openingRange, bigTrades } from '../js/ta.js';

const bars = (cl, t0 = 1000, tf = 5) => cl.map((close, i) => ({ time: t0 + i * tf, open: close, high: close + 1, low: close - 1, close }));
const near = (a, b, e = 1e-9) => assert.ok(Math.abs(a - b) < e, `${a} vs ${b}`);

test('EMA: SMA seed then the 2/(n+1) recursion', () => {
  const e = emaSeries(bars([1, 2, 3, 4, 5]), 3);
  assert.equal(e.length, 3); near(e[0].value, 2); near(e[1].value, 3); near(e[2].value, 4);
});

test('RSI: all rises = 100, all falls = 0, flat = 50, range always 0-100', () => {
  assert.equal(rsiSeries(bars([1, 2, 3, 4, 5, 6, 7, 8, 9]), 7).at(-1).value, 100);
  assert.equal(rsiSeries(bars([9, 8, 7, 6, 5, 4, 3, 2, 1]), 7).at(-1).value, 0);
  assert.equal(rsiSeries(bars([5, 5, 5, 5, 5, 5, 5, 5, 5]), 7).at(-1).value, 50);
  const r = rsiSeries(bars([5, 7, 4, 8, 3, 9, 2, 6, 5, 7, 6]), 7);
  assert.ok(r.every((p) => p.value >= 0 && p.value <= 100));
});

test('MACD 3-10-16: hist = line - signal; positive on a steady rise', () => {
  const m = macdSeries(bars(Array.from({ length: 60 }, (_, i) => 100 + i)));
  const s = new Map(m.signal.map((p) => [p.time, p.value]));
  for (const h of m.hist) near(h.value, m.macd.find((p) => p.time === h.time).value - s.get(h.time));
  assert.ok(m.macd.at(-1).value > 0);
});

test('Bollinger: bands = mid ± 2 sd; a squeeze starts when the width is the narrowest yet', () => {
  const cl = [...Array.from({ length: 30 }, (_, i) => 100 + (i % 2 ? 5 : -5)), ...Array.from({ length: 30 }, (_, i) => 100 + (i % 2 ? 0.5 : -0.5))];
  const b = bollSeries(bars(cl), 20, 2, 60);
  near(b.up.at(-1).value - b.mid.at(-1).value, 2 * 0.5);
  assert.ok(b.squeeze.length >= 1 && b.squeeze[0].time > bars(cl)[30].time, 'squeeze found once the range tightened');
});

test('VWAP and bands from trades, per candle bucket, shifted onto the chart level', () => {
  const tr = [{ ts: 1000_000, price: 100, size: 1, side: 'buy' }, { ts: 1001_000, price: 110, size: 3, side: 'sell' }, { ts: 1006_000, price: 90, size: 4, side: 'sell' }];
  const v = vwapSeries(tr, 0, 5, 10);
  assert.deepEqual(v.vwap.map((p) => p.time), [1000, 1005]);
  near(v.vwap[0].value, (100 + 330) / 4 + 10);
  near(v.vwap[1].value, (100 + 330 + 360) / 8 + 10);
  assert.ok(v.u1[1].value > v.vwap[1].value && v.d2[1].value < v.d1[1].value);
  assert.deepEqual(vwapSeries(tr, 1005_000, 5).vwap.map((p) => p.value), [90], 'anchored: only trades from the anchor');
});

test('CVD: taker buys minus taker sells, cumulative; volume profile and POC; big trades', () => {
  const tr = [{ ts: 0, price: 100, size: 2, side: 'buy' }, { ts: 2000, price: 101, size: 0.5, side: 'sell' }, { ts: 6000, price: 104, size: 3, side: 'sell' }];
  assert.deepEqual(cvdSeries(tr, 0, 5), [{ time: 0, value: 1.5 }, { time: 5, value: -1.5 }]);
  const vp = volumeProfile(tr, 0, 5);
  assert.deepEqual(vp.rows.map((r) => [r.price, r.vol]), [[100, 5.5]]);
  assert.equal(vp.poc, 102.5);
  assert.deepEqual(bigTrades(tr, 0, 2).map((t) => t.size), [2, 3]);
});

test('opening range: high/low of the first minute, only once the minute is over', () => {
  const c = bars([100, 105, 98, 103, 120], 600, 15);
  assert.equal(openingRange(c, 600, 60, 650), null);
  assert.deepEqual(openingRange(c, 600, 60, 700), { hi: 106, lo: 97 });
});
