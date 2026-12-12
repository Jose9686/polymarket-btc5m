// whales.html, top half: the real Bitcoin whales, big BTC trades on the exchanges, from the server's recorder
// (btcwhales.py, GET /api/btcwhales). Information only: Auto does not use it.
import { runningTotals, rateBuckets, flowRate, fmtK } from './whalewindow.js';
import { verdictOf, verdictWord } from './whalemeter.js';
import { SPANS } from './btcwhaleline.js';

const $ = (id) => document.getElementById(id);
const SEC = 300;
const VENUE = { coinbase: 'Coinbase', kraken: 'Kraken', binance: 'Binance', binance_perp: 'Binance futures', bybit_perp: 'Bybit futures', okx_perp: 'OKX futures', deribit_perp: 'Deribit futures' };
const hms = (t) => new Date(t * 1000).toISOString().slice(11, 19);
const hm = (t) => new Date(t * 1000).toISOString().slice(11, 16);
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const ps = (v) => `${fmtK(v)}/s`;
let MIN = 250000;
try { MIN = +localStorage.getItem('whales.btcmin') || MIN; } catch {}
$('x-min').value = String(MIN);
$('x-minw').textContent = fmtK(MIN);
$('x-min').onchange = () => { MIN = +$('x-min').value; $('x-minw').textContent = fmtK(MIN); try { localStorage.setItem('whales.btcmin', String(MIN)); } catch {} poll(); };

let ST = null, ERR = null, busy = false;
async function poll() {
  if (busy) return; busy = true;
  try {
    const r = await fetch(`/api/btcwhales?min=${MIN}`, { cache: 'no-store' });
    if (!r.ok) throw new Error(`server ${r.status}`);
    ST = await r.json(); ERR = ST.off ? 'The recorder is not running on the server.' : null;
  } catch (e) { ERR = `Could not load: ${e.message}`; }
  finally { busy = false; render(); }
}

// prints as the shared helpers want them: t in seconds, buy -> 'Up', sell -> 'Down'
const items = (ps_) => ps_.map((p) => ({ t: p.ts / 1000, favours: p.side === 'buy' ? 'Up' : 'Down', usd: p.usd }));

function steps(svg, its, start) {
  const W = 600, H = 220, L = 50, R = 8, T = 10, B = 22;
  const pts = runningTotals(its, start);
  const top = Math.max(MIN, ...pts.map((p) => Math.max(p.up, p.down))) * 1.1;
  const x = (t) => L + ((t - start) / SEC) * (W - L - R), y = (v) => T + (1 - v / top) * (H - T - B);
  const tEnd = Math.min(start + SEC, Date.now() / 1000);
  const line = (k) => { let d = `M${x(start)},${y(0)}`, v = 0; for (const p of pts) { d += ` H${x(p.t)} V${y(p[k])}`; v = p[k]; } return `${d} H${x(tEnd)} V${y(v)}`; };
  const g = [];
  for (let m = 0; m <= 5; m++) g.push(`<line x1="${x(start + m * 60)}" x2="${x(start + m * 60)}" y1="${T}" y2="${H - B}" stroke="var(--grid)"/><text x="${x(start + m * 60)}" y="${H - 6}" fill="var(--muted)" font-size="11" text-anchor="middle">${m}:00</text>`);
  for (const f of [0, 0.5, 1]) { const v = (top / 1.1) * f; g.push(`<line x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}" stroke="var(--grid)" stroke-dasharray="2 3"/><text x="${L - 4}" y="${y(v) + 4}" fill="var(--muted)" font-size="11" text-anchor="end">${fmtK(v)}</text>`); }
  g.push(`<line x1="${x(tEnd)}" x2="${x(tEnd)}" y1="${T}" y2="${H - B}" stroke="var(--muted)" stroke-dasharray="3 3"/>`);
  g.push(`<path d="${line('up')}" fill="none" stroke="var(--up)" stroke-width="2"/>`, `<path d="${line('down')}" fill="none" stroke="var(--down)" stroke-width="2"/>`);
  let up = 0, dn = 0;
  for (const p of its) {
    if (p.favours === 'Up') up += p.usd; else dn += p.usd;
    const r = Math.min(9, 3 + Math.sqrt(p.usd / MIN) * 1.5);
    g.push(`<circle cx="${x(p.t)}" cy="${y(p.favours === 'Up' ? up : dn)}" r="${r.toFixed(1)}" fill="var(--${p.favours === 'Up' ? 'up' : 'down'})" fill-opacity="0.7"><title>${hms(p.t)} ${fmtK(p.usd)} ${p.favours === 'Up' ? 'buy' : 'sell'}</title></circle>`);
  }
  svg.innerHTML = g.join('');
}

function bars(svg, its, start) {
  const W = 600, H = 220, L = 50, R = 8, T = 8, B = 22, mid = T + (H - T - B) / 2;
  const bk = rateBuckets(its, start, SEC);
  const top = Math.max(MIN / 10, ...bk.map((b) => Math.max(b.up, b.down))) * 1.1;
  const bw = (W - L - R) / bk.length, yh = (v) => (v / top) * (mid - T);
  const g = [`<line x1="${L}" x2="${W - R}" y1="${mid}" y2="${mid}" stroke="var(--grid)"/>`];
  for (let m = 0; m <= 5; m++) g.push(`<text x="${L + (m / 5) * (W - L - R)}" y="${H - 6}" fill="var(--muted)" font-size="11" text-anchor="middle">${m}:00</text>`);
  g.push(`<text x="${L - 4}" y="${T + 10}" fill="var(--muted)" font-size="11" text-anchor="end">${ps(top / 1.1)}</text>`, `<text x="${L - 4}" y="${H - B}" fill="var(--muted)" font-size="11" text-anchor="end">${ps(top / 1.1)}</text>`);
  bk.forEach((b, i) => {
    const xx = L + i * bw + 1, w = Math.max(1, bw - 2);
    g.push(`<rect x="${xx}" y="${mid - yh(b.up)}" width="${w}" height="${yh(b.up)}" fill="var(--up)"><title>${ps(b.up)} buying</title></rect>`,
      `<rect x="${xx}" y="${mid}" width="${w}" height="${yh(b.down)}" fill="var(--down)"><title>${ps(b.down)} selling</title></rect>`);
  });
  const nx = L + Math.min(1, (Date.now() / 1000 - start) / SEC) * (W - L - R);
  g.push(`<line x1="${nx}" x2="${nx}" y1="${T}" y2="${H - B}" stroke="var(--muted)" stroke-dasharray="3 3"/>`);
  svg.innerHTML = g.join('');
}

function render() {
  if (!ST || ST.off) { $('x-lean').textContent = ERR || 'Loading…'; $('x-lean').className = 'lean err'; return; }
  const now = Date.now() / 1000, cur = ST.windows[0], start = cur.start;
  $('x-win').textContent = `${hm(start)}–${hm(start + SEC)} UTC`;
  const its = items(ST.prints.filter((p) => p.ts >= start * 1000));
  const nb = its.filter((p) => p.favours === 'Up').length, ns = its.length - nb;
  const last30 = (k) => its.filter((p) => p.favours === k && now - p.t <= 30).reduce((a, p) => a + p.usd, 0);
  $('x-buy').textContent = fmtK(cur.wbuy); $('x-sell').textContent = fmtK(cur.wsell);
  $('x-buy-sub').textContent = `${nb} order${nb === 1 ? '' : 's'} · last 30 s ${fmtK(last30('Up'))}`;
  $('x-sell-sub').textContent = `${ns} order${ns === 1 ? '' : 's'} · last 30 s ${fmtK(last30('Down'))}`;
  const net = cur.wbuy - cur.wsell, lean = $('x-lean');
  const mv = cur.open && cur.close ? cur.close - cur.open : null;
  const mvTxt = mv == null ? '' : ` BTC is ${mv >= 0 ? 'up' : 'down'} $${Math.abs(mv).toFixed(0)} this window on Coinbase.`;
  if (!its.length) { lean.textContent = `No exchange whale orders of ${fmtK(MIN)}+ yet this window.${mvTxt}`; lean.className = 'lean muted'; }
  else { lean.textContent = net ? `Whales are net ${net > 0 ? 'BUYING' : 'SELLING'} ${fmtK(Math.abs(net))} this window.${mvTxt}` : `Whale buying and selling are even.${mvTxt}`; lean.className = `lean ${net > 0 ? 'up' : net < 0 ? 'down' : 'muted'}`; }
  const allT = cur.buy + cur.sell;
  $('x-all').textContent = allT ? `All trades this window: buy ${fmtK(cur.buy)} · sell ${fmtK(cur.sell)}. Whales are ${Math.round(((cur.wbuy + cur.wsell) / allT) * 100)}% of it.` : '';
  const vs = Object.entries(ST.venues).map(([n, v]) => `${v.live ? '🟢' : '🔴'} ${VENUE[n] || n}${v.live ? '' : v.error ? ` (${esc(v.error.slice(0, 50))})` : ' (no trades yet)'}`);
  $('x-venues').innerHTML = `Exchanges: ${vs.join(' · ')}${ERR ? ` · <span class="err">${esc(ERR)}</span>` : ''}`;
  // rate per second: whale orders here; every trade's rate needs the per-window totals (live only on the server)
  const r = flowRate(its, now);
  $('x-rbuy').textContent = ps(r.up); $('x-rsell').textContent = ps(r.down);
  const el = Math.max(1, Math.min(SEC, now - start));
  $('x-rbuy-all').textContent = `all trades this window ${ps(cur.buy / el)}`; $('x-rsell-all').textContent = `all trades this window ${ps(cur.sell / el)}`;
  const ro = ST.rolling;
  if (ro) {
    $('x-roll').innerHTML = SPANS.map(([key, label]) => {
      const x = ro[key] || {}, v = verdictOf(x.wbuy, x.wsell);
      return `<tr><td>${label}</td><td class="${v === 'Up' ? 'up' : v === 'Down' ? 'down' : 'muted'}">${verdictWord(v)}</td><td class="r up">${fmtK(x.wbuy || 0)}</td><td class="r down">${fmtK(x.wsell || 0)}</td><td class="r">${fmtK(x.buy || 0)}</td><td class="r">${fmtK(x.sell || 0)}</td></tr>`;
    }).join('');
    const from = ST.history_from, hrs = from ? (now - from) / 3600 : 0;
    $('x-roll-note').textContent = `Rolling: counted back from now, minute by minute, across window boundaries. Whales here = ${fmtK(ro.size)}+, the same 1.2× rule as the window verdict.`
      + (from && hrs < 24 ? ` The recorder has ${hrs.toFixed(1)} hours of data, so "1 day" covers only that.` : '');
  }
  bars($('x-rchart'), its, start);
  steps($('x-chart'), its, start);
  const rows = ST.prints.filter((p) => p.ts >= (now - 1800) * 1000).slice().reverse().slice(0, 200);
  $('x-n').textContent = rows.length ? `(${rows.length})` : '';
  $('x-rows').innerHTML = rows.length ? rows.map((p) => `<tr><td>${hms(p.ts / 1000)}</td><td><span class="pill ${p.side === 'buy' ? 'up' : 'down'}">${p.side === 'buy' ? 'Bought' : 'Sold'}</span></td>`
    + `<td class="r">${fmtK(p.usd)}</td><td class="r">${p.btc.toFixed(2)}</td><td class="r">$${Math.round(p.px).toLocaleString('en-US')}</td><td>${VENUE[p.venue] || esc(p.venue)}</td></tr>`).join('')
    : `<tr><td colspan="6" class="muted">No whale orders of ${fmtK(MIN)}+ in the last 30 minutes.</td></tr>`;
  $('x-past').innerHTML = ST.windows.slice(1).map((w) => {
    const m = w.open && w.close ? w.close - w.open : null;
    const mvc = m == null ? '<span class="muted">—</span>' : `<span class="${m >= 0 ? 'up' : 'down'}">${m >= 0 ? '+' : '−'}$${Math.abs(m).toFixed(0)}</span>`;
    return `<tr><td>${hm(w.start)}–${hm(w.start + SEC)}</td><td class="r up">${fmtK(w.wbuy)}</td><td class="r down">${fmtK(w.wsell)}</td><td class="r">${fmtK(w.buy)}</td><td class="r">${fmtK(w.sell)}</td><td class="r">${mvc}</td></tr>`;
  }).join('');
}

poll(); setInterval(poll, 3000); setInterval(render, 1000);
