import { test } from 'node:test';
import assert from 'node:assert/strict';
import { bucket, addTick, buildCandles, trimTicks, TIMEFRAMES } from '../js/tfcandles.js';

test('the owner\'s timeframes are all offered: tick, 1s, 15s, 30s, 1m, 5m (and 5s, the old default)', () => {
  assert.deepEqual(TIMEFRAMES.map((x) => x.tf), [0, 1, 5, 15, 30, 60, 300]);
});

test('bucket: whole candles, tick = its own millisecond', () => {
  assert.equal(bucket(1000_999, 1), 1000);
  assert.equal(bucket(1000_999, 15), 990);
  assert.equal(bucket(1_799_999_999_000, 300), 1_799_999_700);
  assert.equal(bucket(1000_250, 0), 1000.25);
});

test('OHLC from ticks; a late tick moves high/low but not the close; an older bar is never rewritten', () => {
  const arr = [], st = { closeMs: 0 };
  addTick(arr, 10_000, 100, 5, st); addTick(arr, 11_000, 103, 5, st); addTick(arr, 10_500, 99, 5, st);
  assert.deepEqual(arr, [{ time: 10, open: 100, high: 103, low: 99, close: 103 }]);
  addTick(arr, 15_200, 101, 5, st);
  assert.deepEqual(arr[1], { time: 15, open: 103, high: 103, low: 101, close: 101 }, 'opens at the previous close');
  assert.equal(addTick(arr, 9_000, 50, 5, st), null);
  assert.equal(arr.length, 2);
});

test('tick by tick: one bar per tick, from the previous price to this one', () => {
  const { candles } = buildCandles([{ ms: 1000_000, p: 10 }, { ms: 1000_250, p: 12 }, { ms: 1000_250, p: 11 }, { ms: 1000_900, p: 9 }], 0);
  assert.deepEqual(candles.map((c) => [c.time, c.open, c.close]), [[1000, 10, 10], [1000.25, 10, 11], [1000.9, 11, 9]]);
});

test('same ticks, every timeframe: closes agree with the last tick and highs/lows with the extremes', () => {
  const ticks = []; let p = 60000;
  for (let ms = 1_800_000_000_000; ms < 1_800_000_000_000 + 20 * 60_000; ms += 137) { p += Math.sin(ms / 7e4) * 3; ticks.push({ ms, p }); }
  for (const { tf } of TIMEFRAMES) {
    const { candles } = buildCandles(ticks, tf);
    assert.equal(candles.at(-1).close, ticks.at(-1).p, `tf ${tf}`);
    assert.equal(Math.max(...candles.map((c) => c.high)), Math.max(...ticks.map((t) => t.p)), `tf ${tf} high`);
    assert.equal(Math.min(...candles.map((c) => c.low)), Math.min(...ticks.map((t) => t.p)), `tf ${tf} low`);
    if (tf) assert.ok(candles.every((c, i) => !i || c.time - candles[i - 1].time === tf), `tf ${tf} no gaps`);
  }
});

test('1m / 5m are filled before the first tick from Coinbase minutes (newest first, [t, low, high, open, close])', () => {
  const cb = [[1200, 9, 13, 11, 12, 1], [1140, 8, 12, 10, 11, 1], [900, 5, 6, 5, 6, 1]];
  const { candles } = buildCandles([{ ms: 1260_500, p: 12.5 }], 300, cb);
  assert.deepEqual(candles[0], { time: 900, open: 5, high: 12, low: 5, close: 11 }, 'two minutes in one 5-minute bar');
  assert.deepEqual(candles[1], { time: 1200, open: 11, high: 13, low: 9, close: 12.5 }, 'the live tick continues the Coinbase 5-minute bar');
  assert.equal(buildCandles([{ ms: 1260_500, p: 12.5 }], 15, cb).candles.length, 1, 'seconds charts never use minute data');
});

test('trimTicks keeps an hour and a cap', () => {
  const t = Array.from({ length: 10 }, (_, i) => ({ ms: i * 1000, p: i }));
  assert.deepEqual(trimTicks([...t], 3000).map((x) => x.p), [6, 7, 8, 9]);
  assert.deepEqual(trimTicks([...t], 1e9, 2).map((x) => x.p), [8, 9]);
});
