// Streaming building blocks for indicators.
//
// Every stepper consumes one value per bar with next(x) and returns the output
// for that bar, or null while it is still warming up. Each stepper can clone()
// itself, which is what makes live updates incremental: the engine snapshots
// the state before the still-forming bar, and on every tick it restores that
// snapshot and steps the new bar only, instead of recomputing the history.
//
// null input means "no observation for this bar" (for example a volume bar
// outside the trade history we could fetch). A window that contains a null
// returns null; recursive averages hold their value and return null for that
// bar. Nothing is ever filled in.

export class Window {
  constructor(n) { this.n = n; this.buf = []; this.nulls = 0; }
  push(x) {
    this.buf.push(x);
    if (x === null) this.nulls++;
    if (this.buf.length > this.n) { if (this.buf.shift() === null) this.nulls--; }
  }
  full() { return this.buf.length === this.n && this.nulls === 0; }
  clone() { const w = new Window(this.n); w.buf = this.buf.slice(); w.nulls = this.nulls; return w; }
}

export class SMA {
  constructor(n) { this.n = n; this.w = new Window(n); this.sum = 0; }
  next(x) {
    if (this.w.buf.length === this.n) { const old = this.w.buf[0]; if (old !== null) this.sum -= old; }
    this.w.push(x);
    if (x !== null) this.sum += x;
    if (!this.w.full()) return null;
    // Re-sum every n steps to stop floating-point drift from accumulating.
    if (++this._k >= this.n) { this._k = 0; this.sum = this.w.buf.reduce((a, b) => a + b, 0); }
    return this.sum / this.n;
  }
  clone() { const s = new SMA(this.n); s.w = this.w.clone(); s.sum = this.sum; s._k = this._k; return s; }
}
SMA.prototype._k = 0;

// EMA seeded with the SMA of its first n inputs (TA-Lib / StockCharts convention).
export class EMA {
  constructor(n, alpha) { this.n = n; this.a = alpha ?? 2 / (n + 1); this.seed = new SMA(n); this.v = null; }
  next(x) {
    if (x === null) return null;
    if (this.v === null) { this.v = this.seed.next(x); return this.v; }
    this.v = this.a * x + (1 - this.a) * this.v;
    return this.v;
  }
  clone() { const e = new EMA(this.n, this.a); e.seed = this.seed.clone(); e.v = this.v; return e; }
}

// Wilder's smoothing (RMA): an EMA with alpha = 1/n, seeded with an SMA. Same as Pine's ta.rma.
export class RMA extends EMA {
  constructor(n) { super(n, 1 / n); }
  clone() { const e = new RMA(this.n); e.seed = this.seed.clone(); e.v = this.v; return e; }
}

export class WMA {
  constructor(n) { this.n = n; this.w = new Window(n); }
  next(x) {
    this.w.push(x);
    if (!this.w.full()) return null;
    let num = 0;
    for (let i = 0; i < this.n; i++) num += this.w.buf[i] * (i + 1);
    return num / (this.n * (this.n + 1) / 2);
  }
  clone() { const s = new WMA(this.n); s.w = this.w.clone(); return s; }
}

// Standard deviation over a window. sample=false is the population form
// (divide by n), which is what Bollinger Bands use.
export class StDev {
  constructor(n, sample = false) { this.n = n; this.sample = sample; this.w = new Window(n); }
  next(x) {
    this.w.push(x);
    if (!this.w.full()) return null;
    const b = this.w.buf, m = b.reduce((a, v) => a + v, 0) / this.n;
    let ss = 0;
    for (const v of b) ss += (v - m) * (v - m);
    return Math.sqrt(ss / (this.sample ? this.n - 1 : this.n));
  }
  clone() { const s = new StDev(this.n, this.sample); s.w = this.w.clone(); return s; }
}

// Highest / lowest over a window.
export class Extreme {
  constructor(n, fn) { this.n = n; this.fn = fn; this.w = new Window(n); }
  next(x) { this.w.push(x); return this.w.full() ? this.fn(...this.w.buf) : null; }
  clone() { const s = new Extreme(this.n, this.fn); s.w = this.w.clone(); return s; }
}

// Value n bars ago (n=0 is the current value).
export class Lag {
  constructor(n) { this.w = new Window(n + 1); }
  next(x) { this.w.push(x); return this.w.full() ? this.w.buf[0] : null; }
  clone() { const s = new Lag(this.w.n - 1); s.w = this.w.clone(); return s; }
}

// Deep-copy an indicator state object. Steppers clone themselves; plain data is copied.
export function cloneState(s) {
  if (s === null || typeof s !== 'object') return s;
  if (typeof s.clone === 'function') return s.clone();
  if (Array.isArray(s)) return s.map(cloneState);
  const o = {};
  for (const k of Object.keys(s)) o[k] = cloneState(s[k]);
  return o;
}

export const isNum = (x) => typeof x === 'number' && Number.isFinite(x);
