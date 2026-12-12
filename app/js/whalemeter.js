// Whale meter for the window view (btc.html): big trades on polymarket.com's Up/Down book for the live window.
// SHOWN FOR INFORMATION ONLY. Auto does not read it. The 2026-12-01 study (research/btc5m_whales_2026-12-01.md,
// 1,203 settled windows, 1.86M trades) found whales win about as often as the price they pay, and the price
// move they cause finishes within about a second. So the meter tells you what is happening, not what to do.
//
// Source: the CLOB market socket's last_trade_price events (js/ws.js): token side Up|Down, taker BUY|SELL, price, size, tsMs.
// One order often fills as several prints in the same instant, so fills of the same token and taker side
// within MERGE_MS are merged into one print before the size test (the study's method).
// Direction: BUY Up or SELL Down favours Up; BUY Down or SELL Up favours Down.

export const WHALE_MIN_USD = 500, MERGE_MS = 300, RECENT_MS = 30000;

const favoursOf = (side, taker) => ((side === 'Up') === (taker === 'BUY') ? 'Up' : 'Down');

export class WhaleMeter {
  constructor({ minUsd = WHALE_MIN_USD } = {}) { this.minUsd = minUsd; this.reset(null); }
  reset(start) { this.start = start; this.prints = []; this.cur = null; }
  // One fill. side: 'Up'|'Down' (the token), taker: 'BUY'|'SELL'.
  add({ side, taker, price, size, tsMs }) {
    if (!(price > 0) || !(size > 0) || (side !== 'Up' && side !== 'Down')) return;
    const t = String(taker || '').toUpperCase(), usd = price * size;
    const c = this.cur;
    if (c && c.side === side && c.taker === t && tsMs - c.last <= MERGE_MS) { c.usd += usd; c.last = tsMs; return; }
    this._close();
    this.cur = { side, taker: t, usd, ms: tsMs, last: tsMs };
  }
  _close() {
    const c = this.cur; this.cur = null;
    if (!c || c.usd < this.minUsd) return;
    this.prints.push({ ms: c.ms, usd: c.usd, favours: favoursOf(c.side, c.taker) });
  }
  // Totals at time nowMs: dollars of whale prints favouring each side, in the window and in the last 30 s.
  read(nowMs) {
    const all = this.prints.slice();
    const c = this.cur; // a print still filling counts once it is big enough
    if (c && c.usd >= this.minUsd) all.push({ ms: c.ms, usd: c.usd, favours: favoursOf(c.side, c.taker) });
    const sum = (xs, s) => xs.filter((p) => p.favours === s).reduce((a, p) => a + p.usd, 0);
    const recent = all.filter((p) => nowMs - p.ms <= RECENT_MS && p.ms <= nowMs);
    const out = { n: all.length, up: sum(all, 'Up'), down: sum(all, 'Down'), up30: sum(recent, 'Up'), down30: sum(recent, 'Down'), last: all[all.length - 1] || null };
    out.net = out.up - out.down; out.net30 = out.up30 - out.down30;
    out.lean = verdictOf(out.up, out.down); // the whole window: the same verdict the line prints (the owner 2026-12-07)
    return out;
  }
}

// Bull or bear, nothing else (the owner, 2026-12-07: "just whales are bear or bull for both markets").
// 'Up' (bullish) or 'Down' (bearish) when one side has at least MIXED_RATIO times the other's whale dollars this window,
// 'Mixed' when closer, null when no whale has traded. The whale page (whales.html) keeps every number.
export const MIXED_RATIO = 1.2;
export function verdictOf(up, down) {
  if (!(up > 0) && !(down > 0)) return null;
  if (up >= down * MIXED_RATIO) return 'Up';
  if (down >= up * MIXED_RATIO) return 'Down';
  return 'Mixed';
}
export const verdictWord = (v) => (v === 'Up' ? 'BULLISH 🟢' : v === 'Down' ? 'BEARISH 🔴' : v === 'Mixed' ? 'MIXED ⚪' : 'no big trades yet');
export function meterText(r) {
  return `🐋 Polymarket whales: ${verdictWord(r && r.n ? r.lean : null)}`;
}

const k = (v) => (v >= 1000 ? `$${(v / 1000).toFixed(1)}K` : `$${Math.round(v)}`);
// The trader-rating bot (wallets.py, GET /api/wallets): what the 25 best-rated polymarket.com wallets have bought this window.
// Off the window view since 2026-12-07 (bull/bear only there): returns '' unless {show: true}.
export function walletText(st, start, { show = false } = {}) {
  if (!show) return '';
  const l = st && st.live, r = (st && st.rating) || {};
  const verdict = r.verdict ? ` · rating test ${r.verdict}` : '';
  if (!l || l.start !== start) return r.verdict ? `⭐ Top traders: nothing yet this window${verdict}` : '';
  const lag = l.lag_s != null ? ` · ${Math.round(l.lag_s)} s behind` : '';
  return `⭐ Top 25 traders: Up ${k(l.up)} · Down ${k(l.down)}${lag}${verdict}`;
}
