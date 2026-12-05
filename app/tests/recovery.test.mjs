// node --test app/tests/recovery.test.mjs
// the owner, 2026-11-20: same-window recovery. The 15 scenarios from his spec, on the exchange's own per-market numbers.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { windowBook, netIfWins, recoveryStake, recoveryView } from '../js/recovery.js';
import { netPerDollar, feeFor } from '../js/martingale.js';

const close = (a, b, eps = 0.011) => assert.ok(Math.abs(a - b) <= eps, `${a} vs ${b}`);

// A stand-in for Polymarket US's position on ONE market (slug): average-cost shares, realized P&L from sells net of the sell
// fee. Up shares are positive, Down negative, as the API reports them. Duplicate fill ids are applied once.
function exchange() {
  const books = new Map(), seen = new Set();
  const get = (slug) => books.get(slug) || books.set(slug, { net: 0, cost: 0, realized: 0 }).get(slug);
  return {
    fill({ id, slug, side, action, qty, px }) {
      if (seen.has(id)) return; seen.add(id);
      const b = get(slug), sign = side === 'Up' ? 1 : -1, held = Math.abs(b.net);
      if (action === 'BUY') { b.cost += qty * px; b.net += sign * qty; return; }
      const q = Math.min(qty, held), avg = held ? b.cost / held : 0;
      b.realized += q * px - feeFor(q, px) - q * avg; b.cost -= q * avg; b.net -= sign * q;
    },
    settle(slug, winner) { // a position held to the result: the winning side pays $1, the loser $0
      const b = get(slug), side = b.net > 0 ? 'Up' : 'Down', q = Math.abs(b.net);
      b.realized += (side === winner ? q : 0) - b.cost; b.cost = 0; b.net = 0;
    },
    pos(slug) { const b = get(slug); return { netPosition: String(b.net), cost: { value: String(b.cost) }, realized: { value: String(b.realized) } }; },
  };
}
const buyFeeFree = (stake, px) => stake / px; // shares a stake buys at px (the fee is charged on top)

test('1. buy DOWN, sell at a loss, then the UP stake recovers it plus 1 cent (the owner\'s $0.47 at 60c, before fees)', () => {
  const x = exchange();
  x.fill({ id: 1, slug: 'w', side: 'Down', action: 'BUY', qty: 2, px: 0.5 });   // $1 of DOWN
  x.fill({ id: 2, slug: 'w', side: 'Down', action: 'SELL', qty: 2, px: 0.35 }); // sold at a 30% loss
  const b = windowBook(x.pos('w'));
  close(b.realized, -0.3 - feeFor(2, 0.35), 1e-9);
  const r = recoveryStake(b, 'Up', 0.6);
  close(0.31 / (1 / 0.6 - 1), 0.465, 0.001); // the owner's arithmetic: about $0.47 before fees
  close(r.stake, r.need / netPerDollar(0.6), 0.011);
  const q = buyFeeFree(r.stake, 0.6);
  assert.ok(b.realized + q - r.stake - feeFor(q, 0.6) >= 0.01 - 0.005, 'Up wins -> the window nets +$0.01');
});

test('2. buy UP, sell at a loss, then DOWN', () => {
  const x = exchange();
  x.fill({ id: 1, slug: 'w', side: 'Up', action: 'BUY', qty: 4, px: 0.5 });
  x.fill({ id: 2, slug: 'w', side: 'Up', action: 'SELL', qty: 4, px: 0.4 });
  const b = windowBook(x.pos('w')), r = recoveryStake(b, 'Down', 0.62), q = buyFeeFree(r.stake, 0.62);
  assert.ok(b.realized + q - r.stake - feeFor(q, 0.62) >= 0.005);
});

test('3 + 7. several losses and direction switches add up; nothing resets when the side flips', () => {
  const x = exchange();
  x.fill({ id: 1, slug: 'w', side: 'Down', action: 'BUY', qty: 2, px: 0.5 });
  x.fill({ id: 2, slug: 'w', side: 'Down', action: 'SELL', qty: 2, px: 0.35 }); // about -0.30
  const after1 = windowBook(x.pos('w')).realized;
  x.fill({ id: 3, slug: 'w', side: 'Up', action: 'BUY', qty: 1, px: 0.6 });
  x.fill({ id: 4, slug: 'w', side: 'Up', action: 'SELL', qty: 1, px: 0.45 }); // another -0.15
  x.fill({ id: 5, slug: 'w', side: 'Down', action: 'BUY', qty: 1, px: 0.5 });
  x.fill({ id: 6, slug: 'w', side: 'Down', action: 'SELL', qty: 1, px: 0.45 });
  const b = windowBook(x.pos('w'));
  assert.ok(b.realized < after1 - 0.15, 'the losses accumulate across both sides');
  close(recoveryStake(b, 'Up', 0.5).need, 0.01 - b.realized, 0.006); // the owner: a $0.45 loss -> $0.46 to make
});

test('4. a partial sale realizes only the shares sold; the rest stay open at their cost', () => {
  const x = exchange();
  x.fill({ id: 1, slug: 'w', side: 'Up', action: 'BUY', qty: 10, px: 0.5 });
  x.fill({ id: 2, slug: 'w', side: 'Up', action: 'SELL', qty: 4, px: 0.4 });
  const b = windowBook(x.pos('w'));
  close(b.realized, 4 * 0.4 - feeFor(4, 0.4) - 2, 1e-9); close(b.qty, 6, 1e-9); close(b.cost, 3, 1e-9);
  // if Down wins, the 6 open Up shares go to $0 too: the Down stake covers them (#389 counted realized only and under-asked)
  const down = recoveryStake(b, 'Down', 0.6);
  assert.ok(down.need > -b.realized + 3, `${down.need}`);
});

test('5 + 6. a profitable scalp shrinks the loss; one that clears it leaves nothing to recover, and nothing resets', () => {
  const x = exchange();
  x.fill({ id: 1, slug: 'w', side: 'Down', action: 'BUY', qty: 2, px: 0.5 });
  x.fill({ id: 2, slug: 'w', side: 'Down', action: 'SELL', qty: 2, px: 0.35 });
  const lost = windowBook(x.pos('w')).realized;
  x.fill({ id: 3, slug: 'w', side: 'Up', action: 'BUY', qty: 2, px: 0.5 });
  x.fill({ id: 4, slug: 'w', side: 'Up', action: 'SELL', qty: 2, px: 0.6 }); // +0.20 scalp
  const part = windowBook(x.pos('w'));
  assert.ok(part.realized > lost && part.realized < 0);
  x.fill({ id: 5, slug: 'w', side: 'Up', action: 'BUY', qty: 3, px: 0.5 });
  x.fill({ id: 6, slug: 'w', side: 'Up', action: 'SELL', qty: 3, px: 0.62 });
  const full = windowBook(x.pos('w'));
  assert.ok(full.realized >= 0.01);
  assert.equal(recoveryStake(full, 'Up', 0.5).stake, 0);
  assert.equal(recoveryStake(full, 'Down', 0.5).stake, 0);
  x.fill({ id: 7, slug: 'w', side: 'Down', action: 'BUY', qty: 2, px: 0.5 });
  x.fill({ id: 8, slug: 'w', side: 'Down', action: 'SELL', qty: 2, px: 0.2 }); // a loss after the win counts against the win
  close(windowBook(x.pos('w')).realized, full.realized - 0.6 - feeFor(2, 0.2), 1e-9);
});

test('8. a position held to settlement: realized becomes the whole result', () => {
  const x = exchange();
  x.fill({ id: 1, slug: 'w', side: 'Up', action: 'BUY', qty: 4, px: 0.5 });
  const open = windowBook(x.pos('w'));
  close(netIfWins(open, 'Up'), 2 - feeFor(4, 0.5), 1e-9); close(netIfWins(open, 'Down'), -2 - feeFor(4, 0.5), 1e-9);
  x.settle('w', 'Up');
  close(windowBook(x.pos('w')).realized, 2, 1e-9);
});

test('9. fees and slippage: sized at ask + price room, any fill at or under it still nets the target', () => {
  const x = exchange();
  x.fill({ id: 1, slug: 'w', side: 'Down', action: 'BUY', qty: 2, px: 0.5 });
  x.fill({ id: 2, slug: 'w', side: 'Down', action: 'SELL', qty: 2, px: 0.35 });
  const v = recoveryView({ pos: x.pos('w'), askUp: 0.57, askDown: 0.45, slip: 0.03 });
  close(v.up.px, 0.6, 1e-9);
  for (const fill of [0.57, 0.585, 0.6]) {
    const q = buyFeeFree(v.up.stake, fill);
    assert.ok(v.book.realized + q - v.up.stake - feeFor(q, fill) >= 0.005, `fill ${fill}`);
  }
});

test('10 + 11. a new window, and the 5- and 15-minute windows, never share a balance (one slug = one window)', () => {
  const x = exchange();
  x.fill({ id: 1, slug: 'btc-updown-5m-100', side: 'Down', action: 'BUY', qty: 2, px: 0.5 });
  x.fill({ id: 2, slug: 'btc-updown-5m-100', side: 'Down', action: 'SELL', qty: 2, px: 0.3 });
  x.fill({ id: 3, slug: 'btc-updown-15m-100', side: 'Up', action: 'BUY', qty: 2, px: 0.5 });
  assert.equal(windowBook(x.pos('btc-updown-5m-400')).realized, 0, 'next 5m window starts at 0');
  assert.equal(windowBook(x.pos('btc-updown-15m-100')).realized, 0, 'the 15m window does not see the 5m loss');
  assert.equal(windowBook(null).known, false);
});

test('12. an order in flight counts against the limits; IOC orders never rest', () => {
  const advice = { action: 'BUY UP — $5.00', side: 'Up', stake: 5, budgetLeft: 6, reasons: [] };
  const v = recoveryView({ pos: null, askUp: 0.5, askDown: 0.5, advice, maxOrder: 10, balance: 50, pending: 4 });
  close(v.budget, 2, 1e-9); close(v.maxBet, 2, 1e-9);
});

test('13. duplicate fills are applied once (the exchange book, and #389\'s duplicate check)', () => {
  const x = exchange(), f = { id: 'a', slug: 'w', side: 'Up', action: 'BUY', qty: 2, px: 0.5 };
  x.fill(f); x.fill(f);
  close(windowBook(x.pos('w')).qty, 2, 1e-9);
  const v1 = recoveryView({ pos: x.pos('w'), askUp: 0.5, askDown: 0.5 }), v2 = recoveryView({ pos: x.pos('w'), askUp: 0.5, askDown: 0.5 });
  assert.deepEqual(v1, v2, 'the same snapshot read twice gives the same answer');
});

test('14 + 15. not enough cash or budget: INSUFFICIENT BUDGET; no edge: NO VALID OPPORTUNITY; never invents a side', () => {
  const x = exchange();
  x.fill({ id: 1, slug: 'w', side: 'Down', action: 'BUY', qty: 20, px: 0.5 });
  x.fill({ id: 2, slug: 'w', side: 'Down', action: 'SELL', qty: 20, px: 0.2 }); // -$6 and the fee
  const pos = x.pos('w'), advice = { action: 'BUY UP — $3.00', side: 'Up', stake: 3, budgetLeft: 94, reasons: [] };
  const poor = recoveryView({ pos, askUp: 0.6, askDown: 0.4, advice, maxOrder: 10, balance: 4 });
  assert.equal(poor.status, 'INSUFFICIENT BUDGET'); close(poor.maxBet, 4, 1e-9);
  const capped = recoveryView({ pos, askUp: 0.6, askDown: 0.4, advice, maxOrder: 5, balance: 200 });
  assert.equal(capped.status, 'INSUFFICIENT BUDGET');
  const ok = recoveryView({ pos, askUp: 0.6, askDown: 0.4, advice, maxOrder: 20, balance: 200 });
  assert.equal(ok.status, 'AVAILABLE'); assert.equal(ok.model.stake, 3, 'the model\'s size stays the model\'s, not the recovery stake');
  const none = recoveryView({ pos, askUp: 0.6, askDown: 0.4, advice: { action: 'WAIT — NO TRADE', side: null, stake: 0, reasons: ['no edge'] }, maxOrder: 20, balance: 200 });
  assert.equal(none.status, 'NO VALID OPPORTUNITY'); assert.equal(none.model.side, null);
  assert.ok(none.up.stake > 0 && none.down.stake > 0, 'the arithmetic is still shown for both sides');
});

// The same numbers as ChatGPT's research/btc5m_lab/window_recovery.py (PR #389) when nothing is open. #389's stake includes
// the buy fee, ours charges it on top, so ours x (1 + fee per $) is compared.
const PY = join(dirname(fileURLToPath(import.meta.url)), '../../../research/btc5m_lab/window_recovery.py');
test('matches PR #389\'s window_recovery.required_stake with nothing open', { skip: !existsSync(PY) && 'PR #389 not merged here' }, () => {
  for (const [pnl, px] of [[-0.3, 0.6], [-0.45, 0.5], [-2, 0.3], [-0.05, 0.9]]) {
    const fee = 0.06 * px * (1 - px);
    const out = JSON.parse(execFileSync('python3', ['-I', '-c', `import json,sys; sys.path.insert(0, ${JSON.stringify(dirname(PY))}); import window_recovery as w; print(json.dumps(w.required_stake(${pnl}, ${px}, buy_fee_per_share=${fee})))`]).toString());
    const ours = recoveryStake({ realized: pnl, side: null, qty: 0, cost: 0, buyFee: 0 }, 'Up', px);
    close(ours.stake * (1 + 0.06 * (1 - px)), +out.required_stake, 0.021);
  }
});
