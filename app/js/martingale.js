// Martingale sizing for the Buy buttons (the owner, 2026-11-19: "I want to implement martingale system").
//
// Since 2026-11-20 it works INSIDE one window (see the block below): the first bet stakes target / profit per $, and
// every next bet in the same window, on either side, stakes just enough that if it wins the window nets the target.
// Backtest of the across-windows version and the honest numbers: research/btc5m_martingale_2026-11-19.md.
//
// Pure logic, no DOM: the state is a plain object the page keeps in localStorage. Paper by default; `real` is a
// separate switch the owner turns on himself, and the server's own live switch and per-order max still apply on top.

export const MG_FEE = 0.0695; // Polymarket US taker fee charged on 286 real fills Nov 30-Dec 2, x shares x p x (1 - p) (same as trade.py; was 0.06)
// Plan 1 (the owner, 2026-11-20: "adjust the setting itself however you like based on the 100 a day maximum loss a day"): $1 start,
// $0.25 goal, 4 bets and $10 a window at most, so one window can lose at most $10 and the $100 day takes 10 straight lost windows.
// A phone saved before the plan gets these once; after that the owner's own changes stick.
export const MG_PLAN = 1;
export const MG_DEFAULTS = { on: false, real: false, auto: false, startBid: 1, sureX: 2, target: 0.25, maxSteps: 4, maxStake: 10, plan: MG_PLAN }; // the owner: "recover the money plus a cent of profit minimum"
// "Sure bet" (the owner, 2026-11-20: "an affirmative bet like we are super sure that this is going to hit so you put in more money"):
// when the advisor's edge AFTER its error margin and the fee is at least 5 pts (the level where it already sizes a full bet),
// the window's FIRST bet is the starting bid x Sure bet. Not the predicted side alone: the price must be wrong by 5+ pts.
export const SURE_EDGE = 0.05;
export const MIN_STAKE = 1; // Polymarket US minimum order, about $1

const r2 = (x) => Math.round(x * 100) / 100;
export const feeFor = (qty, px) => MG_FEE * qty * px * (1 - px);

/** Profit per $1 staked if the side wins, buying at `px`: $1 buys 1/px shares, and the fee is charged on top. */
export function netPerDollar(px) {
  if (!(px > 0 && px < 1)) return null;
  return 1 / px - 1 - MG_FEE * (1 - px);
}

export function mgNew(over = {}) {
  return { ...MG_DEFAULTS, ...over, step: 0, cycleLoss: 0, open: null, stats: { bets: 0, won: 0, cycles: 0, busts: 0, pnl: 0 }, log: [] };
}

/** Clean a stored or edited state: numbers in range, unknown fields dropped. */
export function mgSanitize(s) {
  const d = mgNew();
  if (!s || typeof s !== 'object') return d;
  const num = (v, lo, hi, def) => (Number.isFinite(+v) && +v >= lo && +v <= hi ? +v : def);
  if (s.plan !== MG_PLAN) s = { ...s, startBid: d.startBid, target: d.target, maxSteps: d.maxSteps, maxStake: d.maxStake };
  const out = {
    on: !!s.on, real: !!s.real, auto: !!s.auto, plan: MG_PLAN,
    startBid: num(s.startBid, MIN_STAKE, 1000, d.startBid), // the owner, 2026-11-20: "make the martingale a starting bid"
    sureX: num(s.sureX, 1, 10, d.sureX),
    target: num(s.target, 0.01, 100, d.target),
    maxSteps: Math.round(num(s.maxSteps, 1, 30, d.maxSteps)),
    maxStake: num(s.maxStake, 1, 1000, d.maxStake),
    step: Math.round(num(s.step, 0, 15, 0)),
    cycleLoss: num(s.cycleLoss, 0, 1e6, 0),
    open: s.open && typeof s.open === 'object' ? s.open : null,
    stats: { ...d.stats, ...(s.stats || {}) },
    log: Array.isArray(s.log) ? s.log.slice(-200) : [],
  };
  if (out.step >= out.maxSteps) { out.step = 0; out.cycleLoss = 0; }
  return out;
}

// the owner, 2026-11-20: "martingale is not per bet is a group of bets" ... "But I want to be profitable in the same window".
// The martingale lives INSIDE one window: every buy and sell made in it while Martingale is on is one group, and each
// next bet is sized so that, if it wins, the window's net (every earlier fill at its real price and fee) ends at or
// above the target. The group settles at the window's end and the next window starts fresh. The open group is
// { start, slug, legs: { Up: shares, Down: shares }, usd (all buys), fee, sold (sale proceeds), n (bets) }.

const legsOf = (g) => g.legs || (g.side ? { [g.side]: g.qty || 0 } : {}); // groups saved before 2026-11-20 had one side
const groupOf = (g, over) => { const { side: _s, qty: _q, ...rest } = g; return { ...rest, ...over }; };

/** What the window nets, all in, if `side` wins: its shares on that side + sales - every buy - fees. */
export function ifWins(g, side) {
  return (legsOf(g)[side] || 0) + (g.sold || 0) - (g.usd || 0) - (g.fee || 0);
}

/**
 * What to stake next at buy price `px` on `side` in the window starting at `start`: just enough that if `side` wins,
 * the whole window nets at least the target. Bet 1 = the starting bid you set (the owner, 2026-11-20: "make the martingale a
 * starting bid", after a $10 goal at 80c sized every first bet to the $50 max); later bets recover the window plus the goal. Never more than max steps (bets) in one
 * window, nor more than the max stake for the window in total.
 * Returns { stake, want, step, why, topup, ifWinNow, cycleLoss } or { stake: null, why }.
 */
export function mgNext(s, px, { side = null, start = null, sure = false } = {}) {
  const n = netPerDollar(px);
  if (n == null || n <= 0) return { stake: null, why: 'no price' };
  const g = s.open;
  if (g) {
    if (start == null || g.start !== start) return { stake: null, why: 'the last window is still waiting for its result' };
    if (!side) return { stake: null, why: 'pick a side' };
    const now = ifWins(g, side), need = s.target - now;
    // A side already held that wins money is covered: the starting bid is the bet, it is not topped up to the goal.
    // The goal is for RECOVERY bets: the other side, or a held side that would no longer pay back the window.
    const held = (legsOf(g)[side] || 0) > 1e-9;
    if (need <= 0.005 || (held && now > 0.005)) return { stake: null, covered: true, why: `this window already nets ${now >= 0 ? '+' : '−'}$${Math.abs(now).toFixed(2)} if ${side} wins` };
    if ((g.n || 1) >= s.maxSteps) return { stake: null, why: `${s.maxSteps} bets is your max for one window` };
    const room = Math.floor((s.maxStake + ifWins(g, side === 'Up' ? 'Down' : 'Up')) * 100 + 1e-6) / 100; // Max stake = worst result AFTER this bet (2026-11-25 0450z); floored to the cent so rounding never passes the max
    if (room < MIN_STAKE - 1e-9) return { stake: null, why: `this window is at your $${s.maxStake} max` };
    const want = need / n;
    const stake = Math.min(room, Math.max(MIN_STAKE, Math.ceil(want * 100) / 100));
    return { stake: r2(stake), want: r2(want), step: (g.n || 1) + 1, reset: false, topup: true, ifWinNow: r2(now), cycleLoss: r2(Math.max(0, -now)),
      why: want > room + 0.005 ? `needs $${want.toFixed(2)}, only $${room.toFixed(2)} left under your $${s.maxStake} max` : '' };
  }
  const base = Number.isFinite(+s.startBid) && +s.startBid >= MIN_STAKE ? +s.startBid : MG_DEFAULTS.startBid;
  const x = sure && Number.isFinite(+s.sureX) && +s.sureX > 1 ? +s.sureX : 1;
  const stake = r2(Math.max(MIN_STAKE, Math.min(base * x, s.maxStake)));
  return { stake, want: r2(base * x), step: 1, reset: false, why: '', topup: false, ifWinNow: 0, cycleLoss: 0, sure: x > 1 };
}

/**
 * Server Auto's sizing, the same as mgauto.py mg_auto_next (the owner, 2026-11-25: "if we swith out math needs to be right"; "we
 * cannot go all in"). px = what the order may pay (ask + slippage). First bet = the starting bid. A recovery bet is sized with
 * the real 0.0695 fee so a win ends the whole window at least +goal, and is SKIPPED (never shrunk) past Max stake, above 85c or
 * at max steps.
 */
export const REAL_FEE = 0.0695, MAX_RECOVERY_PX = 0.99; // the 85c limit was removed (the owner, 2026-11-25 01:55Z: "elimante that"); Max stake still binds
export function mgAutoNext(s, px, { side = null, start = null, extra = 0 } = {}) {
  const g = s.open;
  if (!g) return mgNext(s, px, { side, start });
  if (start == null || g.start !== start) return { stake: null, why: 'the last window is still waiting for its result' };
  const net = Number.isFinite(px) && px > 0 && px < 1 ? 1 / px - 1 - REAL_FEE * (1 - px) : null;
  if (net == null || net <= 0) return { stake: null, why: 'no price' };
  const now = ifWins(g, side), need = s.target - now;
  if (need <= 0.005 || ((legsOf(g)[side] || 0) > 1e-9 && now > 0.005)) return { stake: null, covered: true, why: `this window already nets ${now >= 0 ? '+' : '-'}$${Math.abs(now).toFixed(2)} if ${side} wins` };
  if (px > MAX_RECOVERY_PX + 1e-9) return { stake: null, why: `no recovery bet above 99c (${side} costs ${(px * 100).toFixed(0)}c)` };
  if ((g.n || 1) >= s.maxSteps) return { stake: null, why: `${s.maxSteps} bets is your max for one window` };
  let want = Math.max(MIN_STAKE, Math.ceil(need / net * 100) / 100);
  const room = Math.floor((s.maxStake + ifWins(g, side === 'Up' ? 'Down' : 'Up')) / (1 + REAL_FEE * (1 - px)) * 100) / 100; // Max stake = worst result AFTER this bet (0450z)
  if (Number.isFinite(extra) && extra > 0 && want + extra <= room + 0.005) want = r2(want + extra); // "the extra bet should be like 10 more bucks"
  if (want > room + 0.005) {
    // the owner, 2026-11-25: "i rather not lose money": the goal does not fit under Max stake, so aim for break-even ($0) instead
    if (now < -0.005) {
      const even = Math.max(MIN_STAKE, Math.ceil(-now / net * 100) / 100);
      if (even <= room + 0.005) return { stake: r2(even), want: r2(want), step: (g.n || 1) + 1, topup: true, breakeven: true, ifWinNow: r2(now) };
      if (room >= MIN_STAKE - 1e-9) return { stake: r2(room), want: r2(want), even: r2(even), step: (g.n || 1) + 1, topup: true, partial: true, ifWinNow: r2(now) }; // 04:57Z: buy what fits
      return { stake: null, want: r2(want), why: `even break-even needs $${even.toFixed(2)}, only $${Math.max(0, room).toFixed(2)} left under your $${s.maxStake} max` };
    }
    return { stake: null, want: r2(want), why: `recovery needs $${want.toFixed(2)}, only $${Math.max(0, room).toFixed(2)} left under your $${s.maxStake} max` };
  }
  return { stake: r2(want), want: r2(want), step: (g.n || 1) + 1, topup: true, ifWinNow: r2(now) };
}

/**
 * Record a buy (paper or filled): bet = { start, slug, iv, side, usd, qty, avg, fee, paper }. A buy in the window of the
 * open group joins it; a buy with no group open starts that window's group.
 */
export function mgPlace(s, bet, at = Date.now()) {
  const g = s.open;
  if (g && g.start === bet.start && !!g.paper === !!bet.paper) {
    const legs = { ...legsOf(g) };
    legs[bet.side] = (legs[bet.side] || 0) + bet.qty;
    s.open = groupOf(g, { legs, usd: r2((g.usd || 0) + bet.usd), fee: (g.fee || 0) + (bet.fee || 0), n: (g.n || 1) + 1 });
    return s;
  }
  if (g) throw new Error('the last window is still waiting for its result');
  s.step = 0; s.cycleLoss = 0;
  s.open = { start: bet.start, slug: bet.slug, iv: bet.iv, paper: !!bet.paper, legs: { [bet.side]: bet.qty },
    usd: r2(bet.usd), fee: bet.fee || 0, sold: 0, n: 1, step: 1, at };
  return s;
}

/** A sell in the group's window: keeps the proceeds, shrinks that side's shares. */
export function mgSold(s, slug, qty, proceeds, side = null) {
  const g = s.open;
  if (!g || g.slug !== slug) return s;
  const legs = { ...legsOf(g) };
  const sd = side || Object.keys(legs).find((k) => legs[k] > 0);
  // Only the group's own shares count: a sell of shares bought by another button (manual, follow, the app) in the same
  // window is not the martingale's money. 2026-11-20 11:40: the group held 11.62 Up and a 129.62-share sell credited it
  // $115.36, so the panel showed +$116.70 on a $9.64 bet.
  const held = sd ? legs[sd] || 0 : 0, mine = Math.min(qty, held);
  if (!(mine > 0) || !(qty > 0)) return s;
  legs[sd] = Math.max(0, held - mine);
  s.open = groupOf(g, { legs, sold: r2((g.sold || 0) + proceeds * (mine / qty)) });
  return s;
}

/** Settle the window's group with its winner ('Up' or 'Down'). Returns the window's net P&L, or null if nothing matched. */
export function mgSettle(s, start, winner, at = Date.now()) {
  const g = s.open;
  if (!g || g.start !== start || (winner !== 'Up' && winner !== 'Down')) return null;
  const pnl = r2(ifWins(g, winner));
  const sides = Object.keys(legsOf(g));
  s.open = null;
  s.stats.bets += 1; s.stats.pnl = r2(s.stats.pnl + pnl);
  s.log.push({ t: at, kind: 'bet', start, side: sides.join('+') || '—', step: g.n || 1, usd: r2(g.usd), n: g.n || 1, winner, pnl, paper: !!g.paper });
  if (pnl > 0) { s.stats.won += 1; s.stats.cycles += 1; } // the window made money
  else s.stats.busts += 1; // the window lost; its loss stays with that window and the next one starts fresh
  s.step = 0; s.cycleLoss = 0;
  while (s.log.length > 200) s.log.shift();
  return pnl;
}

/** Drop an open bet without scoring it (e.g. a paper bet whose window has no result). */
export function mgVoid(s) { s.open = null; return s; }

/** Start the cycle again at the base (the log and totals stay). */
/**
 * the owner, 2026-11-21: "when i make regular bets when i press martingale i want" it to take them over. When Martingale is on
 * (real) and this window has no group yet, the bets already made in it become the group, from Polymarket US's own
 * position for the window: book = recovery.js windowBook() = { realized, side, qty, cost, buyFee, known }.
 * The next martingale bet then recovers them plus the profit goal. Returns true when it adopted.
 */
export function mgAdopt(s, { start, slug, iv, book }, at = Date.now()) {
  if (!book?.known || start == null) return false;
  // the owner, 2026-11-25 01:17Z screenshot: Real money ticked, the line said "$178.25 in, if Up -$147.89" while the account held
  // 23.59 Down for $19.58. A PAPER group of this window never synced to the exchange. In real mode the account is the truth:
  // a paper group of this window is dropped and the exchange's book becomes the group.
  const dropped = !!(s.open && s.open.paper && s.open.start === start);
  if (dropped) { s.open = null; s.step = 0; s.cycleLoss = 0; }
  const g = s.open;
  if (g && g.start === start && !g.paper) {
    // the owner, 2026-11-21: "i want it to be accounted for as well" - every regular bet in this window counts, not only the
    // martingale's own taps: the group IS the exchange's book for the window (shares, cost, fees, realized).
    const legs = book.side && book.qty > 1e-9 ? { [book.side]: book.qty } : {};
    const usd = r2(book.side ? book.cost : 0), fee = book.side ? book.buyFee || 0 : 0, sold = r2(book.realized || 0);
    const old = legsOf(g), same = Math.abs((old.Up || 0) - (legs.Up || 0)) < 1e-6 && Math.abs((old.Down || 0) - (legs.Down || 0)) < 1e-6
      && Math.abs((g.usd || 0) - usd) < 0.005 && Math.abs((g.sold || 0) - sold) < 0.005;
    if (same) return false;
    s.open = groupOf(g, { legs, usd, fee, sold, synced: true });
    return true;
  }
  if (g) return false;
  const held = book.side && book.qty > 1e-9;
  if (!held && Math.abs(book.realized || 0) < 0.005) return dropped;
  s.step = 0; s.cycleLoss = 0;
  s.open = { start, slug, iv, paper: false, legs: held ? { [book.side]: book.qty } : {}, usd: r2(held ? book.cost : 0),
    fee: held ? book.buyFee || 0 : 0, sold: r2(book.realized || 0), n: 1, step: 1, at, adopted: true };
  return true;
}

/**
 * Real mode: the window's group from the server's own logged fills (/api/mgauto "window"). Polymarket US nets Up against
 * Down, so a hedged window reads "No position" there while it can still lose (2026-11-25 0230z: page "+$5.78 if Up",
 * truth -$70.80 either way). Returns true when the group changed.
 */
export function mgFromWindow(s, { start, slug, iv, w }, at = Date.now()) {
  if (!w || w.slug !== slug || !(w.n > 0) || start == null) return false;
  if (s.open && s.open.start !== start && !s.open.paper) return false;
  const legs = { ...(w.legs || {}) }, usd = r2(w.usd || 0), fee = w.fee || 0, sold = r2(w.sold || 0);
  const g = s.open && s.open.start === start && !s.open.paper ? s.open : null;
  if (g) {
    const old = legsOf(g);
    if (Math.abs((old.Up || 0) - (legs.Up || 0)) < 1e-6 && Math.abs((old.Down || 0) - (legs.Down || 0)) < 1e-6
      && Math.abs((g.usd || 0) - usd) < 0.005 && Math.abs((g.sold || 0) - sold) < 0.005) return false;
    s.open = groupOf(g, { legs, usd, fee, sold, n: Math.max(g.n || 1, w.n), synced: true });
    return true;
  }
  s.step = 0; s.cycleLoss = 0;
  s.open = { start, slug, iv, paper: false, legs, usd, fee, sold, n: w.n, step: 1, at, adopted: true };
  return true;
}

export function mgReset(s) { s.step = 0; s.cycleLoss = 0; s.open = null; return s; }
