// Same-window recovery panel (the owner, 2026-11-20): "When I lose money on an initial trade and sell early, I want my live
// dashboard to immediately recognize that realized loss, calculate how much I would need to bet on UP or DOWN to recover the
// entire window's losses plus $0.01, and use the predictive model to determine whether and how much I should actually trade."
//
// ADVICE ONLY: nothing here sends an order; the owner still trades with his own buttons.
// The window's numbers come from Polymarket US's own per-market position (the exchange's accounting, not prices we display):
//   realized  = what every closing / partial sell in THIS market (this slug = this exact window) has made or lost so far;
//   open      = the shares still held and what they cost.
// One slug is one window, so a 5-minute and a 15-minute window, or this window and the next, never share a balance.
// Switching Up <-> Down or a winning scalp does NOT reset anything: realized keeps adding up until the window ends.
//
// The sizing is research/btc5m_lab/window_recovery.py (PR #389) in the page's terms, with one fix: #389 counts only realized
// P&L, so with shares still open on the OTHER side it under-asks (those shares go to $0 if this side wins). Here the target
// is what the whole window nets if the side wins: realized + (shares on that side) - cost of the open shares - their buy fee.
// With nothing open that is exactly #389's number. Settlement at $1 is the scenario, never a promise.
import { netPerDollar, feeFor } from './martingale.js';

export const REC_TARGET = 0.01;
export const DAILY_BUDGET = 100;
const fin = (x) => typeof x === 'number' && Number.isFinite(x);
const num = (x) => { const v = parseFloat(x?.value ?? x); return Number.isFinite(v) ? v : null; };
const r2 = (x) => Math.round(x * 100) / 100;

/** The window's book from Polymarket US's position for that slug: { realized, side, qty, cost, buyFee }. */
export function windowBook(apiPos) {
  if (!apiPos) return { realized: 0, side: null, qty: 0, cost: 0, buyFee: 0, known: false };
  const net = num(apiPos.netPositionDecimal) ?? num(apiPos.netPosition) ?? 0;
  const cost = Math.abs(num(apiPos.cost) ?? 0), realized = num(apiPos.realized) ?? 0, qty = Math.abs(net);
  const side = qty > 1e-9 ? (net > 0 ? 'Up' : 'Down') : null;
  const avg = side && qty > 0 ? cost / qty : 0;
  return { realized, side, qty: side ? qty : 0, cost: side ? cost : 0, buyFee: side ? feeFor(qty, avg) : 0, known: true };
}

/** What the window nets, all in, if `side` wins at settlement. */
export function netIfWins(b, side) {
  return b.realized + (b.side === side ? b.qty : 0) - b.cost - b.buyFee;
}

/** The mathematical recovery stake on `side` bought at `px` (the worst fill): if it wins, the window nets the target. */
export function recoveryStake(b, side, px, target = REC_TARGET) {
  const now = netIfWins(b, side), need = target - now, n = netPerDollar(px);
  if (!(n > 0)) return { side, px, need: r2(Math.max(0, need)), stake: null, why: 'no price' };
  if (need <= 0.005) return { side, px, need: 0, stake: 0, why: `the window already nets ${now >= 0 ? '+' : '−'}$${Math.abs(now).toFixed(2)} if ${side} wins` };
  return { side, px, need: r2(need), stake: Math.ceil((need / n) * 100) / 100, why: '' };
}

/**
 * Everything the panel shows. inp: { pos (raw API position for this slug), askUp, askDown, slip (worst-fill room, $),
 * advice (advisor decide() output), maxOrder (server per-order max), balance, pending ($ of orders in flight),
 * secondsLeft, target }.
 */
export function recoveryView(inp) {
  const b = windowBook(inp.pos), target = inp.target ?? REC_TARGET, slip = inp.slip ?? 0;
  const px = (a) => (fin(a) && a > 0 ? Math.min(0.99, a + slip) : null);
  const up = recoveryStake(b, 'Up', px(inp.askUp), target), down = recoveryStake(b, 'Down', px(inp.askDown), target);
  const d = inp.advice || {};
  const budget = fin(d.budgetLeft) ? Math.max(0, d.budgetLeft - (inp.pending || 0)) : null;
  const caps = [inp.maxOrder, budget, fin(inp.balance) ? inp.balance - (inp.pending || 0) : null].filter(fin);
  const maxBet = caps.length ? r2(Math.max(0, Math.min(...caps))) : null;
  const modelSide = d.side && d.stake > 0 && /^BUY/.test(d.action || '') ? d.side : null;
  const pick = modelSide === 'Up' ? up : modelSide === 'Down' ? down : null;
  let status, why;
  if (!modelSide) { status = 'NO VALID OPPORTUNITY'; why = d.reasons?.[0] || 'the model shows no edge on either side'; }
  else if (pick.stake === 0) { status = 'AVAILABLE'; why = `the window already nets the target if ${modelSide} wins; any bet is extra`; }
  else if (!fin(pick.stake)) { status = 'NO VALID OPPORTUNITY'; why = 'no live price on the model\'s side'; }
  else if (fin(maxBet) && pick.stake > maxBet + 1e-9) { status = 'INSUFFICIENT BUDGET'; why = `recovering on ${modelSide} needs $${pick.stake.toFixed(2)}, the most allowed now is $${maxBet.toFixed(2)}`; }
  else { status = 'AVAILABLE'; why = `the model favours ${modelSide}, and its recovery stake fits under the limits`; }
  const windowPnl = b.side ? null : b.realized; // with shares open the window P&L depends on the result: shown per side
  return {
    book: b, realized: r2(b.realized), realizedLoss: r2(Math.max(0, -b.realized)), windowPnl, target,
    ifUp: r2(netIfWins(b, 'Up')), ifDown: r2(netIfWins(b, 'Down')),
    up, down, model: { side: modelSide, stake: modelSide ? d.stake : 0, p: d.p ?? null, action: d.action || null },
    maxBet, budget, dailyBudget: DAILY_BUDGET, secondsLeft: inp.secondsLeft ?? null, status, why,
  };
}
