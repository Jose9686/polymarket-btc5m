// The window view's market readout: how choppy BTC is (1-5) and the other ways to classify it (chop.py, GET /api/chop).
// the owner, 2026-12-12: "i need somthing to tell me if its choppy or makes big moves in one direction 1-5 how choppy it is and
// other ways to classify". Every window's readout is also written down on the server for analysis. Information only: Auto
// does not read it. Its own module so btcview.js is untouched. Moves are in percent (the owner, 2026-12-10: "talk to me in
// percentages").

const pct = (bps) => (bps == null ? '–' : `${bps > 0 ? '+' : bps < 0 ? '−' : ''}${Math.abs(bps / 100).toFixed(2)}%`);

export function headline(n) {
  if (!n || n.chop == null) return null;
  const k = n.kind || '';
  const word = k === 'trend up' ? '📈 Trending up' : k === 'trend down' ? '📉 Trending down' : k === 'choppy' ? '〰️ Choppy' : '↔️ Mixed';
  return `${word} · chop ${n.chop}/5`;
}

export function lineText(st) {
  if (!st || st.off) return '';
  const n = st.now;
  if (st.stale || !n) return '〰️ Chop: no live BTC price';
  const head = headline(n);
  if (!head) return '〰️ Chop: warming up (needs 5 minutes of prices)';
  const parts = [head];
  if (n.vol != null) parts.push(`moves ${n.vol_name} ${n.vol}/5${n.vol_week != null ? ` (${n.vol_week}/5 for this week)` : ''}`);
  parts.push(`5 min ${pct(n.move5_bps)}`);
  if (n.trend1h_bps != null) parts.push(`1 h ${pct(n.trend1h_bps)}`);
  let line2 = '';
  if (n.cross != null) line2 = `This window: crossed the target ${n.cross}× · range ${Math.abs((n.range_bps || 0) / 100).toFixed(2)}%`;
  const rec = (st.recent || []).slice(-6).map((r) => (r.chop == null ? '·' : String(r.chop)));
  if (rec.length) line2 += `${line2 ? ' · ' : ''}last windows ${rec.join(' ')}`;
  return parts.join(' · ') + (line2 ? `\n${line2}` : '');
}

export const levelClass = (st) => {
  const c = st && st.now && st.now.chop;
  return c ? `px-chop chop-${c}` : 'px-chop';
};

async function tick() {
  const el = document.getElementById('px-chop');
  if (!el) return;
  const coin = document.getElementById('coin');
  if ((coin && coin.value !== 'btc') || document.body.classList.contains('iv15')) { el.hidden = true; return; }
  try {
    const res = await fetch('/api/chop', { cache: 'no-store' });
    const st = res.ok ? await res.json() : null;
    const t = lineText(st);
    el.textContent = t; el.hidden = !t;
    el.className = levelClass(st);
  } catch { el.hidden = true; }
}

if (typeof document !== 'undefined') { tick(); setInterval(tick, 2000); }
