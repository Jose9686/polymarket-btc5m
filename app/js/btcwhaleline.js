// The window view's second whale line: big BTC trades on the exchanges this window (btcwhales.py, GET /api/btcwhales).
// Information only, Auto does not use it. Its own module so btcview.js is untouched. Tapping it opens whales.html.
const k = (v) => (v >= 1e6 ? `$${(v / 1e6).toFixed(1)}M` : v >= 1000 ? `$${Math.round(v / 1000)}K` : `$${Math.round(v)}`);
let min = 250000;
try { min = +localStorage.getItem('whales.btcmin') || min; } catch { /* default */ }

export function lineText(st, nowMs, minUsd = min) {
  if (!st || st.off || !st.windows?.length) return '';
  const w = st.windows[0], s = w.start * 1000;
  const recent = (st.prints || []).filter((p) => p.ts >= s && nowMs - p.ts <= 30000);
  const r = (side) => recent.filter((p) => p.side === side).reduce((a, p) => a + p.usd, 0);
  return `🐳 BTC exchange whales ≥${k(minUsd)}: buy ${k(w.wbuy)} · sell ${k(w.wsell)} this window · last 30 s buy ${k(r('buy'))} · sell ${k(r('sell'))}`;
}

async function tick() {
  const el = document.getElementById('btcx-meter');
  if (!el) return;
  try {
    const res = await fetch(`/api/btcwhales?min=${min}`, { cache: 'no-store' });
    const st = res.ok ? await res.json() : null;
    const t = lineText(st, Date.now());
    el.textContent = t; el.hidden = !t;
    const w = st?.windows?.[0], net = w ? w.wbuy - w.wsell : 0;
    el.className = `whale-meter${net > 0 ? ' lean-up' : net < 0 ? ' lean-down' : ''}`;
  } catch { el.hidden = true; }
}

if (typeof document !== 'undefined') { tick(); setInterval(tick, 3000); }
