// Whales: who is moving size in this market, which side they favor, and when they sell.
// Pure logic, no DOM, so the tests run it in Node on real Polymarket trade rows.
//
// Source: Polymarket's Data API v2 /v2/trades?condition=<conditionId>&taker_only=true (rows mapped by api.js). Each row is one
// taker execution with the wallet that sent it (proxyWallet), BUY or SELL, the outcome token,
// shares (size) and price. A resting limit order that gets filled (the maker side) is not in
// takerOnly rows, so a whale that exits only through resting orders shows up later, in the
// holders list, not here. The panel says so.
//
// Definitions (the same everywhere: panel, markers, alerts):
//   USDC of a trade      price x size
//   whale wallet         a wallet whose total traded USDC in the lookback is >= minUsd. Total, not
//                        per trade, so a whale that splits one order into twenty small fills counts.
//   side a trade favors  BUY outcome k favors k. SELL outcome k favors the other outcome (binary
//                        markets only): selling Up is a bet against Up.
//   favor dollars        what the equivalent position costs. BUY: price x size. SELL of k at p in a
//                        binary market is the same position as BUYING the other side at 1 - p, so it
//                        counts size x (1 - p). Selling 369K shares at 99.9c to take profit is a $370
//                        bet against, not a $369K one (a real case in tests/fixtures/whale_trades.json).
//   whale sell           any SELL by a whale wallet (it is leaving, or trimming, that outcome).

export const WHALE_DEFAULTS = { minUsd: 1000, lookback: 'auto', showBuys: false, alert: true, flowFloor: 100 };

// A Data API /trades row -> the shape used here. Accepts rows already mapped by api.trades().
export function normTrade(x) {
  const size = +x.size, price = +x.price;
  return {
    t: +(x.t ?? x.timestamp), price, size, usd: price * size, side: String(x.side || '').toUpperCase(),
    oi: +(x.outcomeIndex ?? x.oi), outcome: x.outcome || '', asset: String(x.asset ?? ''),
    wallet: String(x.wallet ?? x.proxyWallet ?? '').toLowerCase(), name: x.name || x.pseudonym || '',
    tx: x.tx ?? x.transactionHash ?? '',
  };
}

export const tradeKey = (t) => `${t.tx}|${t.t}|${t.wallet}|${t.asset}|${t.side}|${t.price}|${t.size}`;
export const shortWallet = (w) => (w && w.length > 10 ? `${w.slice(0, 6)}…${w.slice(-4)}` : w || '?');

// Outcome a trade favors, or null when that is not defined (a SELL in a market with 3+ outcomes).
export function favored(t, nOutcomes = 2) {
  if (!Number.isInteger(t.oi) || t.oi < 0) return null;
  if (t.side === 'BUY') return t.oi;
  if (t.side === 'SELL') return nOutcomes === 2 ? 1 - t.oi : null;
  return null;
}

// Dollars a trade puts behind the side it favors (see the header), or 0 when undefined.
export function favorUsd(t, nOutcomes = 2) {
  if (favored(t, nOutcomes) === null) return 0;
  return t.side === 'SELL' ? t.size * (1 - t.price) : t.price * t.size;
}

// Lookback in seconds for a setting; 'auto' = the whole market for a 5/15-minute window, else 24 h.
export function lookbackSeconds(setting, { recurring = false } = {}) {
  if (setting === 'all') return null;
  if (setting === 'auto' || setting === undefined || setting === null) return recurring ? null : 86400;
  const n = +setting;
  return Number.isFinite(n) && n > 0 ? n : null;
}

export class WhaleBook {
  constructor({ minUsd = WHALE_DEFAULTS.minUsd, nOutcomes = 2, lookback = null, now } = {}) {
    this.minUsd = minUsd; this.n = nOutcomes; this.lookback = lookback;
    this.now = now || (() => Math.floor(Date.now() / 1000));
    this.trades = []; this.keys = new Set();
  }

  // Adds rows (deduped); returns the ones that were new, oldest first.
  add(rows) {
    const fresh = [];
    for (const r of rows) {
      const t = normTrade(r);
      if (!t.wallet || !Number.isFinite(t.t) || !(t.size > 0) || !(t.price >= 0)) continue;
      const k = tradeKey(t);
      if (this.keys.has(k)) continue;
      this.keys.add(k); this.trades.push(t); fresh.push(t);
    }
    if (fresh.length) this.trades.sort((a, b) => a.t - b.t);
    return fresh.sort((a, b) => a.t - b.t);
  }

  get since() { return this.lookback ? this.now() - this.lookback : -Infinity; }
  inRange() { const s = this.since; return this.trades.filter((t) => t.t >= s); }

  // Per-wallet totals over the lookback, every wallet (whale or not).
  walletStats(list = this.inRange()) {
    const by = new Map();
    for (const t of list) {
      let w = by.get(t.wallet);
      if (!w) {
        w = { wallet: t.wallet, name: '', gross: 0, trades: 0, buyUsd: Array(this.n).fill(0), sellUsd: Array(this.n).fill(0),
          netShares: Array(this.n).fill(0), favorUsd: Array(this.n).fill(0), lastSell: null, lastTrade: null };
        by.set(t.wallet, w);
      }
      if (t.name) w.name = t.name;
      w.gross += t.usd; w.trades++; w.lastTrade = t;
      if (t.oi >= 0 && t.oi < this.n) {
        if (t.side === 'BUY') { w.buyUsd[t.oi] += t.usd; w.netShares[t.oi] += t.size; }
        else if (t.side === 'SELL') { w.sellUsd[t.oi] += t.usd; w.netShares[t.oi] -= t.size; w.lastSell = t; }
      }
      const f = favored(t, this.n);
      if (f !== null && f < this.n) w.favorUsd[f] += favorUsd(t, this.n);
    }
    for (const w of by.values()) {
      const tot = w.favorUsd.reduce((a, b) => a + b, 0);
      let best = null;
      w.favorUsd.forEach((v, i) => { if (v > 0 && (best === null || v > w.favorUsd[best])) best = i; });
      w.favors = best; w.lean = tot > 0 && best !== null ? w.favorUsd[best] / tot : null;
    }
    return by;
  }

  whaleWallets(stats = this.walletStats()) { return new Set([...stats.values()].filter((w) => w.gross >= this.minUsd).map((w) => w.wallet)); }

  summary() {
    const list = this.inRange(), stats = this.walletStats(list), whales = this.whaleWallets(stats);
    const favor = Array(this.n).fill(0), buyUsd = Array(this.n).fill(0), sellUsd = Array(this.n).fill(0);
    let gross = 0, allGross = 0;
    const sells = [];
    for (const t of list) {
      allGross += t.usd;
      if (!whales.has(t.wallet)) continue;
      gross += t.usd;
      if (t.oi >= 0 && t.oi < this.n) (t.side === 'BUY' ? buyUsd : sellUsd)[t.oi] += t.usd;
      const f = favored(t, this.n);
      if (f !== null && f < this.n) favor[f] += favorUsd(t, this.n);
      if (t.side === 'SELL') sells.push(t);
    }
    const tot = favor.reduce((a, b) => a + b, 0);
    let favors = null;
    favor.forEach((v, i) => { if (v > 0 && (favors === null || v > favor[favors])) favors = i; });
    const wallets = [...stats.values()].filter((w) => whales.has(w.wallet)).sort((a, b) => b.gross - a.gross);
    return {
      minUsd: this.minUsd, since: Number.isFinite(this.since) ? this.since : (list[0]?.t ?? null), trades: list.length,
      whaleCount: wallets.length, whaleGross: gross, allGross, whaleShare: allGross > 0 ? gross / allGross : null,
      favorUsd: favor, buyUsd, sellUsd, favors, lean: tot > 0 && favors !== null ? favor[favors] / tot : null,
      wallets, sells: sells.reverse(), // newest first
    };
  }

  // Chart markers: whale sells (and buys, if asked) grouped per wallet, outcome and side inside one
  // chart bar, so a whale that sells in ten fills gets one marker with the total.
  markers({ tfSec, showBuys = false } = {}) {
    const list = this.inRange(), whales = this.whaleWallets(this.walletStats(list));
    const groups = new Map();
    for (const t of list) {
      if (!whales.has(t.wallet) || (t.side !== 'SELL' && !(showBuys && t.side === 'BUY'))) continue;
      const bucket = tfSec > 0 ? Math.floor(t.t / tfSec) * tfSec : t.t;
      const k = `${bucket}|${t.wallet}|${t.oi}|${t.side}`;
      const g = groups.get(k) || { ts: t.t, wallet: t.wallet, name: t.name, oi: t.oi, outcome: t.outcome, side: t.side, usd: 0, shares: 0 };
      g.usd += t.usd; g.shares += t.size; g.ts = Math.max(g.ts, t.t);
      groups.set(k, g);
    }
    return [...groups.values()].sort((a, b) => a.ts - b.ts);
  }

  // New whale sells among `fresh` (a list add() returned), totalled per wallet and outcome. Used for
  // alerts, so only trades that arrived after the first load can fire one.
  newSells(fresh) {
    const whales = this.whaleWallets(), by = new Map();
    for (const t of fresh) {
      if (t.side !== 'SELL' || !whales.has(t.wallet) || t.t < this.since) continue;
      const k = `${t.wallet}|${t.oi}`;
      const g = by.get(k) || { wallet: t.wallet, name: t.name, oi: t.oi, outcome: t.outcome, usd: 0, shares: 0, ts: t.t, price: t.price };
      g.usd += t.usd; g.shares += t.size; g.ts = Math.max(g.ts, t.t); g.price = t.price;
      by.set(k, g);
    }
    return [...by.values()];
  }
}

// Data API /holders?market=<conditionId> -> per outcome: total shares held by the top holders and the
// list. Polymarket answers [{token, holders:[{proxyWallet, amount, outcomeIndex, name, pseudonym}]}].
// Each share pays $1 if its outcome wins, so shares are the payout each side is positioned for.
export function summarizeHolders(resp, market) {
  const n = market.tokens.length, out = Array.from({ length: n }, () => ({ shares: 0, top: [] }));
  for (const grp of Array.isArray(resp) ? resp : []) {
    const tokIdx = market.tokens.map(String).indexOf(String(grp.token));
    for (const h of grp.holders || []) {
      const i = Number.isInteger(+h.outcomeIndex) && h.outcomeIndex !== null && h.outcomeIndex !== undefined ? +h.outcomeIndex : tokIdx;
      if (!(i >= 0 && i < n)) continue;
      const amount = +h.amount;
      if (!(amount > 0)) continue;
      out[i].shares += amount;
      out[i].top.push({ wallet: String(h.proxyWallet || '').toLowerCase(), name: h.name || h.pseudonym || '', shares: amount });
    }
  }
  for (const o of out) o.top.sort((a, b) => b.shares - a.shares);
  const tot = out.reduce((a, o) => a + o.shares, 0);
  let favors = null;
  out.forEach((o, i) => { if (o.shares > 0 && (favors === null || o.shares > out[favors].shares)) favors = i; });
  return { outcomes: out, favors, lean: tot > 0 && favors !== null ? out[favors].shares / tot : null, total: tot };
}

// Per-bar flow for the "Whale Flow" indicator, from trades WITHOUT wallets (the WebSocket has none):
// each bar gets the signed favor dollars of every single trade >= floor, + when it favors the charted outcome.
// The indicator then sums those >= its own minimum. Bars outside the trade coverage get null.
export function signedUsd(t, chartedOi, nOutcomes = 2) {
  const f = favored(t, nOutcomes);
  if (f === null) return null;
  const usd = favorUsd(t, nOutcomes);
  return f === chartedOi ? usd : -usd;
}

export function attachWhaleFlow(bars, trades, sec, coverageStart, chartedOi, { floor = WHALE_DEFAULTS.flowFloor, nOutcomes = 2 } = {}) {
  const idx = new Map(bars.map((b, i) => [b.time, i]));
  for (const b of bars) b.flow = coverageStart !== null && coverageStart !== undefined && b.time >= Math.floor(coverageStart / sec) * sec ? [] : null;
  for (const t of trades) {
    const s = signedUsd(t, chartedOi, nOutcomes);
    if (s === null || !(Math.abs(s) >= floor)) continue;
    const i = idx.get(Math.floor(t.t / sec) * sec);
    if (i !== undefined && bars[i].flow) bars[i].flow.push(s);
  }
}
