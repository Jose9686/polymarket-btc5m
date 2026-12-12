// node --test app/tests/whalemeter.test.mjs
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { WhaleMeter, meterText } from '../js/whalemeter.js';

test('split fills in one instant merge into one whale print', () => {
  const m = new WhaleMeter({ minUsd: 500 });
  m.add({ side: 'Up', taker: 'BUY', price: 0.5, size: 600, tsMs: 1000 }); // $300
  m.add({ side: 'Up', taker: 'BUY', price: 0.5, size: 600, tsMs: 1100 }); // +$300 -> one $600 print
  m.add({ side: 'Up', taker: 'BUY', price: 0.5, size: 100, tsMs: 5000 }); // separate, small
  const r = m.read(6000);
  assert.equal(r.n, 1); assert.equal(r.up, 600); assert.equal(r.down, 0); assert.equal(r.lean, 'Up');
});

test('selling Up favours Down; old prints leave the 30 s total', () => {
  const m = new WhaleMeter({ minUsd: 500 });
  m.add({ side: 'Up', taker: 'SELL', price: 0.4, size: 2000, tsMs: 0 }); // $800 for Down
  m.add({ side: 'Down', taker: 'SELL', price: 0.3, size: 2000, tsMs: 40000 }); // $600 for Up
  const r = m.read(50000);
  assert.equal(r.down, 800); assert.equal(r.up, 600);
  assert.equal(r.down30, 0); assert.equal(r.up30, 600); assert.equal(r.lean, 'Down'); // whole window: $800 >= 1.2 x $600
});

test('reset clears the window, bad rows are ignored, text reads plainly', () => {
  const m = new WhaleMeter();
  m.add({ side: 'Up', taker: 'BUY', price: 0.9, size: 1000, tsMs: 0 });
  m.add({ side: 'Foo', taker: 'BUY', price: 0.9, size: 1e6, tsMs: 1 });
  assert.equal(meterText(m.read(10)), '🐋 Polymarket whales: BULLISH 🟢');
  m.reset(300);
  assert.equal(m.read(10).n, 0);
  assert.equal(meterText(m.read(10)), '🐋 Polymarket whales: no big trades yet');
});

test('top-trader line shows only the live window and the verdict', async () => {
  const { walletText } = await import('../js/whalemeter.js');
  const on = { show: true };
  assert.equal(walletText({ rating: { verdict: 'FAIL' }, live: { start: 0, up: 1, down: 2 } }, 300), ''); // off the window view by default
  assert.equal(walletText(null, 300, on), '');
  assert.match(walletText({ rating: { verdict: 'FAIL' }, live: { start: 0, up: 1, down: 2 } }, 300, on), /nothing yet.*FAIL/);
  assert.match(walletText({ rating: { verdict: 'PASS' }, live: { start: 300, up: 1500, down: 20, lag_s: 4.2 } }, 300, on), /Up \$1\.5K · Down \$20 · 4 s behind · rating test PASS/);
});

test('bull, bear or mixed: one side needs 1.2x the other', async () => {
  const { verdictOf } = await import('../js/whalemeter.js');
  assert.equal(verdictOf(0, 0), null); assert.equal(verdictOf(1200, 1000), 'Up'); assert.equal(verdictOf(1100, 1000), 'Mixed');
  assert.equal(verdictOf(0, 600), 'Down'); assert.equal(verdictOf(702, 7300), 'Down');
});

test('Bitcoin exchange line: buy vs sell gives bull or bear', async () => {
  const { lineText } = await import('../js/btcwhaleline.js');
  assert.equal(lineText({ windows: [{ wbuy: 3e6, wsell: 1e6 }] }), '🐳 Bitcoin whales: BULLISH 🟢 this window');
  assert.equal(lineText({ windows: [{ wbuy: 0, wsell: 5e5 }] }), '🐳 Bitcoin whales: BEARISH 🔴 this window');
  assert.equal(lineText({ windows: [{ wbuy: 0, wsell: 0 }] }), '🐳 Bitcoin whales: no big trades yet this window');
  const rolling = { '15m': { wbuy: 2e6, wsell: 1e6 }, '30m': { wbuy: 1e6, wsell: 1.1e6 }, '1h': { wbuy: 0, wsell: 4e6 }, '1d': { wbuy: 0, wsell: 0 } };
  assert.equal(lineText({ windows: [{ wbuy: 0, wsell: 5e5 }], rolling }), '🐳 Bitcoin whales: BEARISH 🔴 this window · 15m 🟢 · 30m ⚪ · 1h 🔴 · 1 day –');
  assert.equal(lineText({ off: true }), '');
});
