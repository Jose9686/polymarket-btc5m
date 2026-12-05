// Bet sizing, strike behaviour and window P&L advisor (the owner, 2026-11-20). ADVICE ONLY: nothing here sends an order.
// Pure functions: plain objects in, plain objects out. The model is research/btc5m_sizing/strike_model.py's stacked
// logistic (Polymarket's own price + distance/vol/time + strike crossings), validated walk-forward on MINUTE data for
// 5-minute windows only. Sizing is the backtest's "combined" method: $0 unless the edge clears costs AND an error margin.
// No Martingale: a stake never grows because of earlier losses; losses only shrink the budget.
import { ADVISOR_MODEL } from './advisor_coefs.js';

export const ADVISOR_CFG = { dailyBudget: 100, perOrder: 10, perWindow: 20, minOrder: 1, kellyFrac: 0.25, evFull: 0.05, marginFloor: 0.02, feeCoef: 0.06, lastEntrySec: 240, medSig5Bps: 8.55 }; // median 5-min sigma over the training data (strike_model.json)
const CPS = [0, 60, 120, 180, 240];
const fin = (x) => typeof x === 'number' && Number.isFinite(x);
const clamp = (x, a, b) => Math.min(b, Math.max(a, x));
export const fee = (p, cfg = ADVISOR_CFG) => cfg.feeCoef * p * (1 - p);
export const cost = (a, cfg = ADVISOR_CFG) => a + fee(a, cfg);

// The model's inputs at second t of the window, defined exactly as in training (strike_model.py / pup_study.py).
export function strikeFeatures({ t, price, strike, sig5Bps, price60 = null, minutes = [], closes30 = [] }) {
  if (!(price > 0) || !(strike > 0) || !(sig5Bps > 0) || !fin(t)) return { error: !(strike > 0) ? 'no strike yet' : !(sig5Bps > 0) ? 'volatility loading' : 'no live price' };
  const sdMin = sig5Bps / 1e4 / Math.sqrt(5), sigSec = sdMin / Math.sqrt(60), left = 300 - t;
  // clipped to the range seen in training, so a freak print cannot push the logistic far outside what was validated
  const z = clamp(Math.log(price / strike) / (sigSec * Math.sqrt(Math.max(left - 40, 1))), -8, 8);
  let cross = 0, last = -1, above = 0;
  minutes.forEach((m, i) => { if (m.low <= strike && strike <= m.high) { cross++; last = i; } if (m.close > strike) above++; });
  const mins = t / 60, since = last >= 0 ? mins - last : mins + 1;
  const abv = minutes.length ? above / minutes.length : 0.5;
  const mom1 = price60 > 0 ? clamp(Math.log(price / price60) / sdMin, -5, 5) : 0;
  let er30 = 0.5;
  if (closes30.length >= 2) { let path = 0; for (let i = 1; i < closes30.length; i++) path += Math.abs(closes30[i] - closes30[i - 1]); if (path > 0) er30 = Math.abs(closes30[closes30.length - 1] - closes30[0]) / path; }
  return { t, left, z, az: Math.abs(z), cross, since, above: abv, above_c: abv - 0.5, mom1, absmom: Math.abs(mom1), er30, cross_z: cross * z, since_z: since * z, er_z: er30 * z };
}

const sig = (s) => 1 / (1 + Math.exp(-clamp(s, -30, 30)));
const score = (c, f) => Object.entries(c).reduce((s, [k, v]) => s + (k === 'intercept' ? v : v * (f[k] ?? 0)), 0);
function interp(models, f) {
  const t = clamp(f.t, 0, 240);
  const i = Math.min(CPS.length - 2, Math.floor(t / 60)), t0 = CPS[i], t1 = CPS[i + 1], w = (t - t0) / (t1 - t0);
  return { p: sig((1 - w) * score(models[t0], f) + w * score(models[t1], f)), t0, t1, valid: f.t <= 240 };
}
// P(Up) from the stacked model: Polymarket's mid (as a logit) plus the strike features.
export function stackedP(f, marketUpMid) {
  const m = clamp(marketUpMid, 1e-4, 1 - 1e-4);
  return interp(ADVISOR_MODEL.stacked, { ...f, lp: Math.log(m / (1 - m)) });
}
// P(BTC trades through the strike again before the end). Measured, not the random-walk formula (which says 91-94% near the strike; history says 68-81%).
export const recrossP = (f) => interp(ADVISOR_MODEL.recross, f);
// The error bar on p: the larger of 2 points and the model's measured calibration error at the nearest checkpoint.
export function margin(t, cfg = ADVISOR_CFG) {
  const k = CPS.reduce((b, c) => (Math.abs(c - t) < Math.abs(b - t) ? c : b), 0);
  return Math.max(cfg.marginFloor, ADVISOR_MODEL.ece?.[k] ?? 0);
}

// The size of one bet: the minimum of the risk-adjusted allocations and every cap. Zero when the edge after the margin is not positive.
export function sizeBet({ p, ask, margin: mg, bank, realizedToday = 0, openWorstLoss = 0, pendingCost = 0, spentWindow = 0, sig5Bps = null, medSig5Bps = null, serverLock = null, cfg = ADVISOR_CFG }) {
  const zero = (r, extra = {}) => ({ stake: 0, edgePt: extra.edgePt ?? null, edgeLo: extra.edgeLo ?? null, parts: extra.parts ?? {}, binding: extra.binding ?? null, reasons: [r] });
  if (!fin(ask) || ask <= 0) return zero('no live ask');
  if (ask >= 0.995) return zero(`price ${(ask * 100).toFixed(1)}¢ leaves nothing to win after fees`);
  const c = cost(ask, cfg), edgePt = p - c, edgeLo = p - mg - c;
  const pts = (x) => `${x >= 0 ? '+' : '−'}${Math.abs(x * 100).toFixed(1)} pts`;
  if (!(edgeLo > 0)) return zero(`edge after fees is ${pts(edgePt)}; after the ${(mg * 100).toFixed(0)}-pt error margin it is ${pts(edgeLo)}, so the bet is $0`, { edgePt, edgeLo });
  const budget = budgetLeft({ realizedToday, openWorstLoss, pendingCost, serverLock, cfg });
  const parts = {
    kelly: cfg.kellyFrac * edgeLo / (1 - c) * (bank > 0 ? bank : 0),
    edge: cfg.perOrder * Math.min(1, edgeLo / cfg.evFull),
    volatility: fin(medSig5Bps) && sig5Bps > 0 ? cfg.perOrder * clamp(medSig5Bps / sig5Bps, 0.5, 1.5) : cfg.perOrder,
    perOrder: cfg.perOrder, window: cfg.perWindow - spentWindow, balance: bank > 0 ? bank : 0, dailyBudget: budget,
  };
  const binding = Object.entries(parts).reduce((b, e) => (e[1] < b[1] ? e : b))[0];
  let stake = Math.floor(Math.max(0, Math.min(...Object.values(parts))) * 100) / 100;
  const why = {
    kelly: 'quarter-Kelly on the lower-bound probability is the smallest', edge: `the edge (${pts(edgeLo)} after the margin) is under the 5 pts that earns a full $${cfg.perOrder}`,
    volatility: 'BTC is more volatile than usual, so the bet is smaller', perOrder: `the $${cfg.perOrder} per-order cap`, window: `the $${cfg.perWindow} per-window cap`,
    balance: 'the cash available', dailyBudget: 'the daily loss budget left',
  };
  const reasons = [`edge ${pts(edgePt)} after fees, ${pts(edgeLo)} after the error margin`, `size set by ${why[binding]}`];
  if (stake < cfg.minOrder) { reasons.push(`under the $${cfg.minOrder} minimum, so $0`); stake = 0; }
  return { stake, edgePt, edgeLo, parts, binding, reasons };
}

// Dollars of loss still allowed today, worst case (every open position and pending order goes to 0). The tighter of $100 and the page's own lock.
export function budgetLeft({ realizedToday = 0, openWorstLoss = 0, pendingCost = 0, serverLock = null, cfg = ADVISOR_CFG }) {
  const cap = serverLock > 0 ? Math.min(cfg.dailyBudget, serverLock) : cfg.dailyBudget;
  return Math.max(0, cap + Math.min(0, realizedToday) - openWorstLoss - pendingCost);
}

// This window's P&L now, and what holding vs closing is expected to give.
export function windowPnl({ realized = 0, position = null, bidUp = null, bidDown = null, pUp = null, cfg = ADVISOR_CFG }) {
  if (!position || !(position.qty > 0)) return { realized, unrealized: 0, total: realized, toBreakeven: Math.max(0, -realized), holdEV: realized, closeEV: realized, pBreakevenHold: realized >= 0 ? 1 : 0, maxLossHold: realized, cost: 0, liq: 0 };
  const up = position.side === 'Up', bid = up ? bidUp : bidDown, q = position.qty;
  const cst = fin(position.entry) ? q * position.entry : 0;
  const liq = fin(bid) && bid > 0 ? q * (bid - fee(bid, cfg)) : 0;
  const unrealized = liq - cst, total = realized + unrealized;
  const pSide = fin(pUp) ? (up ? pUp : 1 - pUp) : null;
  const holdEV = fin(pSide) ? realized + q * pSide - cst : null;
  let pBE = null;
  if (fin(pSide)) pBE = (realized + q - cst >= 0 ? pSide : 0) + (realized - cst >= 0 ? 1 - pSide : 0);
  return { realized, unrealized, total, toBreakeven: Math.max(0, -total), holdEV, closeEV: realized + liq - cst, pBreakevenHold: pBE, maxLossHold: realized - cst, cost: cst, liq, bid };
}

// One recommendation for this moment. inp: {iv, t, price, strike, sig5Bps, price60, minutes, closes30, askUp, askDown, bidUp, bidDown,
// position, realizedWindow, spentWindow, account:{bank, realizedToday, openWorstLoss, pendingCost, serverLock}, cfg}
export function decide(inp) {
  const cfg = inp.cfg || ADVISOR_CFG, a = inp.account || {}, t = inp.t, left = 300 - t;
  const base = { action: 'WAIT — NO TRADE', side: null, stake: 0, secondsLeft: Math.max(0, Math.round(left)), distance: inp.price > 0 && inp.strike > 0 ? inp.price - inp.strike : null, reasons: [], options: {} };
  const budget = budgetLeft({ ...a, cfg });
  base.budgetLeft = budget;
  // the owner, 2026-11-20 ("i dont like that the last minute this leaves"): every early return still carries the window's P&L,
  // breakeven and time left, valued at the bids, so the panel never blanks; only new entries stop.
  const midOf = () => {
    const bu = inp.bidUp, au = inp.askUp, bd = inp.bidDown, ad = inp.askDown;
    const upAsk = fin(au) ? au : fin(bd) ? 1 - bd : null, upBid = fin(bu) ? bu : fin(ad) ? 1 - ad : null;
    if (fin(upAsk) && fin(upBid)) return (upAsk + upBid) / 2;
    return fin(upAsk) ? upAsk : fin(upBid) ? upBid : null; // late in a window the 99c side often has no offer left: use the bid
  };
  const mid = midOf();
  const early = (reasons, pUp = mid) => ({ ...base, reasons, windowPnl: windowPnl({ realized: inp.realizedWindow || 0, position: inp.position, bidUp: inp.bidUp, bidDown: inp.bidDown, pUp, cfg }), p: fin(pUp) ? pUp : null, pSrc: 'market' });
  if (inp.iv !== '5m') return early(['The model is validated only on 5-minute windows. On 15-minute windows it adds nothing measurable, so it advises $0.']);
  const f = strikeFeatures(inp);
  if (f.error) return early([`No new bets: ${f.error}. Window numbers use the market price.`]);
  if (!fin(mid)) return early(['Waiting for a live Polymarket price.'], null);
  const sp = stackedP(f, mid), mg = margin(t, cfg), p = sp.p, rc = recrossP(f).p;
  const wp = windowPnl({ realized: inp.realizedWindow || 0, position: inp.position, bidUp: inp.bidUp, bidDown: inp.bidDown, pUp: p, cfg });
  const out = { ...base, p, pLo: Math.max(0, p - mg), pHi: Math.min(1, p + mg), margin: mg, pRecross: rc, windowPnl: wp, features: f, modelValid: sp.valid };
  const pos = inp.position && inp.position.qty > 0 ? inp.position : null;
  const sizes = {};
  for (const side of ['Up', 'Down']) {
    const ps = side === 'Up' ? p : 1 - p, ask = side === 'Up' ? inp.askUp : inp.askDown;
    sizes[side] = sizeBet({ p: ps, ask, margin: mg, bank: a.bank, realizedToday: a.realizedToday, openWorstLoss: a.openWorstLoss, pendingCost: a.pendingCost, spentWindow: inp.spentWindow || 0, sig5Bps: inp.sig5Bps, medSig5Bps: cfg.medSig5Bps, serverLock: a.serverLock, cfg });
  }
  const canEnter = t <= cfg.lastEntrySec;
  const best = ['Up', 'Down'].map((s) => [s, sizes[s]]).filter(([, z]) => canEnter && z.stake > 0).sort((x, y) => y[1].edgeLo - x[1].edgeLo)[0];
  const newEV = best ? best[1].stake * best[1].edgePt / cost(best[0] === 'Up' ? inp.askUp : inp.askDown, cfg) : 0;
  out.options = { hold: wp.holdEV, close: wp.closeEV, partial: fin(wp.holdEV) ? (wp.holdEV + wp.closeEV) / 2 : null, newTrade: best ? wp.holdEV + newEV : null, nothing: pos ? wp.holdEV : wp.realized };
  if (pos) {
    const ps = pos.side === 'Up' ? p : 1 - p, bid = wp.bid, bidNet = fin(bid) ? bid - fee(bid, cfg) : null;
    const worst = Math.max(0, wp.cost - (inp.realizedWindow || 0) * 0); // the held cost is the open worst case
    if (fin(bidNet) && bidNet > ps + mg) {
      return { ...out, action: wp.unrealized > 0 ? 'TAKE PROFIT' : 'EXIT POSITION', side: pos.side, stake: 0, maxLoss: 0,
        reasons: [`Selling at the bid (${(bid * 100).toFixed(0)}¢ net of fee) beats the model's ${(ps * 100).toFixed(0)}% ± ${(mg * 100).toFixed(0)} for ${pos.side}.`, wp.unrealized > 0 ? 'It locks in the gain.' : 'Holding is worth less than selling; the loss is accepted rather than chased.'] };
    }
    if ((a.openWorstLoss ?? worst) > budgetLeft({ ...a, openWorstLoss: 0, pendingCost: 0, cfg }) + 1e-9 && fin(bidNet) && bidNet > 0) {
      const over = (a.openWorstLoss ?? worst) - budgetLeft({ ...a, openWorstLoss: 0, pendingCost: 0, cfg });
      const qty = Math.min(pos.qty, over / Math.max(1e-6, pos.entry || bid));
      return { ...out, action: 'REDUCE POSITION', side: pos.side, stake: 0, reduceQty: Math.ceil(qty * 100) / 100, maxLoss: wp.cost,
        reasons: [`The open worst case ($${(a.openWorstLoss ?? worst).toFixed(2)}) is over the loss budget left; selling ${qty.toFixed(2)} shares brings it back inside.`] };
    }
    if (best) return { ...out, action: `BUY ${best[0].toUpperCase()} — $${best[1].stake.toFixed(2)}`, side: best[0], stake: best[1].stake, evNet: newEV, edgeLo: best[1].edgeLo, maxLoss: best[1].stake,
      reasons: [`A new, independent bet: ${best[1].reasons.join('; ')}.`, best[0] !== pos.side ? 'It is not a hedge of the losing side; it passes the same edge test on its own.' : 'Adds to the same side only because the edge test passes again, not because of the price move.'] };
    return { ...out, action: 'HOLD', side: pos.side, stake: 0, maxLoss: wp.cost,
      reasons: [`Holding is worth about ${(ps * 100).toFixed(0)}¢ a share; the bid pays ${fin(bidNet) ? (bidNet * 100).toFixed(0) + '¢' : 'nothing'}. No sell beats holding by more than the ${(mg * 100).toFixed(0)}-pt margin.`, wp.toBreakeven > 0 ? `Breakeven needs +$${wp.toBreakeven.toFixed(2)}; no positive-edge trade offers it now, so nothing is added to chase it.` : 'The window is at or above breakeven.'] };
  }
  if (best) return { ...out, action: `BUY ${best[0].toUpperCase()} — $${best[1].stake.toFixed(2)}`, side: best[0], stake: best[1].stake, evNet: newEV, edgeLo: best[1].edgeLo, maxLoss: best[1].stake, reasons: best[1].reasons };
  const why = !canEnter ? ['Past 4:00 into the window: no new entries (outside the tested range).'] : [`Up: ${sizes.Up.reasons[0]}.`, `Down: ${sizes.Down.reasons[0]}.`];
  if (budget < cfg.minOrder) why.unshift('The daily loss budget is used up: no new bets until midnight Chicago.');
  return { ...out, reasons: why };
}
