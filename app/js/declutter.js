// Keeps the candles readable (the owner, 2026-12-07, a screenshot with Breakout / Double top / Head and shoulders / PEAK / window
// labels piled on each other: "see how this looks"). Display only: the markers themselves are kept as they are (history, saved
// chart); this decides which ones are drawn and which carry text.
//   - chart patterns: only the newest `patterns` (default 2) are drawn, with short names
//   - window start / close labels: text only on the newest of each; older ones are a plain dot or arrow
//   - PEAK / DIP and the speed arrows ("turned", "slowing"): text only on the newest; the rest are icons
//   - trades (BUY / SELL): always drawn, text on the newest 3
//   - then no two labels on the same side of the candles closer than `gap` seconds: the lower-ranked (or older) one loses its text
const SHORT = { 'Head and shoulders': 'H&S', 'Inverse head and shoulders': 'Inv H&S', 'Double top': 'Dbl top', 'Double bottom': 'Dbl btm',
  'Ascending triangle': 'Asc tri', 'Descending triangle': 'Desc tri', 'Symmetrical triangle': 'Sym tri', 'Bull flag': 'Bull flag', 'Bear flag': 'Bear flag',
  'Rising wedge': 'Rise wedge', 'Falling wedge': 'Fall wedge', 'Triple top': 'Trpl top', 'Triple bottom': 'Trpl btm', 'Cup and handle': 'Cup', Breakout: 'Brkout', Breakdown: 'Brkdn' };

export function markerKind(m) {
  const t = m.text || '';
  if (/^\d\d:\d\d (start|close)/.test(t)) return /start/.test(t) ? 'start' : 'close';
  if (/^(PEAK|DIP)\b/.test(t)) return 'peak';
  if (/^(BUY|SELL)\b/.test(t)) return 'trade';
  if (t === 'turned' || t === 'slowing') return 'speed';
  if (/ [↑↓]$/.test(t)) return 'pattern';
  return 'other';
}

export function shortPattern(text) {
  const m = /^(.*) ([↑↓])$/.exec(text || '');
  if (!m) return text;
  return `${SHORT[m[1]] || m[1]} ${m[2]}`;
}

// markers: oldest first or any order. Returns new marker objects, sorted by time, safe to hand to setMarkers.
export function declutter(markers, { patterns = 2, trades = 3, gap = 20 } = {}) {
  const by = {};
  for (const m of markers) (by[markerKind(m)] ||= []).push(m);
  for (const k in by) by[k].sort((a, b) => a.time - b.time);
  const out = [];
  const keepText = (list, n) => list.forEach((m, i) => out.push({ ...m, text: i >= list.length - n ? m.text : '' }));
  (by.pattern || []).slice(-patterns).forEach((m) => out.push({ ...m, text: shortPattern(m.text) }));
  keepText(by.start || [], 1); keepText(by.close || [], 1); keepText(by.peak || [], 1); keepText(by.trade || [], trades); keepText(by.other || [], 3);
  const sp = by.speed || [];
  const lastTurn = sp.filter((m) => m.text === 'turned').pop();
  sp.forEach((m) => out.push({ ...m, text: m === lastTurn ? m.text : '', size: m.text === 'slowing' ? 0.5 : (m.size ?? 0.8) }));
  out.sort((a, b) => a.time - b.time);
  // labels on the same side closer than `gap` s: trades win, then window start/close, PEAK, speed, patterns; newer before older
  const RANK = { trade: 0, start: 1, close: 1, peak: 2, speed: 3, other: 4, pattern: 5 };
  const order = out.map((m, i) => ({ m, i, r: RANK[markerKind(m)] ?? 4 })).filter((x) => x.m.text).sort((a, b) => a.r - b.r || b.m.time - a.m.time);
  const kept = { aboveBar: [], belowBar: [], inBar: [] };
  for (const { m } of order) {
    const side = kept[m.position] || kept.inBar;
    if (side.some((t) => Math.abs(t - m.time) < gap)) m.text = ''; else side.push(m.time);
  }
  return out;
}
