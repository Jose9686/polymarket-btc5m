// Wires the page together: market picker -> MarketSession (data) -> indicators -> ChartView,
// plus the live WebSocket, the menu, settings, legends, targets and saved layout.

import { PolymarketAPI } from './api.js';
import { MarketSession } from './store.js';
import { LiveFeed } from './ws.js';
import { TIMEFRAMES, tfById } from './candles.js';
import { IndicatorInstance } from './indicators/engine.js';
import { ChartView, fmtCents, fmtQuote } from './chart.js';
import { IndicatorMenu, SettingsDialog, Legends, toast, h, makeDraggable } from './ui.js';
import { TargetWatcher, makeTarget, TARGET_SOURCES } from './targets.js';
import * as store from './storage.js';
import { parseSlug, slugFor, coinName } from './recurring.js';
import { WhalePanel } from './whalepanel.js';
import { StrikePanel } from './strikepanel.js';

const $ = (id) => document.getElementById(id);
const qs = new URLSearchParams(location.search);
const api = new PolymarketAPI({ proxy: qs.get('proxy') !== '0' && location.protocol.startsWith('http') });

const layout = store.loadLayout();
const S = { market: null, oi: 0, tf: tfById(qs.get('tf') || layout.tf), chartType: layout.chartType, insts: [], session: null, renderedLen: 0, targets: [], pickArmed: false };
for (const saved of layout.indicators) { try { S.insts.push(new IndicatorInstance(saved.id, saved)); } catch (e) { console.warn(e.message); } }

// ---------------- chart, legends, menu, settings ----------------
let crossIdx = null, legendQueued = false;
const queueLegend = () => { if (legendQueued) return; legendQueued = true; requestAnimationFrame(() => { legendQueued = false; legends.update(crossIdx); }); };
const view = new ChartView($('chart'), {
  onCrosshair: (i) => { crossIdx = i; queueLegend(); },
  onClickPrice: (price) => { if (S.pickArmed && Number.isFinite(price)) { S.pickArmed = false; $('target-click').classList.remove('armed'); addTarget(Math.round(price * 1000) / 1000); } },
});
view.setMode(S.tf.sec === 0, S.chartType);

const indCb = {
  getActive: () => S.insts,
  onAdd: (id) => addIndicator(id),
  onToggle: (uid) => { const i = find(uid); i.visible = !i.visible; view.restyle(i); structureChanged(); },
  onSettings: (uid) => settings.open(find(uid)),
  onRemove: (uid) => { view.removeIndicator(uid); S.insts = S.insts.filter((i) => i.uid !== uid); structureChanged(); },
  onCollapse: (uid) => { view.savePaneHeights(); const i = find(uid); i.collapsed = !i.collapsed; view.restyle(i); structureChanged(); },
};
const find = (uid) => S.insts.find((i) => i.uid === uid);
const legends = new Legends($('legends'), view, indCb);
const menu = new IndicatorMenu($('ind-menu'), indCb);
const settings = new SettingsDialog($('settings'), $('settings-box'), {
  onChange: (inst, recompute) => { if (recompute && S.session) inst.computeAll(S.session.bars, S.session.ctx); view.restyle(inst); legends.build(S.insts, mainInfo()); menu.render(); },
  onCommit: () => structureChanged(),
});

function addIndicator(id) {
  const inst = new IndicatorInstance(id);
  S.insts.push(inst);
  if (S.session) inst.computeAll(S.session.bars, S.session.ctx);
  view.addIndicator(inst);
  structureChanged();
  return inst;
}
for (const inst of S.insts) view.addIndicator(inst);

function structureChanged() {
  legends.build(S.insts, mainInfo());
  menu.render();
  saveLayout();
}
function saveLayout() {
  view.savePaneHeights();
  store.saveLayout({ tf: S.tf.id, chartType: S.chartType, indicators: S.insts.map((i) => i.serialize()) });
}
setInterval(() => { const before = legends.geom; legends.layout(); if (legends.geom !== before) saveLayout(); }, 250);
window.addEventListener('beforeunload', saveLayout);

function mainInfo() {
  if (!S.market) return { title: '' };
  return { title: `${S.market.outcomes[S.oi] || 'Outcome ' + (S.oi + 1)} · ${S.tf.label}` };
}

// ---------------- whales ----------------
const whales = new WhalePanel({ api, view, panel: $('whales-panel'), button: $('whales-btn'), toast, beep: (f) => beep(f) });

// ---------------- strike metrics (Up/Down windows) ----------------
const strike = new StrikePanel({ api, panel: $('strike-panel'), button: $('strike-btn') });

// ---------------- toolbar ----------------
for (const tf of TIMEFRAMES) $('timeframes').append(h('button', { 'data-tf': tf.id, title: tf.sec ? `${tf.label} bars` : 'One bar per real trade', onclick: () => setTimeframe(tf.id) }, tf.label));
for (const [id, label] of [['candles', 'Candles'], ['line', 'Line']]) $('charttype').append(h('button', { 'data-ct': id, onclick: () => setChartType(id) }, label));
for (const s of TARGET_SOURCES) $('target-source').append(h('option', { value: s.id }, s.label));
const markButtons = () => {
  for (const b of $('timeframes').children) b.classList.toggle('on', b.dataset.tf === S.tf.id);
  for (const b of $('charttype').children) { b.classList.toggle('on', b.dataset.ct === S.chartType); b.disabled = S.tf.sec === 0; }
};
markButtons();

function setTimeframe(id) {
  if (id === S.tf.id) return;
  S.tf = tfById(id); markButtons();
  view.setMode(S.tf.sec === 0, S.chartType);
  saveLayout();
  if (S.market) openMarket(S.market, S.oi);
}
function setChartType(id) {
  S.chartType = id; markButtons();
  view.setMode(S.tf.sec === 0, id); view.setBars(view.bars, { keepView: true });
  view.clearTargets(); for (const t of S.targets) view.setTarget(t);
  saveLayout();
}

$('btn-indicators').addEventListener('click', (e) => menu.toggle(e.currentTarget));
document.addEventListener('keydown', (e) => {
  if (e.key === '/' && !e.target.closest('input,select,textarea')) { e.preventDefault(); menu.open($('btn-indicators'), 'library'); }
  if (e.key === 'Escape' && !$('ind-menu').hidden && $('settings').hidden) menu.close();
});

// ---------------- market picker ----------------
const q = $('market-q'), results = $('market-results');
let searchSeq = 0, searchTimer = null, shown = [];
function showResults(list, hint) {
  shown = list; results.replaceChildren(); results.hidden = false;
  if (hint) results.append(h('div', { class: 'hint' }, hint));
  for (const m of list) {
    results.append(h('div', { class: 'row', onclick: () => { results.hidden = true; q.value = m.question; openMarket(m, 0); } },
      h('img', { src: m.image || '', alt: '' }),
      h('div', { class: 'q' }, h('div', {}, m.live ? h('span', { class: `badge ${m.live}` }, LIVE_LABEL[m.live]) : '', m.question), h('div', { class: 'muted' }, m.live ? liveSub(m) : `${m.outcomes.join(' / ')} · $${Math.round(m.volume).toLocaleString()} volume${m.endTs ? ` · ${m.closed ? 'closed' : 'ends'} ` + new Date(m.endTs * 1000).toISOString().slice(0, 10) : ''}`)),
      h('span', { class: 'px' }, m.prices.length ? fmtQuote(m.prices[0]) : '')));
  }
}
const LIVE_LABEL = { live: 'LIVE', next: 'NEXT', ended: 'JUST ENDED' };
const hhmm = (t) => new Date(t * 1000).toISOString().slice(11, 16);
function liveSub(m) {
  const s = parseSlug(m.slug), start = s ? s.ts : m.startTs;
  const when = m.live === 'next' ? `opens ${hhmm(start)} UTC` : m.live === 'live' ? `ends ${hhmm(m.endTs)} UTC` : `ended ${hhmm(m.endTs)} UTC`;
  return `${m.outcomes.join(' / ')} · ${when} · rolls to the next window by itself`;
}
async function runSearch(text, openIfOne) {
  const my = ++searchSeq;
  try {
    let list;
    if (text.trim()) list = await api.resolve(text);
    else {
      // Empty box: the live Bitcoin 5-minute window as a shortcut, then the most traded markets.
      const [live, top] = await Promise.all([api.upDownWindows([{ coin: 'btc', iv: '5m' }]).catch(() => []), api.trending()]);
      list = [...live.filter((m) => m.live === 'live'), ...top];
    }
    if (my !== searchSeq) return;
    // Enter opens the first row when it is a live window ("btc 5 min" + Enter = the live market).
    if (openIfOne && (list.length === 1 || list[0]?.live === 'live')) { results.hidden = true; q.value = list[0].question; openMarket(list[0], 0); return; }
    showResults(list, list.length ? (text.trim() ? null : 'Most traded in the last 24 h') : 'No open markets match.');
  } catch (e) { if (my === searchSeq) showResults([], `Polymarket search failed: ${e.message}`); }
}
q.addEventListener('focus', () => { if (!q.value.trim()) runSearch(''); else if (shown.length) results.hidden = false; });
q.addEventListener('input', () => { clearTimeout(searchTimer); searchTimer = setTimeout(() => runSearch(q.value), 300); });
q.addEventListener('keydown', (e) => { if (e.key === 'Enter') { clearTimeout(searchTimer); runSearch(q.value, true); } if (e.key === 'Escape') results.hidden = true; });
document.addEventListener('pointerdown', (e) => { if (!e.target.closest('.market-pick')) results.hidden = true; });

// ---------------- live feed ----------------
const feed = new LiveFeed({
  onEvents: (evs) => S.session?.applyLive(evs),
  onStatus: (s) => {
    const el = $('live-state');
    el.className = `live ${s.state}`;
    el.lastChild.textContent = s.state === 'open' ? 'live' : s.state === 'reconnecting' ? `reconnecting in ${Math.ceil(s.inMs / 1000)}s` : s.state;
    if (s.state === 'open' && s.reconnect) S.session?.refreshRecent();
  },
});

// ---------------- opening a market ----------------
// A recurring Up/Down window (btc-updown-5m-<start>) lasts 5 or 15 minutes. While one is open
// the chart follows the series: when the window ends it opens the next one on the same outcome.
let rollTimer = null;
function scheduleRoll(m) {
  clearTimeout(rollTimer); rollTimer = null;
  const s = parseSlug(m.slug);
  if (!s || s.ts === null) return;
  const end = s.ts + s.sec, wait = end * 1000 - Date.now();
  if (wait < -s.sec * 1000) return; // an old window opened on purpose stays put
  rollTimer = setTimeout(async () => {
    const oi = S.oi;
    $('status').textContent = `Window ended; opening the ${hhmm(end)} UTC window…`;
    const next = await api.nextWindow(m);
    if (S.market !== m) return; // the user moved on meanwhile
    if (next) { q.value = next.question; openMarket(next, oi); toast(`Rolled to ${next.question}`, 'info', 3000); }
    else $('status').textContent = `The ${coinName(s.coin)} ${s.iv} window after ${hhmm(end)} UTC is not listed on Polymarket yet. Search "${s.coin} ${s.iv}" to retry.`;
  }, Math.max(1000, wait + 1500));
}

function openMarket(m, oi) {
  S.session?.dispose();
  scheduleRoll(m);
  S.market = m; S.oi = oi; S.renderedLen = 0; crossIdx = null;
  for (const inst of S.insts) inst.reset();
  view.clearTargets(); view.setHitMarkers([]);
  view.setBars([], { keepView: false });
  $('empty').hidden = false; $('empty').textContent = 'Loading Polymarket data…';
  $('m-title').textContent = m.question;
  $('m-icon').src = m.image || '';
  $('m-sub').textContent = `${m.outcomes.join(' / ')}${m.endTs ? ` · resolves ${new Date(m.endTs * 1000).toUTCString().slice(5, 22)} UTC` : ''}${m.closed ? ' · closed' : ''}`;
  document.title = `${m.outcomes[oi] || ''} ${fmtQuote(m.prices[oi])} · ${m.question}`;
  $('outcomes').replaceChildren(...m.outcomes.map((o, i) => h('button', { class: i === oi ? 'on' : '', title: `Chart the ${o} token`, onclick: () => i !== S.oi && openMarket(m, i) }, `${o} ${m.prices[i] !== undefined ? fmtQuote(m.prices[i]) : ''}`)));
  // For a recurring window, remember the series ('btc-updown-5m'), so a reload opens the live window.
  const series = parseSlug(m.slug), ref = series ? slugFor(series.coin, series.iv) : m.slug;
  store.saveMarketRef({ slug: ref, conditionId: series ? null : m.conditionId, oi });
  const u = new URL(location.href); u.searchParams.set('market', ref || m.conditionId); u.searchParams.set('outcome', oi); u.searchParams.set('tf', S.tf.id); history.replaceState(null, '', u);

  const s = new MarketSession({ api, market: m, outcomeIndex: oi, tf: S.tf });
  S.session = s;
  S.targets = store.loadTargets(s.token);
  for (const t of S.targets) view.setTarget(t);
  watcher.setTargets(S.targets); watcher.resetStreams();
  renderTargets();

  let tailQueued = false, appended = false;
  // Nothing to draw yet: one plain sentence over the chart instead of a warning in every pane.
  const showEmpty = () => { const msg = s.emptyMessage(); $('empty').hidden = !msg; if (msg) $('empty').textContent = msg; };
  s.on('reset', ({ bars }) => {
    showEmpty();
    const ctx = s.ctx;
    for (const inst of S.insts) inst.computeAll(bars, ctx);
    view.setBars(bars, { keepView: S.renderedLen > 0 });
    S.renderedLen = bars.length;
    legends.build(S.insts, mainInfo());
    markHits();
    whales.markers();
  });
  s.on('tail', ({ kind }) => {
    if (kind === 'append') appended = true;
    if (tailQueued) return;
    tailQueued = true;
    // Bars change on every tick; drawing is batched to one update per animation frame.
    requestAnimationFrame(() => {
      tailQueued = false;
      if (s !== S.session) return;
      const bars = s.bars, ctx = s.ctx, grew = bars.length - S.renderedLen;
      for (const inst of S.insts) inst.updateTail(bars, ctx);
      if (grew > 1 || grew < 0) view.setBars(bars, { keepView: true });
      else view.updateTail(appended && grew === 1);
      if (grew > 0) whales.markers(); // a whale trade in the new bar moves onto it
      if (grew > 0 && S.renderedLen === 0) showEmpty();
      appended = false; S.renderedLen = bars.length;
      queueLegend();
    });
  });
  s.on('tick', (t) => watcher.tick(t.source, t.price, t.ts)); // synchronous: every tick is checked
  s.on('status', ({ text }) => { $('status').textContent = text; });
  // Outcome buttons follow the live book (Gamma's price is only a snapshot from when the market opened).
  s.on('quote', ({ oi: i, price }) => {
    const b = $('outcomes').children[i];
    if (b && price !== null && Number.isFinite(price)) b.textContent = `${m.outcomes[i]} ${fmtQuote(price)}`;
    if (i === S.oi && Number.isFinite(price)) document.title = `${m.outcomes[i] || ''} ${fmtQuote(price)} · ${m.question}`;
  });
  s.on('trade', (t) => whales.onLiveTrade(t));
  whales.open(m, s);
  strike.open(m);
  feed.subscribe(m.tokens.map(String));
  s.load();
  legends.build(S.insts, mainInfo());
}

// ---------------- targets (checked on every tick) ----------------
const watcher = new TargetWatcher((t, hit) => {
  const when = new Date(hit.ts).toISOString().slice(11, 23);
  const src = TARGET_SOURCES.find((x) => x.id === t.source).label.toLowerCase();
  toast(`🎯 Target ${fmtCents(t.price)} hit: ${src} ${fmtCents(hit.price)} at ${when} UTC`);
  beep();
  try { if (Notification.permission === 'granted') new Notification('Polymarket target hit', { body: `${S.market?.question}\n${src} ${fmtCents(hit.price)} (target ${fmtCents(t.price)})` }); } catch {}
  view.setTarget(t);
  store.saveTargets(S.session.token, S.targets);
  renderTargets(); markHits();
});
function markHits() { view.setHitMarkers(S.targets.flatMap((t) => t.hits.map((x) => ({ ts: Math.floor(x.ts / 1000), text: '🎯' })))); }
let audio;
function beep(freq = 880) {
  try {
    audio ||= new AudioContext();
    const o = audio.createOscillator(), g = audio.createGain();
    o.frequency.value = freq; g.gain.setValueAtTime(0.15, audio.currentTime); g.gain.exponentialRampToValueAtTime(0.001, audio.currentTime + 0.35);
    o.connect(g).connect(audio.destination); o.start(); o.stop(audio.currentTime + 0.35);
  } catch {}
}
function addTarget(price) {
  if (!S.session) return toast('Open a market first.', 'info', 3000);
  if (!(price > 0 && price < 1)) return toast('A target is a price between 0¢ and 100¢.', 'info', 4000);
  const t = makeTarget(price, { source: $('target-source').value, mode: $('target-mode').value });
  S.targets.push(t);
  watcher.setTargets(S.targets);
  view.setTarget(t);
  store.saveTargets(S.session.token, S.targets);
  renderTargets();
  try { if (Notification.permission === 'default') Notification.requestPermission(); } catch {}
  toast(`Target ${fmtCents(price)} set on ${TARGET_SOURCES.find((x) => x.id === t.source).label.toLowerCase()}, checked on every tick.`, 'info', 3500);
}
$('target-add').addEventListener('click', () => { const v = parseFloat($('target-price').value); if (Number.isFinite(v)) addTarget(Math.round(v * 10) / 1000); });
$('target-price').addEventListener('keydown', (e) => { if (e.key === 'Enter') $('target-add').click(); });
$('target-click').addEventListener('click', () => { S.pickArmed = !S.pickArmed; $('target-click').classList.toggle('armed', S.pickArmed); if (S.pickArmed) toast('Click the price chart where the target should go.', 'info', 3000); });
const tp = $('targets-panel');
$('target-list-btn').addEventListener('click', (e) => {
  tp.hidden = !tp.hidden;
  if (!tp.hidden && !tp.style.left) { const r = e.currentTarget.getBoundingClientRect(); tp.style.left = `${Math.min(window.innerWidth - 372, r.left)}px`; tp.style.top = `${r.bottom + 6}px`; }
  renderTargets();
});
function renderTargets() {
  $('target-count').textContent = S.targets.length;
  if (tp.hidden) return;
  const head = h('div', { class: 'fp-head' }, h('span', {}, 'Targets'), h('span', { class: 'grow' }), h('button', { class: 'ibtn', title: 'Close', onclick: () => { tp.hidden = true; }, html: '✕' }));
  makeDraggable(tp, head);
  const body = h('div', { class: 'fp-body' });
  if (!S.targets.length) body.append(h('div', { class: 'fp-empty' }, 'No targets. Type a price in ¢ in the toolbar, or press Pick and click the chart. Each one is checked against every live tick.'));
  for (const t of S.targets) {
    const src = TARGET_SOURCES.find((x) => x.id === t.source).label;
    const rearm = h('input', { type: 'checkbox', checked: t.rearm, title: 'Fire again on every crossing' });
    rearm.addEventListener('change', () => { t.rearm = rearm.checked; if (rearm.checked) t.fired = false; view.setTarget(t); store.saveTargets(S.session.token, S.targets); });
    body.append(h('div', { class: 'trow' },
      h('div', {}, h('b', {}, fmtCents(t.price)), ' ', h('span', { class: 'meta' }, `${src} ${t.mode === 'cross' ? 'crosses' : t.mode === 'above' ? 'at or above' : 'at or below'}`),
        ...t.hits.slice(-5).reverse().map((x) => h('div', { class: 'hit' }, `hit ${new Date(x.ts).toISOString().replace('T', ' ').slice(0, 23)} UTC at ${fmtCents(x.price)}${x.prev !== null ? ` (prev tick ${fmtCents(x.prev)})` : ''}`))),
      h('div', {}, h('label', { class: 'meta' }, rearm, ' repeat '),
        h('button', { class: 'ibtn', title: 'Remove target', html: '✕', onclick: () => { S.targets = S.targets.filter((x) => x !== t); view.removeTarget(t.id); watcher.setTargets(S.targets); store.saveTargets(S.session.token, S.targets); renderTargets(); markHits(); } }))));
  }
  tp.replaceChildren(head, body);
}

// ---------------- start ----------------
(async function start() {
  const want = qs.get('market'), saved = store.loadMarketRef();
  const ref = want || saved?.slug || saved?.conditionId;
  const oi = +(qs.get('outcome') ?? saved?.oi ?? 0) || 0;
  legends.build(S.insts, mainInfo());
  if (!ref) { q.focus(); return; }
  try {
    const list = await api.resolve(ref);
    if (list.length) { q.value = list[0].question; openMarket(list[0], Math.min(oi, list[0].tokens.length - 1)); }
    else { $('status').textContent = `No Polymarket market found for "${ref}".`; q.focus(); }
  } catch (e) { $('status').textContent = `Could not reach Polymarket: ${e.message}`; }
})();

// For tests and the console.
window.polychart = { S, view, api, feed, addIndicator, openMarket, setTimeframe, watcher, legends, runSearch, whales, strike };
