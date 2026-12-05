// Indicator instances: one per indicator the user added. Each instance owns its
// streaming state and its output arrays, aligned 1:1 with the shared bar array
// (every indicator reads the same normalized bars; nothing is fetched per indicator).
//
// Full history is computed once. After that:
//   - a tick that changes the forming bar: restore the snapshot taken before that
//     bar and step it again (O(1) per indicator per tick)
//   - a new bar: commit the previous bar into the snapshot, then step the new one.

import { cloneState, isNum } from './core.js';
import { getIndicator, defaultParams, defaultStyles, paramLabel } from './registry.js';

let uidSeq = 0;
export const newUid = () => `ind${Date.now().toString(36)}${(uidSeq++).toString(36)}`;

export class IndicatorInstance {
  constructor(id, saved = {}) {
    this.def = getIndicator(id);
    if (!this.def) throw new Error(`unknown indicator ${id}`);
    this.id = id;
    this.uid = saved.uid || newUid();
    this.params = { ...defaultParams(this.def), ...(saved.params || {}) };
    const ds = defaultStyles(this.def);
    this.styles = {};
    for (const k of Object.keys(ds)) this.styles[k] = { ...ds[k], ...((saved.styles || {})[k] || {}) };
    this.visible = saved.visible !== false;
    this.collapsed = !!saved.collapsed;
    this.paneHeight = saved.paneHeight || null;
    this.reset();
  }

  get label() { return `${this.def.short} ${paramLabel(this.def, this.params)}`.trim(); }
  get fullLabel() { return `${this.def.name} (${this.def.short}) ${paramLabel(this.def, this.params)}`.trim(); }

  serialize() {
    return { uid: this.uid, id: this.id, params: this.params, styles: this.styles, visible: this.visible, collapsed: this.collapsed, paneHeight: this.paneHeight };
  }

  reset() { this.out = {}; this.committed = null; this.n = 0; this.status = { ok: true, message: '' }; }

  // Why this indicator cannot be drawn on the current data, or null if it can.
  unavailable(ctx) {
    for (const r of this.def.requires || []) {
      const a = ctx.availability[r];
      if (a && !a.ok) return a.reason;
    }
    return null;
  }

  computeAll(bars, ctx) {
    this.reset();
    const why = this.unavailable(ctx);
    if (why) { this.status = { ok: false, message: why }; return; }
    const keys = this.def.plots.map((p) => p.key);
    for (const k of keys) this.out[k] = new Array(bars.length).fill(null);
    let s = this.def.init(this.params, ctx);
    for (let i = 0; i < bars.length; i++) {
      if (i === bars.length - 1) this.committed = cloneState(s);
      const o = this.def.step(s, bars[i], this.params, ctx);
      for (const k of keys) this.out[k][i] = isNum(o[k]) ? o[k] : null;
    }
    if (bars.length === 0) this.committed = s;
    this.n = bars.length;
    this.status = this.warmupStatus(bars.length);
  }

  // bars changed only at the end: either the last bar was updated in place, or one was appended.
  updateTail(bars, ctx) {
    if (!this.status.ok && this.unavailable(ctx)) return;
    if (this.committed === null || bars.length < this.n || bars.length > this.n + 1) return this.computeAll(bars, ctx);
    const keys = this.def.plots.map((p) => p.key);
    if (bars.length === this.n + 1 && this.n > 0) {
      // Finalise the bar that was forming, then snapshot.
      const s = cloneState(this.committed);
      this.def.step(s, bars[this.n - 1], this.params, ctx);
      this.committed = s;
      for (const k of keys) this.out[k].push(null);
    } else if (this.n === 0) {
      return this.computeAll(bars, ctx);
    }
    const s = cloneState(this.committed);
    const o = this.def.step(s, bars[bars.length - 1], this.params, ctx);
    for (const k of keys) this.out[k][bars.length - 1] = isNum(o[k]) ? o[k] : null;
    this.n = bars.length;
    this.status = this.warmupStatus(bars.length);
  }

  warmupStatus(have) {
    const need = this.def.warmup(this.params), stable = this.def.stable(this.params);
    if (have === 0) return { ok: false, message: 'Waiting for data.' }; // the chart itself says why
    if (have < need) return { ok: false, message: `Not enough history: needs ${need} bars, this market has ${have} on this timeframe. Try a shorter timeframe or shorter length.` };
    if (have < stable) return { ok: true, message: `Only ${have} bars; values settle after ~${stable}. Early values depend on the starting point.` };
    return { ok: true, message: '' };
  }

  valueAt(key, i) { const a = this.out[key]; return a && i >= 0 && i < a.length ? a[i] : null; }
}
