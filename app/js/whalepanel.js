// The Whales panel: keeps a WhaleBook (js/whales.js) filled from Polymarket's Data API for the open
// market, shows which side the whales favor (by their trades and by the top holders' positions),
// marks whale sells on the chart, and alerts when a whale sells.
//
// Freshness: the newest page of trades is polled every few seconds, and at once (debounced) when the
// WebSocket reports a trade big enough to matter, because the WebSocket carries no wallet.

import { WhaleBook, WHALE_DEFAULTS, summarizeHolders, lookbackSeconds, shortWallet } from './whales.js';
import { parseSlug } from './recurring.js';
import { fmtCents } from './chart.js';
import { h, makeDraggable } from './ui.js';
import * as store from './storage.js';

export const fmtUsd = (v) => {
  const a = Math.abs(v), s = v < 0 ? '-' : '';
  return a >= 1e6 ? `${s}$${(a / 1e6).toFixed(2)}M` : a >= 1e3 ? `${s}$${(a / 1e3).toFixed(a >= 1e4 ? 0 : 1)}K` : `${s}$${a.toFixed(0)}`;
};
const fmtShares = (v) => Math.round(v).toLocaleString('en-US');
const hms = (t) => new Date(t * 1000).toISOString().slice(11, 19);
// A time of day, with the date in front when it is not today.
const when = (t) => { const d = new Date(t * 1000).toISOString(); return d.slice(0, 10) === new Date().toISOString().slice(0, 10) ? d.slice(11, 19) : `${d.slice(0, 10)} ${d.slice(11, 16)}`; };
const LOOKBACKS = [['auto', 'Auto'], ['3600', '1 h'], ['86400', '24 h'], ['604800', '7 days'], ['all', 'All loaded']];
const OUT_COLORS = ['var(--up)', 'var(--down)', '#ab47bc', '#ffa726', '#42a5f5'];

export class WhalePanel {
  constructor({ api, view, panel, button, toast, beep, pollMs = 4000, holdersMs = 15000 }) {
    Object.assign(this, { api, view, panel, button, toast, beep, pollMs, holdersMs });
    this.cfg = { ...WHALE_DEFAULTS, ...(store.loadUI().whales || {}) };
    this.market = null; this.session = null; this.book = null; this.holders = null; this.holdersErr = null;
    this.timer = null; this.hTimer = null; this.kick = null; this.lastPoll = 0; this.loaded = false; this.err = null; this.seq = 0;
    button.addEventListener('click', (e) => {
      panel.hidden = !panel.hidden;
      if (!panel.hidden && !panel.style.left) { const r = e.currentTarget.getBoundingClientRect(); panel.style.left = `${Math.max(8, Math.min(window.innerWidth - 432, r.left))}px`; panel.style.top = `${r.bottom + 6}px`; }
      if (!panel.hidden) this.fetchHolders();
      this.render();
    });
  }

  save() { const ui = store.loadUI(); ui.whales = this.cfg; store.saveUI(ui); }

  get recurring() { return !!parseSlug(this.market?.slug || ''); }
  get live() {
    const m = this.market;
    return m && !m.closed && (!m.endTs || Date.now() / 1000 < m.endTs + 120);
  }

  open(market, session) {
    this.stop();
    const my = ++this.seq;
    this.market = market; this.session = session; this.loaded = false; this.err = null; this.holders = null; this.holdersErr = null;
    const end = market.closed && market.endTs ? market.endTs : null;
    this.book = new WhaleBook({ minUsd: this.cfg.minUsd, nOutcomes: market.tokens.length, lookback: lookbackSeconds(this.cfg.lookback, { recurring: this.recurring }),
      now: () => { const n = Math.floor(Date.now() / 1000); return end ? Math.min(n, end) : n; } });
    this.render(); this.paintButton();
    this.loadHistory(my);
    this.fetchHolders();
    if (this.live) {
      this.timer = setInterval(() => this.poll(), this.pollMs);
      this.hTimer = setInterval(() => { if (!this.panel.hidden) this.fetchHolders(); }, this.holdersMs);
    }
  }

  stop() {
    clearInterval(this.timer); clearInterval(this.hTimer); clearTimeout(this.kick);
    this.timer = this.hTimer = this.kick = null;
  }

  async loadHistory(my) {
    const s = this.session, since = Number.isFinite(this.book.since) ? Math.max(this.book.since, s.from) : s.from;
    try {
      const r = await this.api.trades(this.market.conditionId, { since, signal: s.abort.signal });
      if (my !== this.seq) return;
      this.book.add(r.trades);
      this.coverage = r.coverageStart; this.complete = r.complete;
    } catch (e) { if (e.name === 'AbortError' || my !== this.seq) return; this.err = e.message; }
    this.loaded = true;
    this.refresh();
  }

  async poll() {
    if (!this.market || !this.loaded) return;
    const my = this.seq;
    this.lastPoll = Date.now();
    try {
      const rows = await this.api.recentTrades(this.market.conditionId, { signal: this.session.abort.signal });
      if (my !== this.seq) return;
      this.err = null;
      const fresh = this.book.add(rows);
      if (!fresh.length) { this.paintButton(); return; }
      if (this.cfg.alert) for (const g of this.book.newSells(fresh)) this.alertSell(g);
      this.refresh();
    } catch (e) { if (e.name !== 'AbortError' && my === this.seq) { this.err = e.message; this.render(); } }
  }

  // A WebSocket trade of either outcome: if it is big, poll now instead of waiting for the timer.
  onLiveTrade(t) {
    if (!this.live || !this.loaded || !(t.price * t.size >= Math.min(this.cfg.minUsd, WHALE_DEFAULTS.flowFloor))) return;
    if (this.kick) return;
    const wait = Math.max(700, 1500 - (Date.now() - this.lastPoll));
    this.kick = setTimeout(() => { this.kick = null; this.poll(); }, wait);
  }

  async fetchHolders() {
    if (!this.market) return;
    const my = this.seq;
    try {
      const r = await this.api.holders(this.market.conditionId, { signal: this.session?.abort.signal });
      if (my !== this.seq) return;
      this.holders = summarizeHolders(r, this.market); this.holdersErr = null;
    } catch (e) { if (e.name === 'AbortError' || my !== this.seq) return; this.holdersErr = e.message; }
    this.render(); this.paintButton();
  }

  alertSell(g) {
    const out = this.outName(g.oi);
    this.toast(`🐋 Whale ${g.name || shortWallet(g.wallet)} sold ${fmtShares(g.shares)} ${out} (${fmtUsd(g.usd)}) at ${fmtCents(g.price)} · ${hms(g.ts)} UTC`, 'whale', 9000);
    this.beep?.(440);
  }

  outName(i) { return this.market?.outcomes[i] || `Outcome ${i + 1}`; }

  // Recompute markers, the toolbar badge and the panel.
  refresh() { this.markers(); this.paintButton(); this.render(); }

  markers() {
    if (!this.book || !this.session) return this.view.setWhaleMarkers([]);
    const tfSec = this.session.isTick ? 0 : this.session.tf.sec;
    this.view.setWhaleMarkers(this.book.markers({ tfSec, showBuys: this.cfg.showBuys }).map((g) => (g.side === 'SELL'
      ? { ts: g.ts, position: 'aboveBar', color: '#ef5350', shape: 'arrowDown', text: `🐋 SELL ${this.outName(g.oi)} ${fmtUsd(g.usd)}` }
      : { ts: g.ts, position: 'belowBar', color: '#26a69a', shape: 'arrowUp', text: `🐋 BUY ${this.outName(g.oi)} ${fmtUsd(g.usd)}` })));
  }

  paintButton() {
    const b = this.button.querySelector('b');
    if (!this.book || !this.loaded) { b.textContent = '…'; b.style.color = ''; return; }
    const s = this.book.summary();
    if (s.favors === null) { b.textContent = s.whaleCount ? 'even' : '0'; b.style.color = ''; return; }
    b.textContent = `${this.outName(s.favors)} ${Math.round(100 * s.lean)}%`;
    b.style.color = OUT_COLORS[s.favors] || '';
  }

  setCfg(k, v) {
    this.cfg[k] = v; this.save();
    if (!this.book) return;
    if (k === 'minUsd') this.book.minUsd = v;
    if (k === 'lookback') {
      const before = this.book.lookback, after = lookbackSeconds(v, { recurring: this.recurring });
      this.book.lookback = after;
      // A longer lookback than what was loaded: fetch the older trades.
      if (after === null || (before !== null && after > before)) { this.loaded = false; this.loadHistory(this.seq); }
    }
    this.refresh();
  }

  // ---------------- the panel ----------------
  render() {
    if (this.panel.hidden) return;
    const head = h('div', { class: 'fp-head' }, h('span', {}, '🐋 Whales'), h('span', { class: 'grow' }), h('button', { class: 'ibtn', title: 'Close', onclick: () => { this.panel.hidden = true; }, html: '✕' }));
    makeDraggable(this.panel, head);
    const body = h('div', { class: 'fp-body whale-body' });
    body.append(this.settingsRow());
    if (!this.market) body.append(h('div', { class: 'fp-empty' }, 'Open a market to see its whales.'));
    else if (!this.loaded) body.append(h('div', { class: 'fp-empty' }, 'Loading this market\'s trades from Polymarket…'));
    else this.renderBody(body);
    this.panel.replaceChildren(head, body);
  }

  settingsRow() {
    const min = h('input', { type: 'number', min: 50, step: 50, value: this.cfg.minUsd, title: 'A wallet is a whale when it has traded at least this many dollars in the lookback' });
    min.addEventListener('change', () => { const v = +min.value; if (v >= 1) this.setCfg('minUsd', v); });
    const lb = h('select', { title: 'How far back to count. Auto = the whole window for 5/15-minute markets, 24 h otherwise.' }, ...LOOKBACKS.map(([v, l]) => h('option', { value: v, selected: String(this.cfg.lookback) === v }, l)));
    lb.addEventListener('change', () => this.setCfg('lookback', lb.value));
    const buys = h('input', { type: 'checkbox', checked: this.cfg.showBuys });
    buys.addEventListener('change', () => this.setCfg('showBuys', buys.checked));
    const al = h('input', { type: 'checkbox', checked: this.cfg.alert });
    al.addEventListener('change', () => this.setCfg('alert', al.checked));
    return h('div', { class: 'wset' },
      h('label', {}, 'Whale ≥ $', min), h('label', {}, 'Lookback ', lb),
      h('label', { title: 'Sells are always marked; this adds whale buys' }, buys, ' buys on chart'), h('label', {}, al, ' sell alerts'));
  }

  renderBody(body) {
    const s = this.book.summary(), n = this.market.tokens.length;
    if (this.err) body.append(h('div', { class: 'werr' }, `Polymarket trades request failed: ${this.err}`));

    // 1. Where the whales lean, by what they traded.
    const since = s.since ? `since ${when(s.since)} UTC` : '';
    body.append(h('div', { class: 'wsec' }, 'Whales favor (by their trades)'));
    if (!s.whaleCount) body.append(h('div', { class: 'fp-empty' }, `No wallet has traded ${fmtUsd(s.minUsd)} or more ${since}. ${s.trades.toLocaleString()} trades checked.`));
    else {
      body.append(this.splitBar(s.favorUsd));
      body.append(h('div', { class: 'wnote' }, `${s.whaleCount} whale wallet${s.whaleCount > 1 ? 's' : ''} traded ${fmtUsd(s.whaleGross)}, ${Math.round(100 * (s.whaleShare || 0))}% of all taker volume ${since}. ` +
        (n === 2 ? `Buying ${this.outName(0)} or selling ${this.outName(1)} counts for ${this.outName(0)}, and the other way round; a sell at p counts as buying the other side at 1−p.` : 'Buys only: a sell in a market with 3+ outcomes favors no single outcome.')));
      body.append(h('div', { class: 'wgrid' }, ...this.market.outcomes.flatMap((o, i) => [
        h('span', { style: `color:${OUT_COLORS[i] || 'inherit'}` }, o), h('span', {}, `bought ${fmtUsd(s.buyUsd[i])}`), h('span', {}, `sold ${fmtUsd(s.sellUsd[i])}`)])));
    }

    // 2. Where the biggest positions sit right now.
    body.append(h('div', { class: 'wsec' }, 'Top holders now (positions)'));
    if (this.holdersErr) body.append(h('div', { class: 'werr' }, `Holders request failed: ${this.holdersErr}`));
    else if (!this.holders) body.append(h('div', { class: 'fp-empty' }, 'Loading holders…'));
    else if (!this.holders.total) body.append(h('div', { class: 'fp-empty' }, 'Polymarket lists no holders for this market yet.'));
    else {
      body.append(this.splitBar(this.holders.outcomes.map((o) => o.shares), fmtShares, ' sh'));
      body.append(h('div', { class: 'wnote' }, 'Shares held by the biggest holders of each side (Polymarket lists up to 20 per side); each share pays $1 if its side wins.'));
      for (let i = 0; i < n; i++) {
        const top = this.holders.outcomes[i].top.slice(0, 3);
        if (top.length) body.append(h('div', { class: 'wrow small' }, h('span', { style: `color:${OUT_COLORS[i] || 'inherit'}` }, this.outName(i)),
          h('span', { class: 'meta' }, top.map((x) => `${x.name || shortWallet(x.wallet)} ${fmtShares(x.shares)}`).join(' · '))));
      }
    }

    // 3. The biggest whales and their side.
    if (s.wallets.length) {
      body.append(h('div', { class: 'wsec' }, 'Biggest whales'));
      for (const w of s.wallets.slice(0, 12)) {
        const fav = w.favors === null ? 'no side' : `${this.outName(w.favors)} ${Math.round(100 * w.lean)}%`;
        const pos = w.netShares.map((v, i) => (Math.abs(v) >= 1 ? `${v > 0 ? '+' : ''}${fmtShares(v)} ${this.outName(i)}` : null)).filter(Boolean).join(', ') || 'flat';
        const sold = w.lastSell ? ` · last sell ${when(w.lastSell.t)}` : '';
        body.append(h('div', { class: 'wrow' },
          h('a', { href: `https://polymarket.com/profile/${w.wallet}`, target: '_blank', rel: 'noopener', title: w.wallet }, w.name || shortWallet(w.wallet)),
          h('span', { class: 'wfav', style: `color:${OUT_COLORS[w.favors] || 'var(--muted)'}` }, fav),
          h('span', { class: 'meta' }, `${fmtUsd(w.gross)} traded · ${pos}${sold}`)));
      }
    }

    // 4. When they sell.
    // Fills of one whale on one side within a minute are one sell here (a whale exits in many fills).
    body.append(h('div', { class: 'wsec' }, 'Whale sells'));
    const sells = this.book.markers({ tfSec: 60 }).reverse();
    if (!sells.length) body.append(h('div', { class: 'fp-empty' }, `No whale has sold ${since}.`));
    for (const g of sells.slice(0, 30)) {
      body.append(h('div', { class: 'wrow small' }, h('span', { class: 'meta' }, when(g.ts)),
        h('span', {}, `${g.name || shortWallet(g.wallet)} sold ${fmtShares(g.shares)} `, h('b', { style: `color:${OUT_COLORS[g.oi] || 'inherit'}` }, this.outName(g.oi)), ` at ${fmtCents(g.usd / g.shares)} avg = ${fmtUsd(g.usd)}`)));
    }
    body.append(h('div', { class: 'wnote foot' }, `From Polymarket's Data API (taker trades with wallets, ${this.live ? `refreshed every ${this.pollMs / 1000} s and on every big live trade` : 'market closed'}). ` +
      'A whale that exits only through resting limit orders shows in Top holders, not in sells. ' + (this.complete === false ? `Trades before ${when(this.coverage)} UTC were past the API's page limit.` : '')));
  }

  splitBar(vals, fmt = fmtUsd, unit = '') {
    const tot = vals.reduce((a, b) => a + b, 0) || 1;
    return h('div', { class: 'wsplit' },
      h('div', { class: 'wbar' }, ...vals.map((v, i) => h('i', { style: `width:${(100 * v) / tot}%;background:${OUT_COLORS[i] || '#888'}`, title: `${this.outName(i)} ${fmt(v)}${unit}` }))),
      h('div', { class: 'wlabels' }, ...vals.map((v, i) => h('span', { style: `color:${OUT_COLORS[i] || 'inherit'}` }, `${this.outName(i)} ${Math.round((100 * v) / tot)}% · ${fmt(v)}${unit}`))));
  }
}
