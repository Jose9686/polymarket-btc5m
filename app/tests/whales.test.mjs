// node --test app/tests/whales.test.mjs
// Whale logic on REAL Polymarket trade rows (tests/fixtures/whale_trades.json: the desk's cached
// Data API rows, reshaped to /trades rows). Expected numbers were computed independently in Python
// from the same rows (see the comments), not by this code.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { WhaleBook, normTrade, favored, favorUsd, lookbackSeconds, summarizeHolders, attachWhaleFlow, signedUsd, shortWallet } from '../js/whales.js';
import { PolymarketAPI } from '../js/api.js';
import { IndicatorInstance } from '../js/indicators/engine.js';
import { samplesToBars } from '../js/candles.js';

const FX = JSON.parse(readFileSync(new URL('./fixtures/whale_trades.json', import.meta.url)));
const MLB = FX.markets['mlb-lad-atl-2026-08-27']; // outcome 0 = Dodgers, 1 = Braves
const TOP = '0xc7e3575c5218e6ded72a9a0382aad38695e9ec8b', DJ = MLB.rows.find((r) => r.name === 'trader3').proxyWallet;
const near = (a, e, tol = 0.01, msg = '') => assert.ok(Math.abs(a - e) <= tol, `${msg} ${a} != ${e}`);
const book = (opts = {}) => { const b = new WhaleBook({ minUsd: 1000, now: () => 1787890000, ...opts }); b.add(MLB.rows.map(PolymarketAPI.tradeRow)); return b; };

test('api rows keep the wallet, name and outcome', () => {
  const r = PolymarketAPI.tradeRow(MLB.rows[0]);
  assert.equal(r.wallet, MLB.rows[0].proxyWallet.toLowerCase());
  assert.ok(r.name);
  assert.equal(r.outcome, MLB.rows[0].outcome);
  const n = normTrade(r);
  near(n.usd, MLB.rows[0].price * MLB.rows[0].size, 1e-9);
});

test('side a trade favors, and its favor dollars', () => {
  assert.equal(favored({ side: 'BUY', oi: 1 }), 1);
  assert.equal(favored({ side: 'SELL', oi: 1 }), 0);
  assert.equal(favored({ side: 'SELL', oi: 1 }, 3), null);
  // Selling at 99.9c to take profit is a tiny bet against, not a huge one.
  near(favorUsd({ side: 'SELL', oi: 1, size: 369746.3, price: 0.999 }), 369.7463, 0.01);
  near(favorUsd({ side: 'BUY', oi: 0, size: 100, price: 0.3 }), 30, 1e-9);
});

test('whale wallets are by total traded, so split orders count', () => {
  const b = book(), s = b.summary();
  // Python: gross wallet A 563856.52, wallet B 13599.78 (45 fills, none above $8.8K), wallet C 925.91.
  assert.equal(s.whaleCount, 2);
  assert.deepEqual(s.wallets.map((w) => w.wallet), [TOP, DJ]);
  near(s.wallets[0].gross, 563856.5237, 0.01);
  near(s.wallets[1].gross, 13599.7785, 0.01);
  assert.ok(!s.wallets.some((w) => w.gross < 1000));
});

test('which side the whales favor (real Dodgers-Braves trades)', () => {
  const s = book().summary();
  // Python: favor $ [Dodgers 369.7463, Braves 272348.5346]; bought [0, 194480.0]; sold [13599.7785, 369376.5237].
  near(s.favorUsd[0], 369.7463, 0.01, 'favor Dodgers');
  near(s.favorUsd[1], 272348.5346, 0.01, 'favor Braves');
  near(s.buyUsd[1], 194480.0, 0.01); near(s.sellUsd[0], 13599.7785, 0.01); near(s.sellUsd[1], 369376.5237, 0.01);
  assert.equal(s.favors, 1);
  assert.ok(s.lean > 0.99);
  assert.equal(s.sells.length, 45);
  assert.ok(s.sells[0].t >= s.sells.at(-1).t, 'sells newest first');
  const k = s.wallets[0];
  assert.equal(k.favors, 1); // bought Braves, sold them at 99.9c: still a Braves whale
  near(k.netShares[1], 0, 0.01); // and now flat
  assert.equal(k.lastSell.oi, 1);
});

test('raising the minimum drops the smaller whale', () => {
  const b = book(); b.minUsd = 20000;
  assert.deepEqual(b.summary().wallets.map((w) => w.wallet), [TOP]);
});

test('sell markers group a whale\'s fills inside one bar', () => {
  const m = book().markers({ tfSec: 300 });
  // Python, 5-minute buckets: wallet B Dodgers 12816.73 (1787880000) and 783.04 (1787880300); wallet A Braves 369376.52.
  assert.equal(m.length, 3);
  assert.ok(m.every((x) => x.side === 'SELL'));
  near(m[0].usd, 12816.73, 0.01); assert.equal(m[0].wallet, DJ); assert.equal(m[0].oi, 0);
  near(m[1].usd, 783.04, 0.01);
  near(m[2].usd, 369376.52, 0.01); assert.equal(m[2].oi, 1);
  const withBuys = book().markers({ tfSec: 300, showBuys: true });
  assert.equal(withBuys.length, 4);
  assert.equal(withBuys.filter((x) => x.side === 'BUY')[0].wallet, TOP);
  assert.equal(book().markers({ tfSec: 0 }).length, new Set(MLB.rows.filter((r) => r.side === 'SELL' && r.proxyWallet !== '0xc3acf5').map((r) => r.timestamp + r.proxyWallet)).size);
});

test('rows are deduped, and only new whale sells alert', () => {
  const b = new WhaleBook({ minUsd: 1000, now: () => 1787890000 });
  const rows = MLB.rows.map(PolymarketAPI.tradeRow);
  const older = rows.filter((r) => r.t < 1787881000), newest = rows.filter((r) => r.t >= 1787881000);
  b.add(older);
  assert.equal(b.add(older).length, 0, 'same rows twice add nothing');
  const fresh = b.add(rows); // a poll returns everything again plus the new row
  assert.equal(fresh.length, newest.length);
  const alerts = b.newSells(fresh);
  assert.equal(alerts.length, 1);
  assert.equal(alerts[0].wallet, TOP);
  near(alerts[0].usd, 369376.52, 0.01);
});

test('lookback: whole window for 5/15-minute markets, 24 h otherwise', () => {
  assert.equal(lookbackSeconds('auto', { recurring: true }), null);
  assert.equal(lookbackSeconds('auto', { recurring: false }), 86400);
  assert.equal(lookbackSeconds('3600'), 3600);
  assert.equal(lookbackSeconds('all'), null);
  // An hour before the last trade: only Braves sale by top trader is in range, so he is the only whale.
  const b = book({ lookback: 3600, now: () => 1787881257 + 60 });
  const s = b.summary();
  assert.ok(s.wallets.every((w) => w.wallet === TOP || w.wallet === DJ));
  assert.equal(b.inRange().every((t) => t.t >= 1787881317 - 3600), true);
});

test('a 5-minute BTC window: one buyer of Down in three fills', () => {
  const m = FX.markets['btc-updown-5m-1787774400'];
  const b = new WhaleBook({ minUsd: 250, now: () => 1787774700 });
  b.add(m.rows.map(PolymarketAPI.tradeRow));
  const s = b.summary();
  assert.equal(s.whaleCount, 1); // ~$100 per fill, ~$300 in total: a whale at $250 only because totals count
  near(s.whaleGross, m.rows.reduce((a, r) => a + r.price * r.size, 0), 1e-9);
  assert.equal(s.favors, 1);
  assert.equal(s.sells.length, 0);
  b.minUsd = 400;
  assert.equal(b.summary().whaleCount, 0);
});

test('holders: shares per side from the /holders answer', () => {
  const market = { tokens: MLB.tokens };
  const resp = [
    { token: MLB.tokens[0], holders: [{ proxyWallet: '0xAA', amount: 5000, outcomeIndex: 0, name: 'a' }, { proxyWallet: '0xbb', amount: 1500, outcomeIndex: 0, pseudonym: 'b' }] },
    { token: MLB.tokens[1], holders: [{ proxyWallet: '0xcc', amount: 900, name: 'c' }, { proxyWallet: '0xdd', amount: 0 }] },
  ];
  const h = summarizeHolders(resp, market);
  assert.equal(h.outcomes[0].shares, 6500);
  assert.equal(h.outcomes[1].shares, 900); // no outcomeIndex: taken from the token; zero amounts dropped
  assert.equal(h.outcomes[0].top[0].wallet, '0xaa');
  assert.equal(h.outcomes[0].top[1].name, 'b');
  assert.equal(h.favors, 0);
  near(h.lean, 6500 / 7400, 1e-12);
  assert.equal(summarizeHolders(null, market).favors, null);
});

test('Whale Flow indicator: per-bar net, both outcomes, incremental = full', () => {
  const rows = MLB.rows.map(PolymarketAPI.tradeRow).map((t) => ({ ...t, oi: +t.outcomeIndex }));
  const bars = samplesToBars(rows.map((t) => ({ t: t.t, p: t.oi === 0 ? t.price : 1 - t.price })), 300);
  attachWhaleFlow(bars, rows, 300, 0, 0); // charting the Dodgers
  const ctx = { tfSec: 300, availability: { trades: { ok: true } } };
  const ind = new IndicatorInstance('wflow', { params: { minUsd: 500, cum: 'yes' } });
  ind.computeAll(bars, ctx);
  // Expected from the rows directly: Dodgers-signed favor $ of trades >= $500, per 5-minute bar.
  const want = bars.map((b) => rows.filter((t) => Math.floor(t.t / 300) * 300 === b.time).map((t) => signedUsd(t, 0)).filter((v) => Math.abs(v) >= 500).reduce((a, v) => a + v, 0));
  for (let i = 0; i < bars.length; i++) near(ind.out.net[i], want[i], 1e-6, `bar ${i}`);
  near(ind.out.cum.at(-1), want.reduce((a, b) => a + b, 0), 1e-6);
  // the Braves whale's 199K buy shows as a big negative bar for the Dodgers
  assert.ok(Math.min(...ind.out.net) < -190000);
  const inc = new IndicatorInstance('wflow', { params: { minUsd: 500, cum: 'yes' } });
  inc.computeAll(bars.slice(0, 1), ctx);
  const grow = bars.slice(0, 1);
  for (let i = 1; i < bars.length; i++) { grow.push({ ...bars[i], flow: [] }); inc.updateTail(grow, ctx); grow[i] = bars[i]; inc.updateTail(grow, ctx); }
  for (let i = 0; i < bars.length; i++) near(inc.out.net[i], ind.out.net[i], 1e-9);
  // Before trade coverage the bar has no flow and the indicator draws nothing there.
  const b2 = samplesToBars([{ t: 0, p: 0.5 }, ...rows.map((t) => ({ t: t.t, p: 0.5 }))], 300);
  attachWhaleFlow(b2, rows, 300, rows[0].t, 0);
  assert.equal(b2[0].flow, null);
  const i2 = new IndicatorInstance('wflow'); i2.computeAll(b2, ctx);
  assert.equal(i2.out.net[0], null);
  assert.match(new IndicatorInstance('wflow').unavailable({ availability: { trades: { ok: false, reason: 'Loading real trades…' } } }), /Loading/);
});

test('short wallet', () => { assert.equal(shortWallet(TOP), '0xc7e3…ec8b'); });
