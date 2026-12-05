// node --test app/tests/martingale.test.mjs
// the owner, 2026-11-20: "martingale is not per bet is a group of bets" ... "I want to be profitable in the same window".
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { netPerDollar, mgNew, mgNext, mgPlace, mgSettle, mgSold, mgSanitize, mgReset, mgAdopt, mgFromWindow, feeFor, ifWins, MIN_STAKE } from '../js/martingale.js';

const close = (a, b, eps = 0.011) => assert.ok(Math.abs(a - b) <= eps, `${a} vs ${b}`);
// place the bet mgNext sizes, filled at fillPx (default: the price it was sized at)
const bet = (s, px, side, start, fillPx = px) => {
  const nx = mgNext(s, px, { side, start });
  assert.ok(nx.stake > 0, JSON.stringify(nx));
  const qty = nx.stake / fillPx;
  mgPlace(s, { start, slug: `w${start}`, side, usd: nx.stake, qty, avg: fillPx, fee: feeFor(qty, fillPx), paper: false });
  return nx;
};

test('netPerDollar: 50c pays a bit under 1:1 after the fee', () => {
  close(netPerDollar(0.5), 1 - 0.03475, 1e-9); // $1 at 50c = 2 shares, fee 0.0695 x 2 x 0.25 = 3.475c
  assert.equal(netPerDollar(0), null); assert.equal(netPerDollar(1), null);
});

test('bet 1 is the starting bid, whatever the profit goal; a win nets what that bid makes', () => {
  const s = mgNew({ startBid: 2, target: 10, maxSteps: 5, maxStake: 50 });
  const nx = bet(s, 0.8, 'Up', 1);
  assert.equal(nx.step, 1); assert.equal(nx.stake, 2, 'a $10 goal at 80c no longer sizes bet 1 to the $50 max');
  close(mgSettle(s, 1, 'Up'), 2 * netPerDollar(0.8));
});

test('starting bid: default $1, never below $1, never above max stake, old saved settings get $1', () => {
  assert.equal(mgNext(mgNew({ target: 10, maxStake: 50 }), 0.8, { side: 'Up', start: 1 }).stake, 1);
  assert.equal(mgNext(mgNew({ startBid: 20, maxStake: 5 }), 0.5, { side: 'Up', start: 1 }).stake, 5);
  assert.equal(mgSanitize({ startBid: 0.2, plan: 1 }).startBid, 1);
  assert.equal(mgSanitize({ startBid: 5, plan: 1 }).startBid, 5);
  assert.equal(mgSanitize({ target: 10, maxStake: 50 }).startBid, 1, 'a phone saved before this change starts at $1');
});

test('after the starting bid loses ground, the next bet recovers the window plus the goal', () => {
  const s = mgNew({ startBid: 1, target: 1, maxSteps: 5, maxStake: 50 });
  bet(s, 0.5, 'Up', 1);
  const nx = bet(s, 0.4, 'Down', 1);
  assert.equal(nx.topup, true);
  assert.ok(ifWins(s.open, 'Down') >= 1 - 0.005, `Down wins -> ${ifWins(s.open, 'Down')}`);
});

test('in-window recovery: after the price turns, the next bet on the other side makes the window net the target if it wins', () => {
  const s = mgNew({ target: 1, maxSteps: 5, maxStake: 50 });
  bet(s, 0.5, 'Up', 1);                       // Up at 50c
  const nx = bet(s, 0.4, 'Down', 1);          // the market turned: Down now 40c
  assert.equal(nx.step, 2); assert.equal(nx.topup, true);
  assert.ok(ifWins(s.open, 'Down') >= 1 - 0.005, `Down wins -> ${ifWins(s.open, 'Down')}`);
  const pnl = mgSettle(s, 1, 'Down');
  assert.ok(pnl >= 1 - 0.005);
  assert.equal(s.stats.bets, 1, 'one window = one entry in the totals'); assert.equal(s.stats.cycles, 1);
  assert.equal(s.log.at(-1).side, 'Up+Down'); assert.equal(s.log.at(-1).n, 2);
});

test('a covered side asks for nothing; the next window starts fresh even after a loss', () => {
  const s = mgNew({ target: 1, maxSteps: 5, maxStake: 50 });
  bet(s, 0.5, 'Up', 1);
  const again = mgNext(s, 0.5, { side: 'Up', start: 1 });
  assert.equal(again.stake, null); assert.equal(again.covered, true);
  assert.equal(mgNext(s, 0.5, { side: 'Up', start: 2 }).stake, null, 'next window waits for this result');
  const lost = mgSettle(s, 1, 'Down');
  assert.ok(lost < 0); assert.equal(s.stats.busts, 1);
  const nx = mgNext(s, 0.5, { side: 'Up', start: 2 });
  assert.equal(nx.step, 1); assert.equal(nx.stake, 1); // no carry-over from the lost window: back to the starting bid
});

test('max steps = max bets in one window; max stake = the window total', () => {
  const s = mgNew({ target: 1, maxSteps: 2, maxStake: 50 });
  bet(s, 0.5, 'Up', 1); bet(s, 0.4, 'Down', 1);
  const nx = mgNext(s, 0.3, { side: 'Up', start: 1 });
  assert.equal(nx.stake, null); assert.match(nx.why, /2 bets is your max/);
  const t = mgNew({ target: 1, maxSteps: 9, maxStake: 4 });
  bet(t, 0.5, 'Up', 1);
  const top = mgNext(t, 0.8, { side: 'Down', start: 1 }); // at 80c it needs more than the room left
  assert.ok(top.stake <= 4 + ifWins(t.open, 'Up') + 1e-9); assert.match(top.why, /left under your \$4 max/); // worst result AFTER the bet stays within $4 (0450z)
});

test('stakes never pass the max and never go under the minimum', () => {
  const s = mgNew({ target: 0.01, maxSteps: 10, maxStake: 3 });
  assert.equal(mgNext(s, 0.5).stake, MIN_STAKE);
  assert.ok(mgNext(mgNew({ target: 5, maxStake: 3 }), 0.97).stake <= 3);
});

test('settle only matches its own window and a real winner', () => {
  const s = mgNew();
  bet(s, 0.5, 'Up', 7);
  assert.throws(() => mgPlace(s, { start: 8, side: 'Up', avg: 0.5, usd: 1, qty: 2 }));
  assert.equal(mgSettle(s, 8, 'Up'), null);
  assert.equal(mgSettle(s, 7, 'sideways'), null);
  assert.ok(mgSettle(s, 7, 'Up') > 0);
});

test('a sell in the window counts its proceeds', () => {
  const s = mgNew({ target: 1, maxStake: 50 });
  bet(s, 0.5, 'Up', 1);
  const { usd, fee } = s.open, qty = s.open.legs.Up;
  mgSold(s, 'w1', qty, usd + 0.5, 'Up'); // sold everything for 50c over cost
  close(mgSettle(s, 1, 'Down'), 0.5 - fee);
});

test('sized at the worst fill (ask + 3c room): any fill at or under it still nets the target', () => {
  for (const fillPx of [0.42, 0.435, 0.45]) {
    const s = mgNew({ target: 1, maxSteps: 6, maxStake: 1000 });
    bet(s, 0.5, 'Up', 1);
    bet(s, 0.45, 'Down', 1, fillPx); // Down ask 0.42 + 3c room
    assert.ok(mgSettle(s, 1, 'Down') >= 1 - 0.005, `fill ${fillPx}`);
  }
});

test('sanitize and reset; a one-sided group saved by the old version still settles', () => {
  const s = mgSanitize({ target: 'x', maxSteps: 99, maxStake: -1, on: 1 });
  assert.equal(s.target, 0.25); assert.equal(s.maxSteps, 4); assert.equal(s.maxStake, 10); assert.equal(s.on, true);
  const o = mgSanitize({ open: { start: 5, slug: 'w5', side: 'Up', usd: 2, qty: 4, avg: 0.5, fee: 0, sold: 0, step: 1 } });
  close(mgSettle(o, 5, 'Up'), 2);
  mgReset(s); assert.equal(s.open, null);
});

test('the owner\'s rule: after a losing sell, the next bet recovers the loss (fees on both legs) plus 1 cent, same window', () => {
  const s = mgNew({ target: 0.01 });
  const start = 4;
  mgPlace(s, { start, slug: 'w4', side: 'Up', usd: 5, qty: 10, avg: 0.5, fee: feeFor(10, 0.5), paper: false });
  mgSold(s, 'w4', 10, 3.5 - feeFor(10, 0.35), 'Up'); // sold all at 35c: lost $1.50 plus both fees
  const lost = -ifWins(s.open, 'Down');
  const nx = mgNext(s, 0.62, { side: 'Down', start });
  const qty = nx.stake / 0.62;
  mgPlace(s, { start, slug: 'w4', side: 'Down', usd: nx.stake, qty, avg: 0.62, fee: feeFor(qty, 0.62), paper: false });
  const pnl = mgSettle(s, start, 'Down');
  assert.ok(lost > 1.5 && pnl >= 0.01 - 0.005 && pnl < 0.05, `lost ${lost}, net ${pnl}`);
});

test('a sell bigger than the group\'s own shares only credits the group\'s part (2026-11-20 11:40: +$116.70 on a $9.64 bet)', () => {
  const s = mgNew({ target: 0.01, maxStake: 50 });
  mgPlace(s, { start: 1, slug: 'w1', side: 'Up', usd: 9.64, qty: 11.62, avg: 0.83, fee: 0.14, paper: false });
  mgSold(s, 'w1', 129.62, 115.36 - 1.08, 'Up'); // the sell included 118 shares bought by other buttons
  close(s.open.sold, (115.36 - 1.08) * (11.62 / 129.62), 0.011);
  assert.equal(s.open.legs.Up, 0);
  mgSold(s, 'w1', 32.92, 10.6, 'Down'); // a side the group never bought: not its money
  close(s.open.sold, (115.36 - 1.08) * (11.62 / 129.62), 0.011);
  assert.ok(mgSettle(s, 1, 'Up') < 1.0, 'about +$0.47, not +$116');
});

test('a held side that already wins money is not topped up to the goal (no $1, $1, $1 ... on the same side)', () => {
  const s = mgNew({ startBid: 1, target: 10, maxSteps: 10, maxStake: 50 });
  bet(s, 0.5, 'Up', 1);
  const same = mgNext(s, 0.5, { side: 'Up', start: 1 });
  assert.equal(same.stake, null); assert.equal(same.covered, true);
  const other = mgNext(s, 0.5, { side: 'Down', start: 1 }); // recovery: the $1 lost plus the $10 goal
  assert.ok(other.stake > 10, JSON.stringify(other));
});

test('settings plan 1: a phone saved before it gets $1 start, $0.25 goal, 4 bets, $10 a window, once', () => {
  const old = mgSanitize({ on: true, real: true, target: 10, maxStake: 50, maxSteps: 10 });
  assert.deepEqual([old.startBid, old.target, old.maxSteps, old.maxStake, old.on, old.real], [1, 0.25, 4, 10, true, true]);
  const mine = mgSanitize({ ...old, target: 2, maxStake: 20 });
  assert.deepEqual([mine.target, mine.maxStake], [2, 20], 'his own changes after the plan stick');
});

test('sure bet: the first bet is starting bid x Sure bet only when sure; recovery bets unchanged; never past max stake', () => {
  const s = mgNew({ startBid: 2, sureX: 3, target: 0.25, maxStake: 50 });
  assert.equal(mgNext(s, 0.6, { side: 'Up', start: 1 }).stake, 2);
  const nx = mgNext(s, 0.6, { side: 'Up', start: 1, sure: true });
  assert.equal(nx.stake, 6); assert.equal(nx.sure, true);
  assert.equal(mgNext(mgNew({ startBid: 5, sureX: 4, maxStake: 10 }), 0.6, { side: 'Up', start: 1, sure: true }).stake, 10);
  assert.equal(mgSanitize({ sureX: 50 }).sureX, 2); assert.equal(mgSanitize({}).sureX, 2);
  bet(s, 0.6, 'Up', 1);
  const rec = mgNext(s, 0.4, { side: 'Down', start: 1, sure: true });
  assert.equal(rec.topup, true); assert.ok(!rec.sure, 'sure only sizes the first bet');
});

test('regular bets made before Martingale was pressed become the window group; the next bet recovers them', async () => {
  const { windowBook } = await import('../js/recovery.js');
  const s = mgNew({ startBid: 1, target: 0.25, maxSteps: 4, maxStake: 50 });
  const book = windowBook({ netPosition: -20, cost: 17, realized: -3 }); // 20 Down bought for $17, $3 already lost on a sell
  assert.equal(mgAdopt(s, { start: 7, slug: 'w7', iv: '5m', book }), true);
  assert.equal(s.open.adopted, true); assert.equal(s.open.legs.Down, 20);
  close(ifWins(s.open, 'Up'), -3 - 17 - book.buyFee);
  const nx = mgNext(s, 0.5, { side: 'Up', start: 7 });
  assert.equal(nx.topup, true);
  const qty = nx.stake / 0.5;
  mgPlace(s, { start: 7, slug: 'w7', side: 'Up', usd: nx.stake, qty, avg: 0.5, fee: feeFor(qty, 0.5), paper: false });
  assert.ok(ifWins(s.open, 'Up') >= 0.25 - 0.005, `Up wins -> ${ifWins(s.open, 'Up')}`);
  // a regular bet after that (the book now shows the martingale Up plus 10 more Up bought by hand) is counted too
  const upQty = s.open.legs.Up;
  assert.equal(mgAdopt(s, { start: 7, slug: 'w7', iv: '5m', book: windowBook({ netPosition: upQty + 10, cost: nx.stake + 5, realized: -3 - 17 }) }), true);
  assert.equal(s.open.legs.Up, upQty + 10); assert.equal(s.open.legs.Down, undefined);
  assert.equal(mgAdopt(s, { start: 7, slug: 'w7', iv: '5m', book: windowBook({ netPosition: upQty + 10, cost: nx.stake + 5, realized: -3 - 17 }) }), false, 'no change, no write');
  assert.equal(mgAdopt(s, { start: 9, slug: 'w9', iv: '5m', book }), false, 'another window never overwrites an open group');
  assert.equal(mgAdopt(mgNew(), { start: 8, slug: 'w8', iv: '5m', book: windowBook(null) }), false, 'nothing held: nothing to adopt');
});

test('real mode: a paper group of this window is replaced by the account (the owner, 2026-11-25 screenshot: $178.25 shown, account $19.58)', async () => {
  const { windowBook } = await import('../js/recovery.js');
  const s = mgNew({ startBid: 21, target: 7, maxSteps: 8, maxStake: 280 });
  mgPlace(s, { start: 9, slug: 'w9', iv: '5m', side: 'Up', usd: 30, qty: 30, avg: 0.99, fee: 0, paper: true });
  mgPlace(s, { start: 9, slug: 'w9', iv: '5m', side: 'Down', usd: 148.25, qty: 185.6, avg: 0.8, fee: 0, paper: true });
  assert.equal(s.open.paper, true);
  const book = windowBook({ netPosition: -23.59, cost: 19.58, realized: 0 });
  assert.equal(mgAdopt(s, { start: 9, slug: 'w9', iv: '5m', book }), true);
  assert.ok(!s.open.paper); close(s.open.usd, 19.58); close(s.open.legs.Down, 23.59); assert.equal(s.open.legs.Up, undefined);
  // and with nothing held in the account, the paper group is simply cleared
  const t = mgNew({ startBid: 21, target: 7, maxSteps: 8, maxStake: 280 });
  mgPlace(t, { start: 9, slug: 'w9', iv: '5m', side: 'Up', usd: 30, qty: 30, avg: 0.99, fee: 0, paper: true });
  assert.equal(mgAdopt(t, { start: 9, slug: 'w9', iv: '5m', book: windowBook({ netPosition: 0, cost: 0, realized: 0 }) }), true);
  assert.equal(t.open, null);
});

test('real mode: the server window (own fills) wins over a netted exchange book (0230z: page +$5.78, truth -$70.80)', () => {
  const s = mgNew(); s.real = true;
  const w = { slug: 'x', legs: { Down: 23.8, Up: 23.8 }, usd: 138.75, fee: 1.63, sold: 45.78, n: 2 };
  assert.equal(mgFromWindow(s, { start: 1, slug: 'x', iv: '5m', w }), true);
  assert.ok(Math.abs(ifWins(s.open, 'Up') + 70.8) < 0.01);
  assert.ok(Math.abs(ifWins(s.open, 'Down') + 70.8) < 0.01);
  assert.equal(mgFromWindow(s, { start: 1, slug: 'x', iv: '5m', w }), false);
  assert.equal(mgFromWindow(mgNew(), { start: 1, slug: 'y', iv: '5m', w }), false);
});
