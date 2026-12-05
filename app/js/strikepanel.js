// The Strike panel: live strike-crossing and trend metrics for a recurring Up/Down window,
// updated on every Chainlink tick (js/rtds.js -> js/strike.js). The tracker takes each tick
// synchronously as it arrives; the numbers on screen are repainted once per animation frame
// (at most ~16 ms after the tick), and four times a second between ticks so the clocks run.

import { StrikeTracker, STRIKE_DEFAULTS, DEFINITIONS, STRIKE_RANK, strikeFromTicks } from './strike.js';
import { ChainlinkFeed } from './rtds.js';
import { parseSlug } from './recurring.js';
import { h, makeDraggable } from './ui.js';
import * as store from './storage.js';

const usd = (v, d = 2) => (v === null || v === undefined || !Number.isFinite(v) ? '—' : `$${v.toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d })}`);
const signed = (v, d = 2, unit = '') => (v === null || v === undefined || !Number.isFinite(v) ? '—' : `${v > 0 ? '+' : v < 0 ? '−' : ''}${Math.abs(v).toFixed(d)}${unit}`);
const pct = (v, d = 0) => (v === null || v === undefined || !Number.isFinite(v) ? '—' : `${(v * 100).toFixed(d)}%`);
const hms = (ms) => new Date(ms).toISOString().slice(11, 19);
const secs = (ms) => `${(ms / 1000).toFixed(ms < 10000 ? 1 : 0)} s`;
const arrow = (d) => (d > 0 ? '▲' : d < 0 ? '▼' : '•');
const cls = (d) => (d > 0 ? 'pos' : d < 0 ? 'neg' : '');
const LOOKBACKS = [[15, '15 s'], [30, '30 s'], [60, '60 s'], [120, '2 min'], [0, 'Whole window']];
const SRC_LABEL = { manual: 'typed in', polymarket: "Polymarket's price to beat", 'open-tick': 'Chainlink tick at the open', 'first-tick': 'first Chainlink tick after the open (approximate)' };

export class StrikePanel {
  constructor({ api, panel, button, WebSocketImpl, now = () => Date.now() }) {
    Object.assign(this, { api, panel, button, now });
    this.cfg = { ...STRIKE_DEFAULTS, ...(store.loadUI().strike || {}) };
    this.feed = new ChainlinkFeed({ WebSocketImpl, now, onTick: (t) => this.onTick(t), onStatus: (s) => { this.feedState = s.state; this.queue(); } });
    this.tracker = null; this.market = null; this.series = null; this.manual = null; this.ptbTimer = null; this.clock = null; this.queued = false; this.feedState = 'closed';
    this.tickCount = 0; this.cells = {};
    button.addEventListener('click', () => { this.panel.hidden = !this.panel.hidden; this.saveOpen(); this.place(); this.paint(); });
    this.build();
  }

  save() { const ui = store.loadUI(); ui.strike = this.cfg; store.saveUI(ui); }
  saveOpen() { this.cfg.open = !this.panel.hidden; this.save(); }

  // A market was opened. Only recurring Up/Down windows have a strike.
  open(market) {
    clearInterval(this.ptbTimer); clearInterval(this.clock);
    const s = parseSlug(market?.slug || '');
    this.market = market; this.series = s && s.ts !== null ? s : null;
    this.button.hidden = !this.series;
    if (!this.series) { this.panel.hidden = true; this.tracker = null; this.feed.close(); return; }
    const { coin, ts, sec } = this.series;
    this.manual = null;
    this.tracker = new StrikeTracker({ start: ts, end: ts + sec, bandBps: this.cfg.bandBps, lookbackSec: this.cfg.lookbackSec });
    if (market.priceToBeat) this.tracker.setStrike(market.priceToBeat, 'polymarket');
    for (const t of this.feed.ticks(`${coin}/usd`)) this.tracker.push(t.ts, t.price); // ticks already held for this window
    this.pickStrikeFromTicks();
    this.feed.subscribe(`${coin}/usd`);
    this.cells.title.textContent = `${coin.toUpperCase()} vs strike · ${hms(ts * 1000).slice(0, 5)}–${hms((ts + sec) * 1000).slice(0, 5)} UTC`;
    this.cells.manual.value = '';
    if (this.cfg.open !== false) { this.panel.hidden = false; this.place(); }
    this.fetchPtb();
    this.ptbTimer = setInterval(() => this.fetchPtb(), 3000);
    this.clock = setInterval(() => this.paint(), 250);
    this.paint();
  }

  async fetchPtb() {
    const tr = this.tracker, slug = this.market?.slug;
    if (!tr || STRIKE_RANK[tr.strikeSource] >= STRIKE_RANK.polymarket) { if (tr?.strikeSource === 'polymarket') clearInterval(this.ptbTimer); return; }
    if (this.now() < tr.startMs) return;
    try {
      const v = await this.api.priceToBeat(slug);
      if (this.tracker !== tr) return;
      this.ptbErr = null;
      if (v && !this.manual) { tr.setStrike(v, 'polymarket'); clearInterval(this.ptbTimer); this.queue(); }
    } catch (e) { this.ptbErr = e.message; this.queue(); }
  }

  pickStrikeFromTicks() {
    const tr = this.tracker;
    if (!tr || STRIKE_RANK[tr.strikeSource] >= STRIKE_RANK['open-tick']) return;
    const s = strikeFromTicks(tr.ticks, this.series.ts);
    if (s && STRIKE_RANK[s.source] > (STRIKE_RANK[tr.strikeSource] || 0)) { tr.setStrike(s.price, s.source); this.lateMs = s.lateMs || 0; }
  }

  onTick(t) {
    const tr = this.tracker;
    if (!tr) return;
    this.tickCount++;
    if (t.late) { tr.ticks = this.feed.ticks().filter((x) => x.ts >= tr.startMs && x.ts <= tr.endMs); tr.rebuild(); this.pickStrikeFromTicks(); }
    else if (tr.push(t.ts, t.price)) this.pickStrikeFromTicks();
    this.lastRecv = t.recv; this.lag = t.recv - t.ts;
    this.queue();
  }

  queue() {
    if (this.queued) return;
    this.queued = true;
    const raf = globalThis.requestAnimationFrame || ((f) => setTimeout(f, 16));
    raf(() => { this.queued = false; this.paint(); });
  }

  place() {
    if (this.panel.hidden || this.panel.style.left) return;
    const r = document.getElementById('chart-wrap')?.getBoundingClientRect();
    this.panel.style.top = `${(r?.top ?? 90) + 8}px`;
    this.panel.style.left = `${Math.max(8, (r?.right ?? window.innerWidth) - 392)}px`;
  }

  // ---------------- DOM, built once; paint() only sets text ----------------
  build() {
    const c = this.cells;
    const head = h('div', { class: 'fp-head' }, c.title = h('span', { class: 'sp-title' }, 'Strike'), h('span', { class: 'grow' }),
      h('button', { class: 'ibtn', title: 'Definitions of every number', html: '?', onclick: () => { c.defs.hidden = !c.defs.hidden; } }),
      h('button', { class: 'ibtn', title: 'Close', html: '✕', onclick: () => { this.panel.hidden = true; this.saveOpen(); } }));
    makeDraggable(this.panel, head);
    const big = h('div', { class: 'sp-big' },
      h('div', { title: DEFINITIONS.distance }, h('div', { class: 'sp-k' }, 'Strike distance'), c.dist = h('div', { class: 'sp-dist' }, '—'), c.distBps = h('div', { class: 'sp-sub' }, '')),
      h('div', {}, h('div', { class: 'sp-k' }, 'Price now'), c.price = h('div', { class: 'sp-v' }, '—'), h('div', { class: 'sp-k' }, 'Strike'), c.strike = h('div', { class: 'sp-v' }, '—'), c.src = h('div', { class: 'sp-sub' }, '')));
    const row = (key, label) => {
      const v = h('span', { class: 'sp-val' }, '—'), sub = h('span', { class: 'sp-sub' }, '');
      c[key] = v; c[key + 'Sub'] = sub;
      return h('div', { class: 'sp-row', title: DEFINITIONS[key] }, h('span', { class: 'sp-lbl' }, label, h('i', { class: 'sp-i' }, 'i')), h('span', { class: 'sp-cell' }, v, sub));
    };
    const winRows = h('div', { class: 'sp-grp' }, h('div', { class: 'cat-h' }, 'Since the window opened'),
      row('crossings', 'Strike-price crossings'), row('thresholds', 'Threshold crossings'), row('frequency', 'Crossing frequency'), row('zcr', 'Zero-crossing rate'),
      row('timeSide', 'Time above / below'), row('lastCross', 'Last crossing'));
    c.lbHead = h('div', { class: 'cat-h' }, 'Trend, last 60 s');
    const trendRows = h('div', { class: 'sp-grp' }, c.lbHead,
      row('persistence', 'Directional persistence'), row('efficiency', 'Directional efficiency ratio'), row('velocity', 'Directional velocity'),
      row('bias', 'Directional bias'), row('strength', 'Trend strength'));
    c.band = h('input', { type: 'number', min: 0, max: 500, step: 0.5, value: this.cfg.bandBps, title: 'Threshold band around the strike, in bp' });
    c.band.addEventListener('change', () => { const v = parseFloat(c.band.value); if (v >= 0) { this.cfg.bandBps = v; this.save(); this.tracker?.setBand(v); this.paint(); } });
    c.lb = h('select', { title: 'Lookback for the trend metrics' }, ...LOOKBACKS.map(([v, l]) => h('option', { value: v, selected: v === this.cfg.lookbackSec }, l)));
    c.lb.addEventListener('change', () => { this.cfg.lookbackSec = +c.lb.value; this.save(); this.tracker?.setLookback(this.cfg.lookbackSec); this.paint(); });
    c.manual = h('input', { type: 'number', step: 0.01, placeholder: 'auto', title: 'Type a strike to override the automatic one; empty = automatic' });
    c.manual.addEventListener('change', () => this.setManual(parseFloat(c.manual.value)));
    const set = h('div', { class: 'wset' }, h('label', {}, 'Band ± ', c.band, ' bp'), h('label', {}, 'Trend lookback ', c.lb), h('label', {}, 'Strike ', c.manual));
    c.feed = h('div', { class: 'sp-feed' }, '');
    c.defs = h('div', { class: 'sp-defs', hidden: true }, ...Object.entries(DEFINITIONS).map(([, d]) => { const [name, ...rest] = d.split(': '); return h('p', {}, h('b', {}, name), ': ', rest.join(': ')); }),
      h('p', {}, h('b', {}, 'Data'), ": every number is computed from Chainlink's price ticks (Polymarket's live-data socket, the feed these windows settle on), one tick at a time as each arrives. Feed lag = when the tick reached this page minus the tick's own Chainlink timestamp."));
    this.panel.replaceChildren(head, h('div', { class: 'fp-body strike-body' }, big, set, winRows, trendRows, c.defs), c.feed);
  }

  setManual(v) {
    const tr = this.tracker;
    if (!tr) return;
    if (Number.isFinite(v) && v > 0) { this.manual = v; tr.setStrike(v, 'manual'); }
    else {
      this.manual = null; tr.strike = null; tr.strikeSource = null; tr.rebuild();
      if (this.market.priceToBeat) tr.setStrike(this.market.priceToBeat, 'polymarket');
      this.pickStrikeFromTicks(); clearInterval(this.ptbTimer); this.fetchPtb(); this.ptbTimer = setInterval(() => this.fetchPtb(), 3000);
    }
    this.paint();
  }

  paint() {
    const c = this.cells, tr = this.tracker;
    if (!tr) { this.paintButton(); return; }
    const now = this.now(), m = tr.metrics(now);
    this.paintButton(m);
    if (this.panel.hidden) return;
    c.lbHead.textContent = m.lookbackSec ? `Trend, last ${LOOKBACKS.find((x) => x[0] === m.lookbackSec)?.[1] || m.lookbackSec + ' s'}` : 'Trend, whole window';
    c.price.textContent = usd(m.price);
    c.strike.textContent = usd(m.strike);
    c.src.textContent = m.strike ? `${SRC_LABEL[m.strikeSource] || m.strikeSource}${m.strikeSource === 'first-tick' && this.lateMs ? `, ${secs(this.lateMs)} late` : ''}` : now < tr.startMs ? `window opens ${hms(tr.startMs)} UTC` : this.ptbErr ? `waiting for the price to beat (${this.ptbErr.slice(0, 60)})` : 'waiting for the first Chainlink tick of the window';
    const d = m.distance;
    c.dist.textContent = d === undefined ? '—' : `${arrow(d)} ${signed(d, 2, '')}`.replace(/([+−])/, '$1$');
    c.dist.className = `sp-dist ${cls(d)}`;
    c.distBps.textContent = d === undefined ? '' : `${signed(m.distanceBps, 1, ' bp')} · ${d > 0 ? 'Up' : d < 0 ? 'Down' : 'even'} winning now`;
    const has = m.strike && m.price !== null;
    c.crossings.textContent = has ? m.crossings : '—';
    c.crossingsSub.textContent = has ? `${m.ticks} ticks` : '';
    c.thresholds.textContent = has ? m.thresholdCrossings : '—';
    c.thresholdsSub.textContent = has ? `±${m.bandBps} bp: upper ${m.lineCross[0]} at ${usd(m.lines[0])}, lower ${m.lineCross[1]} at ${usd(m.lines[1])}` : '';
    c.frequency.textContent = has && m.frequency !== null ? `${m.frequency.toFixed(2)} / min` : '—';
    c.frequencySub.textContent = has ? `over ${secs(m.elapsedMs)}` : '';
    c.zcr.textContent = has && m.zcr !== null ? pct(m.zcr, 1) : '—';
    c.zcrSub.textContent = has && m.zcr !== null ? `${m.crossings} of ${m.ticks - 1} steps` : '';
    if (has) {
      const tot = m.time.above + m.time.below + m.time.at || 1;
      c.timeSide.innerHTML = `<span class="pos">${secs(m.time.above)}</span> / <span class="neg">${secs(m.time.below)}</span>`;
      c.timeSideSub.textContent = `${pct(m.time.above / tot)} above · ${pct(m.time.below / tot)} below${m.time.at ? ` · ${secs(m.time.at)} at` : ''}`;
    } else { c.timeSide.textContent = '—'; c.timeSideSub.textContent = ''; }
    if (has && m.lastCross) {
      c.lastCross.textContent = `${hms(m.lastCross.ts)} UTC`;
      c.lastCross.className = `sp-val ${cls(m.lastCross.dir)}`;
      c.lastCrossSub.textContent = `${m.lastCross.dir > 0 ? 'up through' : 'down through'} · ${secs(Math.max(0, Math.min(now, tr.endMs) - m.lastCross.ts))} ago`;
    } else { c.lastCross.textContent = has ? 'none yet' : '—'; c.lastCross.className = 'sp-val'; c.lastCrossSub.textContent = ''; }
    c.persistence.textContent = pct(m.persistence);
    c.persistenceSub.textContent = m.run ? `run: ${m.run} ${m.runDir > 0 ? 'up' : 'down'} in a row` : '';
    c.efficiency.textContent = m.efficiency === undefined || m.efficiency === null ? '—' : m.efficiency.toFixed(2);
    c.efficiencySub.textContent = m.net !== undefined ? `net ${signed(m.net, 2)} $ over ${m.trendTicks} ticks` : '';
    c.velocity.textContent = m.velocity === undefined ? '—' : `${signed(m.velocity, 3)} $/s`;
    c.velocity.className = `sp-val ${cls(m.velocity)}`;
    c.velocitySub.textContent = m.velocityBpsMin === undefined ? '' : `${signed(m.velocityBpsMin, 2, ' bp/min')}`;
    c.bias.textContent = m.bias === undefined || m.bias === null ? '—' : signed(m.bias * 100, 0, '%');
    c.bias.className = `sp-val ${cls(m.bias)}`;
    c.biasSub.textContent = m.bias === undefined || m.bias === null ? '' : m.bias > 0 ? 'more up-ticks' : m.bias < 0 ? 'more down-ticks' : 'balanced';
    c.strength.textContent = m.strength === undefined ? '—' : m.strength.toFixed(2);
    c.strength.className = `sp-val ${cls(m.strengthDir)}`;
    c.strengthSub.textContent = m.strength === undefined ? '' : `${m.strength > 0.5 ? 'strong' : m.strength >= 0.2 ? 'moderate' : 'weak'}${m.strengthDir ? (m.strengthDir > 0 ? ' up' : ' down') : ''}`;
    const age = this.lastRecv ? now - this.lastRecv : null;
    c.feed.textContent = `Chainlink ${this.feedState === 'open' ? 'live' : this.feedState}${age !== null ? ` · last tick ${secs(age)} ago · feed lag ${Math.round(this.lag)} ms` : ' · no tick yet'}${m.ended ? ' · window ended, numbers frozen at the close' : ''}`;
    c.feed.className = `sp-feed ${this.feedState === 'open' && age !== null && age < 5000 ? 'ok' : 'stale'}`;
  }

  paintButton(m) {
    const b = this.button.querySelector('b');
    if (!b) return;
    if (!m || m.distance === undefined) { b.textContent = '…'; b.className = ''; return; }
    b.textContent = `${signed(m.distanceBps, 1)} bp · ${m.crossings}×`;
    b.className = cls(m.distance);
  }
}
