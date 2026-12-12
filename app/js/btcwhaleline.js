// The window view's second whale line: are the Bitcoin whales on the exchanges bullish or bearish this window?
// (btcwhales.py, GET /api/btcwhales). the owner, 2026-12-07: "just whales are bear or bull for both markets"; every number is on
// whales.html. Information only, Auto does not use it. Its own module so btcview.js is untouched.
import { verdictOf, verdictWord } from './whalemeter.js';

let min = 250000;
try { min = +localStorage.getItem('whales.btcmin') || min; } catch { /* default */ }

// 'Up' = more whale buying than selling (1.2x or more), 'Down' = more selling, 'Mixed', or null (none yet).
export const lineVerdict = (st) => (st && !st.off && st.windows?.length ? verdictOf(st.windows[0].wbuy, st.windows[0].wsell) : undefined);
// Rolling spans after the window's verdict (the owner, 2026-12-12: "15 min", "hour and 30 and day"): a dot per span.
export const SPANS = [['15m', '15m'], ['30m', '30m'], ['1h', '1h'], ['1d', '1 day']];
const dot = (v) => (v === 'Up' ? '🟢' : v === 'Down' ? '🔴' : v === 'Mixed' ? '⚪' : '–');
export function rollingText(st) {
  const r = st && st.rolling;
  if (!r) return '';
  return SPANS.map(([k, label]) => `${label} ${dot(r[k] ? verdictOf(r[k].wbuy, r[k].wsell) : null)}`).join(' · ');
}
export function lineText(st) {
  const v = lineVerdict(st);
  if (v === undefined) return '';
  const roll = rollingText(st);
  return `🐳 Bitcoin whales: ${verdictWord(v)} this window${roll ? ` · ${roll}` : ''}`;
}

async function tick() {
  const el = document.getElementById('btcx-meter');
  if (!el) return;
  try {
    const res = await fetch(`/api/btcwhales?min=${min}`, { cache: 'no-store' });
    const st = res.ok ? await res.json() : null;
    const t = lineText(st), v = lineVerdict(st);
    el.textContent = t; el.hidden = !t;
    el.className = `whale-meter${v === 'Up' ? ' lean-up' : v === 'Down' ? ' lean-down' : ''}`;
  } catch { el.hidden = true; }
}

if (typeof document !== 'undefined') { tick(); setInterval(tick, 3000); }
