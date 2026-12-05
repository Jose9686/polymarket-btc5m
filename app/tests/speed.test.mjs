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
