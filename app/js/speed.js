// Speed panel under the BTC price (the owner, 2026-12-04: "an analyzer the rate is going and when it will change direction on the
// chart like indicator"). DESCRIPTIVE ONLY. It shows how fast the price is moving ($ per second), whether that speed is
// growing or fading, and marks where the move slowed or turned. It does not forecast a turn: the pre-registered edge study
// (research, 2026-12-04, memory btc5m-edge-study) found velocity, acceleration and momentum exhaustion did not predict reversals
// out of sample. The page says so beside the panel.
//
// Works on whatever candles the chart shows (tick, 1s ... 5m): speed uses the real time between bars, so a tick chart and a
// 5-minute chart give the same $/s for the same move.

// candles [{time, close}] oldest first -> [{time, v ($/s, smoothed), a ($/s per s), state}]
//   len: bars the speed is measured over; ema: bars of smoothing.
//   state: 'up' / 'down' = speeding that way, 'up-slow' / 'down-slow' = still that way but slowing.
export function speedSeries(candles, { len = 3, ema = 3 } = {}) {
  const out = [], k = 2 / (ema + 1);
  let s = null;
  for (let i = len; i < candles.length; i++) {
    const a = candles[i], b = candles[i - len], dt = a.time - b.time;
    if (!(dt > 0) || !Number.isFinite(a.close) || !Number.isFinite(b.close)) continue;
    const raw = (a.close - b.close) / dt;
    s = s == null ? raw : s + k * (raw - s);
    const prev = out[out.length - 1];
    const acc = prev ? (s - prev.v) / Math.max(1e-9, a.time - prev.time) : 0;
    const dir = s > 0 ? 'up' : s < 0 ? 'down' : 'flat';
    const slowing = prev && Math.abs(s) < Math.abs(prev.v) && Math.sign(s) === Math.sign(prev.v);
    out.push({ time: a.time, v: s, a: acc, state: dir === 'flat' ? 'flat' : slowing ? `${dir}-slow` : dir });
  }
  return out;
}

// Where the smoothed speed changed sign (a turn that already happened), and where a move first started fading after at least
// `minRun` bars of speeding the same way. Ignores wiggles smaller than `minSpeed` $/s so a flat tape doesn't paint markers.
export function speedEvents(pts, { minSpeed = 0.5, minRun = 3 } = {}) {
  const ev = [];
  let run = 0, lastDir = 0, faded = false;
  for (let i = 1; i < pts.length; i++) {
    const p = pts[i], q = pts[i - 1], dir = Math.sign(p.v);
    if (dir && lastDir && dir !== lastDir && Math.max(Math.abs(p.v), Math.abs(q.v)) >= minSpeed) { ev.push({ time: p.time, kind: 'turn', dir: dir > 0 ? 'up' : 'down' }); run = 0; faded = false; }
    if (dir) lastDir = dir;
    if (p.state === 'up' || p.state === 'down') { run++; faded = false; }
    else if (p.state.endsWith('-slow') && run >= minRun && !faded && Math.abs(q.v) >= minSpeed) { ev.push({ time: p.time, kind: 'slowing', dir: p.state.startsWith('up') ? 'up' : 'down' }); faded = true; run = 0; }
  }
  return ev;
}

// One-line description of now, for the legend.
export function speedText(pts) {
  const p = pts[pts.length - 1];
  if (!p) return 'speed: waiting for prices';
  const f = (x) => `${x >= 0 ? '+' : '−'}$${Math.abs(x).toFixed(2)}/s`;
  const what = { up: 'rising, speeding up', 'up-slow': 'rising, slowing', down: 'falling, speeding up', 'down-slow': 'falling, slowing', flat: 'flat' }[p.state];
  return `speed ${f(p.v)} · ${what}`;
}
