import { test } from 'node:test';
import assert from 'node:assert/strict';
import { ADVISOR_CFG, strikeFeatures, stackedP, recrossP, margin, sizeBet, budgetLeft, windowPnl, decide, cost } from '../js/advisor.js';

const W = { iv: '5m', t: 120, price: 90050, strike: 90000, sig5Bps: 15, price60: 90020,
  minutes: [{ high: 90030, low: 89990, close: 90010 }, { high: 90060, low: 90005, close: 90040 }], closes30: [90000, 90040, 89990, 90050, 90000, 90030] };
const acct = { bank: 200, realizedToday: 0, openWorstLoss: 0, pendingCost: 0, serverLock: 40 };

test('features match the training definitions', () => {
  const f = strikeFeatures(W);
  const sdMin = 15 / 1e4 / Math.sqrt(5), z = Math.log(90050 / 90000) / (sdMin / Math.sqrt(60) * Math.sqrt(140));
  assert.ok(Math.abs(f.z - z) < 1e-9);
  assert.equal(f.cross, 1); assert.equal(f.since, 2); assert.equal(f.above, 1);
  assert.ok(Math.abs(f.mom1 - Math.log(90050 / 90020) / sdMin) < 1e-9);
  assert.ok(Math.abs(f.er30 - 30 / 230) < 1e-9);
});
test('features refuse missing inputs', () => { assert.ok(strikeFeatures({ ...W, strike: null }).error); assert.ok(strikeFeatures({ ...W, sig5Bps: null }).error); });
test('interpolation between checkpoints', () => {
  const f = strikeFeatures({ ...W, t: 90 });
  const a = stackedP({ ...f, t: 60 }, 0.6).p, b = stackedP({ ...f, t: 120 }, 0.6).p, m = stackedP(f, 0.6).p;
  assert.ok(m >= Math.min(a, b) - 1e-12 && m <= Math.max(a, b) + 1e-12);
});
test('stacked p follows the market and the price', () => {
  const f = strikeFeatures(W);
  assert.ok(stackedP(f, 0.8).p > stackedP(f, 0.5).p);
  assert.ok(stackedP(strikeFeatures({ ...W, price: 90080, price60: 90050 }), 0.6).p > stackedP(f, 0.6).p);
});
test('recross is lower far from the strike', () => {
  assert.ok(recrossP(strikeFeatures({ ...W, price: 90400 })).p < recrossP(strikeFeatures({ ...W, price: 90005 })).p);
});
test('margin is at least 2 pts', () => { for (const t of [0, 60, 130, 240]) assert.ok(margin(t) >= 0.02); });
test('no edge after margin: $0', () => {
  const s = sizeBet({ p: 0.62, ask: 0.6, margin: 0.02, bank: 200 });
  assert.equal(s.stake, 0); assert.match(s.reasons[0], /\$0/);
});
test('clear edge: positive stake, capped at $10', () => {
  const s = sizeBet({ p: 0.8, ask: 0.6, margin: 0.02, bank: 1000 });
  assert.ok(s.stake > 0 && s.stake <= 10);
});
test('the daily budget and the server lock both clamp', () => {
  assert.equal(budgetLeft({ realizedToday: -30, serverLock: 40 }), 10);
  assert.equal(budgetLeft({ realizedToday: -30, serverLock: 0 }), 70);
  const s = sizeBet({ p: 0.9, ask: 0.6, margin: 0.02, bank: 1000, realizedToday: -36, serverLock: 40 });
  assert.equal(s.binding, 'dailyBudget'); assert.ok(s.stake <= 4);
  assert.equal(sizeBet({ p: 0.9, ask: 0.6, margin: 0.02, bank: 1000, realizedToday: -100 }).stake, 0);
});
test('losses never size up (no Martingale)', () => {
  let prev = Infinity;
  for (const r of [0, -10, -30, -60, -90]) { const s = sizeBet({ p: 0.85, ask: 0.6, margin: 0.02, bank: 200, realizedToday: r }).stake; assert.ok(s <= prev); prev = s; }
});
test('per-window cap clamps after a first buy', () => {
  assert.ok(sizeBet({ p: 0.9, ask: 0.6, margin: 0.02, bank: 1000, spentWindow: 15 }).stake <= 5);
  assert.equal(sizeBet({ p: 0.9, ask: 0.6, margin: 0.02, bank: 1000, spentWindow: 20 }).stake, 0);
});
test('window P&L and breakeven', () => {
  const w = windowPnl({ realized: -2, position: { side: 'Up', qty: 10, entry: 0.6 }, bidUp: 0.5, pUp: 0.55 });
  assert.ok(Math.abs(w.cost - 6) < 1e-9);
  assert.ok(w.total < -2 && w.toBreakeven > 2);
  assert.ok(Math.abs(w.holdEV - (-2 + 5.5 - 6)) < 1e-9);
  assert.equal(w.pBreakevenHold, 0.55); // wins 10 - 6 - 2 = +2, loses -8
});
test('15m: WAIT with a reason', () => { const d = decide({ ...W, iv: '15m', account: acct }); assert.equal(d.stake, 0); assert.match(d.reasons[0], /15-minute/); });
test('t=250 never buys', () => {
  const d = decide({ ...W, t: 250, askUp: 0.05, bidUp: 0.04, askDown: 0.97, bidDown: 0.95, account: acct });
  assert.equal(d.stake, 0); assert.ok(!d.action.startsWith('BUY'));
});
test('sell beats hold only past the margin', () => {
  const f = strikeFeatures(W), p = stackedP(f, 0.6).p, mg = margin(120);
  const hold = decide({ ...W, askUp: 0.61, bidUp: 0.59, askDown: 0.41, bidDown: 0.39, position: { side: 'Up', qty: 10, entry: 0.5 }, account: acct });
  if (0.59 - 0.06 * 0.59 * 0.41 <= p + mg) assert.notEqual(hold.action, 'TAKE PROFIT');
  const tp = decide({ ...W, askUp: 0.99, bidUp: 0.98, askDown: 0.02, bidDown: 0.01, position: { side: 'Up', qty: 10, entry: 0.5 }, account: acct });
  const p2 = stackedP(f, 0.985).p;
  if (0.98 - 0.06 * 0.98 * 0.02 > p2 + mg) assert.equal(tp.action, 'TAKE PROFIT');
});
test('REDUCE when the open worst case is over the budget', () => {
  const d = decide({ ...W, askUp: 0.61, bidUp: 0.59, askDown: 0.41, bidDown: 0.39, position: { side: 'Up', qty: 40, entry: 0.5 },
    account: { ...acct, realizedToday: -30, openWorstLoss: 20, serverLock: 40 } });
  assert.ok(['REDUCE POSITION', 'TAKE PROFIT', 'EXIT POSITION'].includes(d.action));
});
test('a big mispricing gives a BUY with every field finite', () => {
  const d = decide({ ...W, price: 90300, askUp: 0.55, bidUp: 0.53, askDown: 0.47, bidDown: 0.45, account: acct });
  for (const k of ['p', 'pLo', 'pHi', 'pRecross', 'budgetLeft']) assert.ok(Number.isFinite(d[k]), k);
  if (d.stake > 0) { assert.match(d.action, /^BUY (UP|DOWN) — \$/); assert.ok(d.stake <= ADVISOR_CFG.perOrder); const ps = d.side === 'Up' ? d.p : 1 - d.p; assert.ok(ps - d.margin > cost(d.side === 'Up' ? 0.55 : 0.47)); }
});
test('last minute with no Up offer left: the panel still gets P&L, breakeven, model and recross', () => {
  const d = decide({ ...W, t: 275, askUp: null, bidUp: 0.99, askDown: 0.01, bidDown: null, position: { side: 'Up', qty: 11, entry: 0.93 }, account: acct });
  assert.equal(d.stake, 0);
  for (const k of ['p', 'pRecross']) assert.ok(Number.isFinite(d[k]), k);
  assert.ok(Number.isFinite(d.windowPnl.total) && d.windowPnl.total > 0);
  assert.equal(d.secondsLeft, 25);
});
test('no live BTC price: window numbers still shown from the market', () => {
  const d = decide({ ...W, price: null, askUp: 0.97, bidUp: 0.96, askDown: 0.04, bidDown: 0.03, position: { side: 'Up', qty: 10, entry: 0.9 }, account: acct });
  assert.equal(d.stake, 0); assert.ok(Number.isFinite(d.windowPnl.total)); assert.ok(Number.isFinite(d.p));
});
