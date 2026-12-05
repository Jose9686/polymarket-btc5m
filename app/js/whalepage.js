// whales.html: the whale trades of the live Up/Down window and the last few windows, explained in plain words.
// Information only: no orders, no settings, nothing Auto reads. Logic in js/whalewindow.js.
import { PolymarketAPI } from './api.js';
import { windowStart, slugFor, COINS } from './recurring.js';
import { whaleTrades, whaleTotals, runningTotals, winnerOf, tokenSides, fmtK, flowRate, rateBuckets } from './whalewindow.js';

const qs = new URLSearchParams(location.search);
const coin = COINS[qs.get('coin')] ? qs.get('coin') : 'btc';
const IV = qs.get('iv') === '15m' ? '15m' : '5m', SEC = IV === '15m' ? 900 : 300;
const PAST_N = 12;
const NAMES = { btc: 'Bitcoin', eth: 'Ethereum', sol: 'Solana', xrp: 'XRP' };
const api = new PolymarketAPI({ proxy: true });
const $ = (id) => document.getElementById(id);
const now = () => Date.now() / 1000;
const hms = (t) => new Date(t * 1000).toISOString().slice(11, 19);
const hm = (t) => new Date(t * 1000).toISOString().slice(11, 16);
const mmss = (s) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, '0')}`;
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const sideCls = (s) => (s === 'Up' ? 'up' : 'down');

const S = { start: null, market: null, trades: [], all: [], err: null, top: new Map(), past: new Map(), polling: false };

$('title').textContent = `${NAMES[coin] || coin.toUpperCase()} ${IV} whale trades`;
$('back').href = `btc.html${location.search}`;
document.title = `Whales · ${NAMES[coin] || coin.toUpperCase()} ${IV}`;

// All trades of a market since `since`, newest page fresh (ttl 0) so the live window keeps up.
async function tradesSince(conditionId, since, { fresh = true } = {}) {
  const all = []; let cursor = null;
  for (let page = 0; page < 20; page++) {
    const r = await api.tradesPage(conditionId, { limit: 500, cursor, ttl: page === 0 && fresh ? 0 : 300 });
    all.push(...r.rows);
    if (!r.next || !r.rows.length || r.rows[r.rows.length - 1].t < since) break;
    cursor = r.next;
  }
  return all;
}

async function findMarkets(starts) {
  const slugs = starts.map((t) => slugFor(coin, IV, t));
  const rows = await api.json('gamma', `/markets?${slugs.map((s) => `slug=${s}`).join('&')}`, { ttl: 20 });
  const by = new Map((Array.isArray(rows) ? rows : []).map((m) => [m.slug, PolymarketAPI.normalizeMarket(m)]));
  return starts.map((t) => by.get(slugFor(coin, IV, t)) || null);
}

async function pollLive() {
  if (S.polling) return; S.polling = true;
  try {
    const start = windowStart(Math.floor(now()), SEC);
    if (start !== S.start) { S.start = start; S.market = null; S.trades = []; S.all = []; loadPast(); }
    if (!S.market) [S.market] = await findMarkets([start]);
    if (!S.market) { S.err = 'Polymarket has not listed this window yet. Trying again…'; return; }
    const rows = await tradesSince(S.market.conditionId, start);
    if (S.start === start) { const o = { tokens: tokenSides(S.market), start, end: start + SEC }; S.trades = whaleTrades(rows, o); S.all = whaleTrades(rows, { ...o, minUsd: 0 }); S.err = null; }
  } catch (e) { S.err = `Could not load trades: ${e.message}`; }
  finally { S.polling = false; render(); }
}

async function loadTop() {
  try {
    const r = await fetch('/api/wallets', { cache: 'no-store' });
    if (!r.ok) return;
    const st = await r.json();
    S.top = new Map((st.top || []).map((d, i) => [String(d.wallet || '').toLowerCase(), i + 1]));
  } catch { /* the stars are optional */ }
}

let pastSeq = 0;
async function loadPast() {
  const seq = ++pastSeq, cur = S.start;
  const starts = Array.from({ length: PAST_N }, (_, i) => cur - SEC * (i + 1));
  let markets;
  try { markets = await findMarkets(starts); } catch (e) { $('past').innerHTML = `<tr><td colspan="6" class="err">Could not load recent windows: ${esc(e.message)}</td></tr>`; return; }
  for (let i = 0; i < starts.length && seq === pastSeq; i++) {
    const t = starts[i], m = markets[i], key = slugFor(coin, IV, t), had = S.past.get(key);
    if (had && had.winner) continue; // settled windows never change
    if (!m) { S.past.set(key, { start: t, missing: true }); continue; }
    try {
      const rows = await tradesSince(m.conditionId, t, { fresh: false });
      const tr = whaleTrades(rows, { tokens: tokenSides(m), start: t, end: t + SEC });
      S.past.set(key, { start: t, tot: whaleTotals(tr, t + SEC), winner: winnerOf(m) });
    } catch (e) { S.past.set(key, { start: t, err: e.message }); }
    renderPast(starts);
  }
  renderPast(starts);
}

function renderPast(starts) {
  const out = []; let leaned = 0, right = 0;
  for (const t of starts) {
    const p = S.past.get(slugFor(coin, IV, t));
    const w = `${hm(t)}–${hm(t + SEC)}`;
    if (!p) { out.push(`<tr><td>${w}</td><td colspan="5" class="muted">loading…</td></tr>`); continue; }
    if (p.missing || p.err) { out.push(`<tr><td>${w}</td><td colspan="5" class="muted">${p.err ? esc(p.err) : 'no market found'}</td></tr>`); continue; }
    const { tot, winner } = p;
    const lean = tot.lean ? `<span class="pill ${sideCls(tot.lean)}">${tot.lean}</span>` : '<span class="muted">no whales</span>';
    let res = '<span class="muted">not settled yet</span>';
    if (winner) {
      res = `<span class="${sideCls(winner)}">${winner} won</span>`;
      if (tot.lean) { leaned++; if (tot.lean === winner) right++; res += tot.lean === winner ? ' · whales right' : ' · whales wrong'; }
    }
    out.push(`<tr><td>${w}</td><td class="r up">${fmtK(tot.up)}</td><td class="r down">${fmtK(tot.down)}</td><td class="r">${tot.n}</td><td>${lean}</td><td>${res}</td></tr>`);
  }
  $('past').innerHTML = out.join('');
  $('pastsum').textContent = leaned
    ? `In these ${leaned} settled windows the side whales put more money on won ${right} times. That is a tiny sample: on 1,203 windows the winning rate matched the price whales paid, so it did not make money.`
    : '';
}

function renderChart() {
  const svg = $('totchart'), W = 600, H = 220, L = 44, R = 8, T = 10, B = 22;
  const pts = runningTotals(S.trades, S.start ?? 0);
  const top = Math.max(500, ...pts.map((p) => Math.max(p.up, p.down))) * 1.1;
  const x = (t) => L + ((t - S.start) / SEC) * (W - L - R), y = (v) => T + (1 - v / top) * (H - T - B);
  const tEnd = Math.min(S.start + SEC, Math.floor(now()));
  const step = (k) => { let d = `M${x(S.start)},${y(0)}`; let v = 0; for (const p of pts) { d += ` H${x(p.t)} V${y(p[k])}`; v = p[k]; } return `${d} H${x(Math.max(tEnd, pts[pts.length - 1].t))} V${y(v)}`; };
  const g = [];
  for (let m = 0; m <= SEC / 60; m++) g.push(`<line x1="${x(S.start + m * 60)}" x2="${x(S.start + m * 60)}" y1="${T}" y2="${H - B}" stroke="var(--grid)"/><text x="${x(S.start + m * 60)}" y="${H - 6}" fill="var(--muted)" font-size="11" text-anchor="middle">${m}:00</text>`);
  for (const f of [0, 0.5, 1]) { const v = (top / 1.1) * f; g.push(`<line x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}" stroke="var(--grid)" stroke-dasharray="2 3"/><text x="${L - 4}" y="${y(v) + 4}" fill="var(--muted)" font-size="11" text-anchor="end">${fmtK(v)}</text>`); }
  const nowX = x(tEnd);
  g.push(`<line x1="${nowX}" x2="${nowX}" y1="${T}" y2="${H - B}" stroke="var(--muted)" stroke-dasharray="3 3"/>`);
  g.push(`<path d="${step('up')}" fill="none" stroke="var(--up)" stroke-width="2"/>`, `<path d="${step('down')}" fill="none" stroke="var(--down)" stroke-width="2"/>`);
  let up = 0, down = 0;
  for (const p of S.trades) {
    if (p.favours === 'Up') up += p.usd; else down += p.usd;
    const r = Math.min(9, 3 + Math.sqrt(p.usd / 500) * 1.5);
    g.push(`<circle cx="${x(p.t)}" cy="${y(p.favours === 'Up' ? up : down)}" r="${r.toFixed(1)}" fill="var(--${p.favours === 'Up' ? 'up' : 'down'})" fill-opacity="0.7"><title>${hms(p.t)} ${fmtK(p.usd)} behind ${p.favours}</title></circle>`);
  }
  svg.innerHTML = g.join('');
}

const ps = (v) => `${fmtK(v)}/s`;
function renderRate(t) {
  const w = flowRate(S.trades, t), a = flowRate(S.all, t);
  $('r-up').textContent = ps(w.up); $('r-dn').textContent = ps(w.down);
  $('r-up-all').textContent = `all trades ${ps(a.up)}`; $('r-dn-all').textContent = `all trades ${ps(a.down)}`;
  const svg = $('rchart'), W = 600, H = 220, L = 44, R = 8, T = 8, B = 22, mid = T + (H - T - B) / 2;
  const wb = rateBuckets(S.trades, S.start, SEC), ab = rateBuckets(S.all, S.start, SEC);
  const top = Math.max(10, ...ab.map((b) => Math.max(b.up, b.down))) * 1.1;
  const bw = (W - L - R) / wb.length, yh = (v) => (v / top) * (mid - T);
  const g = [`<line x1="${L}" x2="${W - R}" y1="${mid}" y2="${mid}" stroke="var(--grid)"/>`];
  for (let m = 0; m <= SEC / 60; m++) { const x = L + (m * 60 / SEC) * (W - L - R); g.push(`<text x="${x}" y="${H - 6}" fill="var(--muted)" font-size="11" text-anchor="middle">${m}:00</text>`); }
  g.push(`<text x="${L - 4}" y="${T + 10}" fill="var(--muted)" font-size="11" text-anchor="end">${ps(top / 1.1)}</text>`, `<text x="${L - 4}" y="${H - B}" fill="var(--muted)" font-size="11" text-anchor="end">${ps(top / 1.1)}</text>`);
  wb.forEach((b, i) => {
    const x = L + i * bw + 1, w = Math.max(1, bw - 2), A = ab[i];
    g.push(`<rect x="${x}" y="${mid - yh(A.up)}" width="${w}" height="${yh(A.up)}" fill="var(--up)" fill-opacity="0.18"/>`, `<rect x="${x}" y="${mid}" width="${w}" height="${yh(A.down)}" fill="var(--down)" fill-opacity="0.18"/>`);
    g.push(`<rect x="${x}" y="${mid - yh(b.up)}" width="${w}" height="${yh(b.up)}" fill="var(--up)"><title>${mmss(b.t - S.start)} whales ${ps(b.up)} into Up (all ${ps(A.up)})</title></rect>`,
      `<rect x="${x}" y="${mid}" width="${w}" height="${yh(b.down)}" fill="var(--down)"><title>${mmss(b.t - S.start)} whales ${ps(b.down)} into Down (all ${ps(A.down)})</title></rect>`);
  });
  const nx = L + Math.min(1, (t - S.start) / SEC) * (W - L - R);
  g.push(`<line x1="${nx}" x2="${nx}" y1="${T}" y2="${H - B}" stroke="var(--muted)" stroke-dasharray="3 3"/>`);
  svg.innerHTML = g.join('');
}

function render() {
  if (S.start == null) return;
  const t = now(), left = Math.max(0, S.start + SEC - t);
  $('win').textContent = `${hm(S.start)}–${hm(S.start + SEC)} UTC`;
  $('cd').textContent = mmss(left);
  $('err').textContent = S.err || '';
  const tot = whaleTotals(S.trades, t);
  $('t-up').textContent = fmtK(tot.up); $('t-dn').textContent = fmtK(tot.down);
  $('t-up-sub').textContent = `${tot.nUp} trade${tot.nUp === 1 ? '' : 's'} · last 30 s ${fmtK(tot.up30)}`;
  $('t-dn-sub').textContent = `${tot.nDown} trade${tot.nDown === 1 ? '' : 's'} · last 30 s ${fmtK(tot.down30)}`;
  const lean = $('lean');
  if (!tot.n) { lean.textContent = 'No whale trades yet this window.'; lean.className = 'lean muted'; }
  else {
    const big = Math.max(tot.up, tot.down), small = Math.min(tot.up, tot.down);
    const ratio = small > 0 ? ` (${(big / small).toFixed(1)}× the other side)` : ' (nothing on the other side)';
    lean.textContent = tot.lean ? `Whales lean ${tot.lean}: ${fmtK(Math.abs(tot.net))} more behind ${tot.lean}${ratio}. Biggest single trade ${fmtK(tot.biggest.usd)} behind ${tot.biggest.favours} at ${hms(tot.biggest.t)}.` : 'Whale money is even on both sides.';
    lean.className = `lean ${tot.lean ? sideCls(tot.lean) : 'muted'}`;
  }
  $('n').textContent = tot.n ? `(${tot.n})` : '';
  $('rows').innerHTML = tot.n ? S.trades.slice().reverse().map((p) => {
    const star = S.top.get(p.wallet);
    const who = `${star ? `⭐#${star} ` : ''}${p.name ? esc(p.name.slice(0, 24)) : `<span class="wlt">${esc(p.wallet.slice(0, 6))}…${esc(p.wallet.slice(-4))}</span>`}`;
    const did = `${p.taker === 'BUY' ? 'Bought' : 'Sold'} ${p.side}`;
    return `<tr><td>${hms(p.t)}</td><td>${mmss(p.t - S.start)}</td><td>${did}</td><td><span class="pill ${sideCls(p.favours)}">${p.favours}</span></td>`
      + `<td class="r">${fmtK(p.usd)}</td><td class="r">${Math.round(p.price * 100)}¢</td><td class="r">${Math.round(p.shares).toLocaleString('en-US')}</td>`
      + `<td><a href="https://polymarket.com/profile/${encodeURIComponent(p.wallet)}" target="_blank" rel="noopener">${who}</a></td></tr>`;
  }).join('') : `<tr><td colspan="8" class="muted">${S.err ? '—' : 'No whale trades ($500 or more) yet this window.'}</td></tr>`;
  renderChart();
  renderRate(t);
}

loadTop(); setInterval(loadTop, 60000);
pollLive(); setInterval(pollLive, 4000);
setInterval(() => { if (S.start != null) loadPast(); }, 60000); // picks up results as the last windows settle
setInterval(render, 1000);
