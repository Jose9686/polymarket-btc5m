import { test } from 'node:test';
import assert from 'node:assert/strict';
import { speedSeries, speedEvents, speedText } from '../js/speed.js';

const bars = (closes, tf = 1, t0 = 1000) => closes.map((close, i) => ({ time: t0 + i * tf, close }));

test('speed is $ per second whatever the candle size', () => {
  const a = speedSeries(bars([100, 101, 102, 103, 104, 105], 1), { len: 3, ema: 1 });
  const b = speedSeries(bars([100, 115, 130, 145, 160, 175], 15), { len: 3, ema: 1 });
  assert.equal(a.at(-1).v, 1); assert.equal(b.at(-1).v, 1);
  const tick = speedSeries([{ time: 1000, close: 1 }, { time: 1000.5, close: 2 }, { time: 1000.75, close: 3 }, { time: 1001, close: 4 }], { len: 3, ema: 1 });
  assert.equal(tick[0].v, 3, 'tick bars: real time between ticks');
});

test('states: speeding vs slowing, and a turn is marked only after it happened', () => {
  const closes = [100, 102, 105, 109, 114, 118, 121, 123, 124, 124, 123, 121, 118];
  const pts = speedSeries(bars(closes), { len: 1, ema: 1 });
  assert.equal(pts[2].state, 'up'); // +4 after +3
  assert.equal(pts[5].state, 'up-slow'); // +3 after +4
  const ev = speedEvents(pts, { minSpeed: 0.5, minRun: 2 });
  assert.deepEqual(ev.map((e) => [e.kind, e.dir]), [['slowing', 'up'], ['turn', 'down']]);
  assert.ok(ev[1].time > 1000 + closes.indexOf(124), 'the turn marker is at or after the top, never before it');
  assert.match(speedText(pts), /falling, speeding up/);
});

test('a flat tape paints no markers', () => {
  const pts = speedSeries(bars([100, 100.1, 100, 100.1, 100, 100.1, 100]), { len: 1, ema: 1 });
  assert.deepEqual(speedEvents(pts, { minSpeed: 0.5 }), []);
  assert.equal(speedText([]), 'speed: waiting for prices');
});

import { speedProjection, projectionScore } from '../js/speed.js';

test('projection: a slowing rise bends and marks where it may turn, then the strike crossing', () => {
  // speed falling from +5 to +1 $/s over 5 s -> a = -1 $/s per s -> turns ~1 s ahead
  const pts = [5, 4, 3, 2, 1].map((v, i) => ({ time: 1000 + i, v, state: 'up-slow' }));
  const pr = speedProjection(pts, { price: 100, nowSec: 1004, horizon: 10, strike: 99 });
  assert.ok(pr.turn, 'turn marked');
  assert.equal(pr.turn.time, 1005);
  assert.ok(Math.abs(pr.turn.value - 100.5) < 1e-9, 'peak = v^2 / 2|a|');
  assert.ok(pr.path.every((p) => p.value >= 100 - 1e-9), 'comes back at most to the start, never past it');
  assert.equal(pr.cross, null, 'the strike below the start is not reached');
  const pr2 = speedProjection(pts, { price: 100, nowSec: 1004, horizon: 10, strike: 100.3 });
  assert.ok(pr2.cross && pr2.cross.time <= 1005, 'the strike above is crossed before the top');
});

test('projection: speeding up is a straight line at today\'s speed; flat tape draws flat; window end caps it', () => {
  const up = [1, 2, 3, 4, 5].map((v, i) => ({ time: 1000 + i, v, state: 'up' }));
  const pr = speedProjection(up, { price: 100, nowSec: 1004, horizon: 10, endSec: 1010 });
  assert.equal(pr.dir, 'up'); assert.equal(pr.turn, null);
  assert.equal(pr.path.at(-1).time, 1010, 'stops at the window end');
  assert.ok(Math.abs(pr.target - 130) < 1e-9, '5 $/s x 6 s');
  const flat = speedProjection(up.map((p) => ({ ...p, v: 0.05 })), { price: 100, nowSec: 1004 });
  assert.equal(flat.dir, 'flat'); assert.equal(flat.target, 100);
  assert.equal(speedProjection(up.slice(0, 2), { price: 100, nowSec: 1004 }), null);
});

test('projection score: right when price moved the way the guide pointed, after the horizon only', () => {
  const sc = projectionScore({ every: 0 });
  sc.add({ dir: 'up', horizon: 10 }, 100, 0); sc.add({ dir: 'down', horizon: 10 }, 100, 1); sc.add({ dir: 'flat', horizon: 10 }, 100, 2);
  sc.settle(5, 120); assert.equal(sc.stats().n, 0, 'not due yet');
  sc.settle(11, 105);
  assert.deepEqual(sc.stats(), { n: 2, right: 1, pct: 50 });
});
