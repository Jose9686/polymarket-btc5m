// node --test app/tests/whalewindow.test.mjs
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { whaleTrades, whaleTotals, runningTotals, winnerOf, tokenSides } from '../js/whalewindow.js';

const tokens = { u: 'Up', d: 'Down' };
const row = (t, asset, side, price, size, wallet = 'w1') => ({ t, asset, side, price, size, wallet, name: '' });

test('fills of one wallet, token and side within 1 s are one trade; other wallets stay apart', () => {
  const rows = [row(100, 'u', 'BUY', 0.5, 600), row(101, 'u', 'BUY', 0.5, 600), row(101, 'u', 'BUY', 0.5, 2000, 'w2'), row(110, 'u', 'BUY', 0.5, 600)];
  const tr = whaleTrades(rows, { tokens, start: 0, end: 300 });
  assert.equal(tr.length, 2); // w1's two pieces ($600) and w2's $1,000; the lone $300 at 110 is too small
  assert.deepEqual(tr.map((p) => Math.round(p.usd)), [600, 1000]);
  assert.equal(tr[0].fills, 2);
});

test('selling Down favours Up, selling Up favours Down; rows outside the window and other markets are ignored', () => {
  const rows = [row(10, 'd', 'SELL', 0.4, 2000), row(20, 'u', 'SELL', 0.5, 2000), row(400, 'u', 'BUY', 0.5, 5000), row(30, 'x', 'BUY', 0.5, 5000)];
  const tr = whaleTrades(rows, { tokens, start: 0, end: 300 });
  assert.deepEqual(tr.map((p) => p.favours), ['Up', 'Down']);
  const tot = whaleTotals(tr, 35);
  assert.equal(tot.up, 800); assert.equal(tot.down, 1000); assert.equal(tot.lean, 'Down');
  assert.equal(tot.up30, 800); assert.equal(tot.down30, 1000); // both inside the last 30 s at t=35
  assert.equal(whaleTotals(tr, 60).up30, 0); // the Up trade at 10 s has left the 30 s total
  assert.deepEqual(runningTotals(tr, 0).map((p) => [p.up, p.down]), [[0, 0], [800, 0], [800, 1000]]);
});

test('winner and token sides from a Gamma market', () => {
  const m = { closed: true, prices: [0, 1], outcomes: ['Up', 'Down'], tokens: ['a', 'b'] };
  assert.equal(winnerOf(m), 'Down'); assert.equal(winnerOf({ ...m, closed: false }), null);
  assert.deepEqual(tokenSides(m), { a: 'Up', b: 'Down' });
});

test('rate per second: live over the last 30 s and per 10 s bucket', async () => {
  const { flowRate, rateBuckets } = await import('../js/whalewindow.js');
  const tr = [{ t: 5, favours: 'Up', usd: 600 }, { t: 12, favours: 'Down', usd: 900 }, { t: 14, favours: 'Down', usd: 300 }];
  assert.deepEqual(flowRate(tr, 20), { up: 20, down: 40 }); // $600 and $1,200 over 30 s
  const b = rateBuckets(tr, 0, 30, 10);
  assert.deepEqual(b.map((x) => [x.up, x.down]), [[60, 0], [0, 120], [0, 0]]);
});
