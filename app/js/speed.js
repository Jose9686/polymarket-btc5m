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

// Where the price may go next, drawn ON the candles (the owner, 2026-12-07: "an indicator on the actual candles on where its going
// to switch or where you are predicting it may go, not a whole separate chart"). A GUIDE, not a signal: it extends the current
// smoothed speed and its change over the next `horizon` seconds. When the move is slowing, the path bends and the point where
// the speed would reach zero is marked as "may turn"; if the path reaches the strike, that point is marked as "may cross".
// The edge study (2026-12-04) and the momentum test (2026-12-05) found speed did not predict turns out of sample, so the page
// also scores this guide live (projectionScore) and prints its hit rate beside it.
//   pts: speedSeries output; price: where the path starts; nowSec: its time (s); strike: the window's strike or null;
//   endSec: the path never runs past this (the window's end).
// Returns null when there are too few points, else { dir: 'up'|'down'|'flat', path: [{time, value}], turn: {time, value}|null,
//   cross: {time, value}|null, target: number, horizon }.
export function speedProjection(pts, { price, nowSec, horizon = 30, strike = null, endSec = Infinity, minSpeed = 0.3, fitN = 6 } = {}) {
  if (!Number.isFinite(price) || !Number.isFinite(nowSec) || pts.length < 3) return null;
  const last = pts.slice(-fitN), v = last[last.length - 1].v;
  // acceleration = least-squares slope of the smoothed speed over the last few points ($/s per s), less noisy than one step
  const mt = last.reduce((s, p) => s + p.time, 0) / last.length, mv = last.reduce((s, p) => s + p.v, 0) / last.length;
  let num = 0, den = 0;
  for (const p of last) { num += (p.time - mt) * (p.v - mv); den += (p.time - mt) ** 2; }
  const a = den > 0 ? num / den : 0;
  const H = Math.max(1, Math.min(horizon, endSec - nowSec));
  if (!(H > 0) || Math.abs(v) < minSpeed) return { dir: 'flat', path: [{ time: nowSec, value: price }, { time: nowSec + Math.round(H), value: price }], turn: null, cross: null, target: price, horizon: H };
  const slowing = Math.sign(a) === -Math.sign(v) && a !== 0;
  const tTurn = slowing ? -v / a : Infinity;
  // Slowing: a parabola that peaks where the speed reaches zero and comes back at most to where it started.
  // Speeding up: a straight line at today's speed; growing acceleration is not extrapolated (it would run off the chart).
  const at = (t) => (slowing ? price + v * Math.min(t, 2 * tTurn) + 0.5 * a * Math.min(t, 2 * tTurn) ** 2 : price + v * t);
  const step = H > 60 ? 2 : 1, path = [];
  for (let t = 0; t <= H + 1e-9; t += step) path.push({ time: nowSec + t, value: at(t) });
  if (path[path.length - 1].time < nowSec + H) path.push({ time: nowSec + H, value: at(H) });
  const turn = slowing && tTurn <= H ? { time: nowSec + Math.max(1, Math.round(tTurn)), value: at(tTurn) } : null;
  let cross = null;
  if (Number.isFinite(strike)) {
    for (let i = 1; i < path.length; i++) {
      const p = path[i - 1], q = path[i];
      if ((p.value - strike) * (q.value - strike) <= 0 && p.value !== strike) { cross = { time: q.time, value: strike }; break; }
    }
  }
  const target = path[path.length - 1].value;
  const dir = target > price ? 'up' : target < price ? 'down' : 'flat';
  return { dir, path, turn, cross, target, horizon: H };
}

// Live scorecard for the guide: call add() each time a projection is drawn, settle(nowSec, price) every tick. A projection is
// scored once its horizon has passed: right when the price moved the way it pointed. 'flat' calls are not scored.
export function projectionScore({ keep = 200, every = 5 } = {}) {
  const open = [], done = [];
  let lastAdd = -Infinity;
  return {
    add(pr, price, nowSec) {
      if (!pr || pr.dir === 'flat' || nowSec - lastAdd < every) return;
      lastAdd = nowSec; open.push({ due: nowSec + pr.horizon, p0: price, dir: pr.dir });
    },
    settle(nowSec, price) {
      while (open.length && open[0].due <= nowSec) {
        const o = open.shift();
        if (price !== o.p0) done.push((price > o.p0) === (o.dir === 'up'));
        if (done.length > keep) done.shift();
      }
    },
    stats() { const n = done.length, k = done.filter(Boolean).length; return { n, right: k, pct: n ? (100 * k) / n : null }; },
  };
}
