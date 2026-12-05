// Whale page (whales.html): the big trades of one Up/Down window, from Polymarket's Data API v2 trades.
// Pure logic, no DOM, so tests run it in Node.
//
// INFORMATION ONLY. Auto does not read any of this. The 2026-12-01 study (research/btc5m_whales_2026-12-01.md,
// 1,203 windows) found whales win about as often as the price they pay, and the price move they cause is over
// within about a second. The page says so in plain words.
//
// Same definitions as the window view's whale line (js/whalemeter.js), so the two agree:
//   dollars of a trade   price x shares
//   whale trade          $500 or more. Fills by the same wallet, on the same token and the same buy/sell side, within
//                        1 second are one trade (one order often fills as many small pieces).
//   side it favours      BUY Up or SELL Down favours Up; BUY Down or SELL Up favours Down.
// The line on the window view reads the live socket (a second sooner, no wallet names) and merges fills within 300 ms
// by token and side, so its totals can differ a little from this page.

export const WHALE_MIN_USD = 500, MERGE_S = 1, RECENT_S = 30;

export const favoursOf = (side, taker) => ((side === 'Up') === (taker === 'BUY') ? 'Up' : 'Down');

// tokens: {assetId: 'Up'|'Down'} for the window's market. rows: Data API trade rows (api.js tradeRow shape:
// t (s), price, size, side BUY|SELL, asset, wallet, name). Only rows with start <= t < end count.
export function whaleTrades(rows, { tokens, start, end, minUsd = WHALE_MIN_USD }) {
  const xs = rows.filter((r) => tokens[r.asset] && r.t >= start && r.t < end && r.price > 0 && r.size > 0)
    .sort((a, b) => a.t - b.t);
  const open = new Map(); // wallet|asset|side -> the trade still being merged
  const done = [];
  for (const r of xs) {
    const side = tokens[r.asset], taker = String(r.side || '').toUpperCase();
    const key = `${r.wallet}|${r.asset}|${taker}`, usd = r.price * r.size, c = open.get(key);
    if (c && r.t - c.last <= MERGE_S) { c.usd += usd; c.shares += r.size; c.fills++; c.last = r.t; continue; }
    if (c) done.push(c);
    open.set(key, { t: r.t, last: r.t, side, taker, usd, shares: r.size, fills: 1, wallet: r.wallet, name: r.name || '' });
  }
  done.push(...open.values());
  return done.filter((c) => c.usd >= minUsd)
    .map((c) => ({ t: c.t, side: c.side, taker: c.taker, favours: favoursOf(c.side, c.taker), usd: c.usd, shares: c.shares,
      price: c.usd / c.shares, fills: c.fills, wallet: c.wallet, name: c.name }))
    .sort((a, b) => a.t - b.t);
}

// Totals at time now (s): the numbers on the window view's line, plus counts and the biggest trade.
export function whaleTotals(trades, now) {
  const sum = (xs, s) => xs.filter((p) => p.favours === s).reduce((a, p) => a + p.usd, 0);
  const recent = trades.filter((p) => p.t <= now && now - p.t <= RECENT_S);
  const out = { n: trades.length, nUp: trades.filter((p) => p.favours === 'Up').length, up: sum(trades, 'Up'), down: sum(trades, 'Down'),
    up30: sum(recent, 'Up'), down30: sum(recent, 'Down'), biggest: trades.reduce((b, p) => (!b || p.usd > b.usd ? p : b), null) };
  out.nDown = out.n - out.nUp; out.net = out.up - out.down;
  out.lean = out.net > 0 ? 'Up' : out.net < 0 ? 'Down' : null;
  return out;
}

// Running totals for the chart: one point at the window open, then one after each whale trade.
export function runningTotals(trades, start) {
  const pts = [{ t: start, up: 0, down: 0 }];
  let up = 0, down = 0;
  for (const p of trades) { if (p.favours === 'Up') up += p.usd; else down += p.usd; pts.push({ t: p.t, up, down }); }
  return pts;
}

// The winner of a settled window from its Gamma market: 'Up' | 'Down' | null (not settled yet).
export function winnerOf(m) {
  if (!m || !m.closed || !Array.isArray(m.prices) || m.prices.length < 2) return null;
  const i = m.prices.findIndex((p) => p >= 0.99);
  return i < 0 ? null : (/down/i.test(m.outcomes?.[i] || '') ? 'Down' : 'Up');
}

// {assetId: 'Up'|'Down'} from a normalized Gamma market.
export function tokenSides(m) {
  const out = {};
  (m?.tokens || []).forEach((tok, i) => { out[String(tok)] = /down/i.test(m.outcomes?.[i] || '') ? 'Down' : 'Up'; });
  return out;
}

export const fmtK = (v) => (v >= 1e6 ? `$${(v / 1e6).toFixed(2)}M` : v >= 1000 ? `$${(v / 1000).toFixed(1)}K` : `$${Math.round(v)}`);

// Rate per second: dollars a second behind each side over the last `span` seconds (live), or per bucket over the window (chart).
// Works on whale trades or, with minUsd 0 in whaleTrades, on every trade.
export function flowRate(trades, now, span = RECENT_S) {
  const xs = trades.filter((p) => p.t <= now && now - p.t < span);
  const sum = (s) => xs.filter((p) => p.favours === s).reduce((a, p) => a + p.usd, 0);
  return { up: sum('Up') / span, down: sum('Down') / span };
}
export function rateBuckets(trades, start, sec, bucket = 10) {
  const n = Math.ceil(sec / bucket), out = Array.from({ length: n }, (_, i) => ({ t: start + i * bucket, up: 0, down: 0 }));
  for (const p of trades) { const i = Math.floor((p.t - start) / bucket); if (i >= 0 && i < n) out[i][p.favours === 'Up' ? 'up' : 'down'] += p.usd / bucket; }
  return out;
}
