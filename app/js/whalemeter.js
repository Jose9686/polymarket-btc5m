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
    out.lean = out.net30 > 0 ? 'Up' : out.net30 < 0 ? 'Down' : out.net > 0 ? 'Up' : out.net < 0 ? 'Down' : null;
    return out;
  }
}

const k = (v) => (v >= 1000 ? `$${(v / 1000).toFixed(1)}K` : `$${Math.round(v)}`);
export function meterText(r, minUsd = WHALE_MIN_USD) {
  if (!r || !r.n) return `🐋 No whale trades (≥${k(minUsd)}) yet this window`;
  return `🐋 Whales ≥${k(minUsd)}: Up ${k(r.up)} · Down ${k(r.down)} this window · last 30 s Up ${k(r.up30)} · Down ${k(r.down30)}`;
}

// The trader-rating bot (wallets.py, GET /api/wallets): what the 25 best-rated polymarket.com wallets have bought this window.
// Shown only while its numbers belong to the live window. The verdict says whether the rating has passed its own test.
export function walletText(st, start) {
  const l = st && st.live, r = (st && st.rating) || {};
  const verdict = r.verdict ? ` · rating test ${r.verdict}` : '';
  if (!l || l.start !== start) return r.verdict ? `⭐ Top traders: nothing yet this window${verdict}` : '';
  const lag = l.lag_s != null ? ` · ${Math.round(l.lag_s)} s behind` : '';
  return `⭐ Top 25 traders: Up ${k(l.up)} · Down ${k(l.down)}${lag}${verdict}`;
}
