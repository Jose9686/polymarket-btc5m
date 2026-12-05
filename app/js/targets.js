// Target prices, checked on EVERY live tick (not per bar, not per animation frame).
//
// A target watches one price stream: last trade, best bid, best ask, mid, or the
// displayed price. It fires when that stream reaches the target:
//   'cross'  - the stream moves from one side of the target to the other (or lands on it)
//   'above'  - the stream is at or above the target
//   'below'  - the stream is at or below the target
// The first tick a stream ever sees only sets the reference for 'cross'; 'above' and
// 'below' can fire on it. Once fired a target stays fired unless it is set to re-arm.

export const TARGET_SOURCES = [
  { id: 'last', label: 'Last trade' }, { id: 'displayed', label: 'Displayed price' },
  { id: 'mid', label: 'Midpoint' }, { id: 'bid', label: 'Best bid' }, { id: 'ask', label: 'Best ask' },
];

let seq = 0;
export function makeTarget(price, opts = {}) {
  return {
    id: opts.id || `tgt${Date.now().toString(36)}${(seq++).toString(36)}`,
    price: +price, source: opts.source || 'last', mode: opts.mode || 'cross', rearm: !!opts.rearm,
    color: opts.color || '#f0b90b', note: opts.note || '', fired: false, hits: opts.hits || [],
  };
}

export class TargetWatcher {
  constructor(onHit) { this.targets = []; this.prev = {}; this.onHit = onHit || (() => {}); }

  setTargets(list) { this.targets = list; }
  resetStreams() { this.prev = {}; }

  // One tick of one stream. Returns the targets that fired on it.
  tick(source, price, ts) {
    if (!Number.isFinite(price)) return [];
    const prev = this.prev[source];
    this.prev[source] = price;
    const fired = [];
    for (const t of this.targets) {
      if (t.source !== source || (t.fired && !t.rearm)) continue;
      let hit = false;
      if (t.mode === 'above') hit = price >= t.price - 1e-9;
      else if (t.mode === 'below') hit = price <= t.price + 1e-9;
      else if (prev !== undefined) hit = (prev < t.price && price >= t.price - 1e-9) || (prev > t.price && price <= t.price + 1e-9);
      if (t.rearm && t.fired && (t.mode === 'above' || t.mode === 'below')) {
        // A re-arming level target fires again only after the stream has left the zone.
        if (prev !== undefined && ((t.mode === 'above' && prev >= t.price - 1e-9) || (t.mode === 'below' && prev <= t.price + 1e-9))) hit = false;
      }
      if (hit) {
        t.fired = true;
        const h = { ts, price, prev: prev ?? null };
        t.hits.push(h);
        if (t.hits.length > 50) t.hits.shift();
        fired.push(t);
        this.onHit(t, h);
      }
    }
    return fired;
  }
}
