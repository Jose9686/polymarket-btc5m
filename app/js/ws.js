// Live feed from Polymarket's public CLOB market channel.
// wss://ws-subscriptions-clob.polymarket.com/ws/market, subscribe with {assets_ids, type:'market'}.
// Messages are normalized to:
//   {type:'book', asset, bids, asks, ts}
//   {type:'change', asset, side, price, size, bestBid, bestAsk, ts}   (size = new total at that level)
//   {type:'trade', asset, price, size, side, ts}
// The socket pings every 10 s, reconnects with capped exponential backoff, resubscribes,
// and reports each reconnect so the caller can refetch the gap from REST instead of guessing.

export const WS_URL = 'wss://ws-subscriptions-clob.polymarket.com/ws/market';

export function normalize(msg) {
  const out = [];
  const list = Array.isArray(msg) ? msg : [msg];
  for (const m of list) {
    if (!m || typeof m !== 'object') continue;
    const ts = m.timestamp ? Math.floor(+m.timestamp / (String(m.timestamp).length > 11 ? 1000 : 1)) : Math.floor(Date.now() / 1000);
    const tsMs = m.timestamp ? (String(m.timestamp).length > 11 ? +m.timestamp : +m.timestamp * 1000) : Date.now();
    switch (m.event_type) {
      case 'book':
        out.push({ type: 'book', asset: String(m.asset_id), bids: m.bids || m.buys || [], asks: m.asks || m.sells || [], ts, tsMs });
        break;
      case 'price_change':
        if (Array.isArray(m.price_changes)) {
          for (const c of m.price_changes) out.push({ type: 'change', asset: String(c.asset_id), side: c.side, price: +c.price, size: +c.size, bestBid: c.best_bid != null ? +c.best_bid : null, bestAsk: c.best_ask != null ? +c.best_ask : null, ts, tsMs });
        } else if (Array.isArray(m.changes)) { // older message shape
          for (const c of m.changes) out.push({ type: 'change', asset: String(m.asset_id), side: c.side, price: +c.price, size: +c.size, bestBid: null, bestAsk: null, ts, tsMs });
        }
        break;
      case 'last_trade_price':
        out.push({ type: 'trade', asset: String(m.asset_id), price: +m.price, size: +m.size, side: m.side, ts, tsMs });
        break;
      default:
    }
  }
  return out;
}

export class LiveFeed {
  constructor({ url = WS_URL, WebSocketImpl, onEvents, onStatus } = {}) {
    this.url = url;
    this.WS = WebSocketImpl || globalThis.WebSocket;
    this.onEvents = onEvents || (() => {});
    this.onStatus = onStatus || (() => {});
    this.assets = [];
    this.ws = null; this.attempt = 0; this.timer = null; this.ping = null; this.closed = true; this.everOpen = false;
  }

  subscribe(assets) {
    const same = assets.length === this.assets.length && assets.every((a) => this.assets.includes(a));
    this.assets = assets.slice();
    this.closed = false;
    if (same && this.ws && this.ws.readyState <= 1) return; // already live on these tokens (e.g. a timeframe change)
    this.everOpen = false; this.attempt = 0;
    clearTimeout(this.timer); clearInterval(this.ping);
    const old = this.ws; this.ws = null;
    if (old) { old.onclose = null; try { old.close(); } catch {} }
    this.open(); // new tokens: reopen at once, no backoff
  }

  open() {
    clearTimeout(this.timer);
    if (this.closed || !this.assets.length) return;
    let ws;
    try { ws = new this.WS(this.url); } catch (e) { return this.retry(); }
    this.ws = ws;
    this.onStatus({ state: 'connecting', attempt: this.attempt });
    ws.onopen = () => {
      if (ws !== this.ws) return;
      const reconnect = this.everOpen;
      this.everOpen = true; this.attempt = 0;
      ws.send(JSON.stringify({ assets_ids: this.assets, type: 'market' }));
      clearInterval(this.ping);
      this.ping = setInterval(() => { try { ws.send('PING'); } catch {} }, 10000);
      this.openedAt = Date.now();
      this.onStatus({ state: 'open', reconnect });
    };
    ws.onmessage = (ev) => {
      if (ws !== this.ws || typeof ev.data !== 'string' || ev.data === 'PONG') return;
      let m; try { m = JSON.parse(ev.data); } catch { return; }
      const evs = normalize(m).filter((e) => this.assets.includes(e.asset));
      if (evs.length) this.onEvents(evs);
    };
    ws.onclose = () => {
      if (ws !== this.ws) return;
      clearInterval(this.ping); this.ws = null;
      if (this.closed) { this.onStatus({ state: 'closed' }); return; }
      this.retry();
    };
    ws.onerror = () => { try { ws.close(); } catch {} };
  }

  // Open but silent: drop it and open a fresh one now (the caller reseeds the books on the reconnect).
  reconnectNow() {
    if (this.closed) return;
    clearTimeout(this.timer); clearInterval(this.ping);
    const old = this.ws; this.ws = null;
    if (old) { old.onclose = null; try { old.close(); } catch {} }
    this.onStatus({ state: 'stalled' });
    this.open();
  }

  retry() {
    this.ws = null;
    const delay = Math.min(30000, 500 * 2 ** this.attempt) * (0.75 + Math.random() * 0.5);
    this.attempt++;
    this.onStatus({ state: 'reconnecting', inMs: Math.round(delay), attempt: this.attempt });
    this.timer = setTimeout(() => this.open(), delay);
  }

  close() {
    this.closed = true; clearTimeout(this.timer); clearInterval(this.ping);
    const ws = this.ws; this.ws = null;
    if (ws) { ws.onclose = null; try { ws.close(); } catch {} }
    this.onStatus({ state: 'closed' });
  }
}
