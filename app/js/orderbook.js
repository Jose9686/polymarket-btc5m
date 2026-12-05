// A live order book for one outcome token, kept from the CLOB WebSocket's `book`
// snapshots and `price_change` deltas (size is the new total at that level; 0 removes it).
// Polymarket has no order-book HISTORY endpoint, so book-based indicators only have
// values from the moment the chart was opened.

export class OrderBook {
  constructor() { this.bids = new Map(); this.asks = new Map(); this.lastTrade = null; this.ts = 0; }

  snapshot(bids, asks, ts) {
    this.bids = new Map(); this.asks = new Map();
    for (const l of bids || []) this.set('BUY', +l.price, +l.size);
    for (const l of asks || []) this.set('SELL', +l.price, +l.size);
    this.ts = ts || this.ts;
  }

  set(side, price, size) {
    const m = side === 'BUY' ? this.bids : this.asks;
    if (!Number.isFinite(price)) return;
    if (!size) m.delete(price); else m.set(price, size);
  }

  get bestBid() { let b = null; for (const p of this.bids.keys()) if (b === null || p > b) b = p; return b; }
  get bestAsk() { let a = null; for (const p of this.asks.keys()) if (a === null || p < a) a = p; return a; }
  get mid() { const b = this.bestBid, a = this.bestAsk; return b === null || a === null ? null : (a + b) / 2; }
  get spread() { const b = this.bestBid, a = this.bestAsk; return b === null || a === null ? null : a - b; }

  // The price Polymarket displays: the midpoint, or the last trade when the spread is wider than 10¢.
  get displayed() {
    const s = this.spread;
    if (s === null) return this.lastTrade;
    return s > 0.1 + 1e-9 && this.lastTrade !== null ? this.lastTrade : this.mid;
  }

  // Dollars resting within `range` of the mid on each side (price x size).
  depth(range) {
    const m = this.mid;
    if (m === null) return null;
    let bid = 0, ask = 0;
    for (const [p, s] of this.bids) if (p >= m - range - 1e-9) bid += p * s;
    for (const [p, s] of this.asks) if (p <= m + range + 1e-9) ask += p * s;
    return { bid, ask };
  }

  // Frozen copy of what the indicators read, attached to the forming bar.
  summary() {
    const bids = [...this.bids], asks = [...this.asks], mid = this.mid;
    return {
      bestBid: this.bestBid, bestAsk: this.bestAsk, spread: this.spread, mid, ts: this.ts,
      depth: (range) => {
        if (mid === null) return null;
        let bid = 0, ask = 0;
        for (const [p, s] of bids) if (p >= mid - range - 1e-9) bid += p * s;
        for (const [p, s] of asks) if (p <= mid + range + 1e-9) ask += p * s;
        return { bid, ask };
      },
    };
  }
}
