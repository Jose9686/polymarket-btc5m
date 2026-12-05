// Live Chainlink prices from Polymarket's real-time data socket (RTDS), the feed the crypto
// Up/Down windows settle on: wss://ws-live-data.polymarket.com, topic crypto_prices_chainlink,
// subscribed UNFILTERED and kept to our symbol here, the same as paper/poly5m_ticks.py on a second box (PR #370):
// measured on desk-server 2026-11-19, the {"symbol":"btc/usd"} filter sent one snapshot and then nothing.
// Every update is handed on as {ts (source time, ms), price, recv (ms)} the moment it arrives.
// Keeps the last 20 minutes of ticks per symbol, so a window that opens while the page is up
// already holds its first tick, and a 15-minute window opened mid-way can be replayed.

export const RTDS_URL = 'wss://ws-live-data.polymarket.com';
const KEEP_MS = 20 * 60 * 1000;
// The socket can stay open and stop sending (the owner's screen, 2026-11-20 06:57Z: "CL 309 s" with the dot open).
// No tick for our coin in STALL_MS = reconnect, no backoff for the first few.
export const STALL_MS = 6000;
// 2026-12-04: Polymarket retired RTDS price topics. The socket now answers the subscribe with
// {"body":{"message":"Price topics moved to PolyBolt (wss://ws-live-v2.polymarket.com/ws) ..."},"statusCode":400} and sends
// nothing more (measured from the owner's browser 10:45Z). PolyBolt needs CLOB API credentials plus a Chainlink API key for the
// Chainlink provider, which a public page cannot hold. So: a refused subscribe marks the feed RETIRED (retried every
// RETIRED_RETRY_MS in case it comes back), and fallback() lets the page feed Coinbase trades through the same path, so the
// price line, candles, strike ticks and model keep drawing. Fallback ticks carry src='coinbase'.
export const RETIRED_RETRY_MS = 10 * 60 * 1000;
export const FALLBACK_AFTER_MS = 5000; // no own Chainlink tick for this long = draw the fallback
const FALLBACK_EVERY_MS = 250; // Coinbase prints many trades a second; one point per quarter second is plenty
export function isRetiredReply(raw) {
  if (typeof raw !== 'string' || !raw.includes('statusCode')) return false;
  try { const m = JSON.parse(raw); return m && m.statusCode >= 400 && /PolyBolt|moved/i.test(String(m.body?.message || '')); } catch { return false; }
}
export const CHAINLINK_SUB = { action: 'subscribe', subscriptions: [{ topic: 'crypto_prices_chainlink', type: '*' }] };

const num = (x) => { const v = typeof x === 'string' ? parseFloat(x) : x; return Number.isFinite(v) ? v : null; };
const ms = (x) => { const v = num(x); return v === null ? null : v < 1e11 ? v * 1000 : v; };

// One RTDS message -> [{symbol, ts, price}]. Accepts a single update or a batch in payload.data.
export function parseChainlink(raw) {
  let m;
  try { m = typeof raw === 'string' ? JSON.parse(raw) : raw; } catch { return []; }
  if (!m || typeof m !== 'object' || !String(m.topic || '').includes('chainlink')) return [];
  const p = m.payload || {};
  const symbol = String(p.symbol || '').toLowerCase();
  const pts = Array.isArray(p.data) ? p.data : [p];
  const out = [];
  for (const x of pts) {
    const price = num(x.value ?? x.price), ts = ms(x.timestamp ?? m.timestamp);
    if (price !== null && ts !== null) out.push({ symbol: String(x.symbol || symbol).toLowerCase(), ts, price });
  }
  return out.sort((a, b) => a.ts - b.ts);
}

export class ChainlinkFeed {
  constructor({ url = RTDS_URL, WebSocketImpl, onTick, onStatus, now, stallMs = STALL_MS } = {}) {
    this.stallMs = stallMs; this.stalls = 0; this.watch = null; this.openedAt = 0;
    this.url = url; this.WS = WebSocketImpl || globalThis.WebSocket;
    this.onTick = onTick || (() => {}); this.onStatus = onStatus || (() => {});
    this.now = now || (() => Date.now());
    this.symbol = null; this.buf = new Map(); this.ws = null; this.attempt = 0; this.timer = null; this.ping = null; this.closed = true;
    this.lastRecv = null; this.lagMs = null;
    this.lastOwn = 0; this.retired = false; this.retiredMsg = null; this.lastFb = 0; this.usingFallback = false;
  }

  ticks(symbol = this.symbol) { return this.buf.get(symbol) || []; }

  subscribe(symbol) {
    symbol = String(symbol).toLowerCase();
    this.closed = false;
    if (symbol === this.symbol && this.ws && this.ws.readyState <= 1) return;
    this.symbol = symbol; this.attempt = 0;
    this.drop(); this.open();
  }

  drop() {
    clearTimeout(this.timer); clearInterval(this.ping); clearInterval(this.watch);
    const old = this.ws; this.ws = null;
    if (old) { old.onclose = null; try { old.close(); } catch {} }
  }

  open() {
    if (this.closed || !this.symbol) return;
    let ws;
    try { ws = new this.WS(this.url); } catch { return this.retry(); }
    this.ws = ws;
    this.onStatus({ state: 'connecting' });
    ws.onopen = () => {
      if (ws !== this.ws) return;
      this.attempt = 0;
      ws.send(JSON.stringify(CHAINLINK_SUB)); // no filter: every coin arrives, ingest() keeps ours
      clearInterval(this.ping);
      this.ping = setInterval(() => { try { ws.send('PING'); } catch {} }, 5000);
      this.openedAt = this.now();
      clearInterval(this.watch);
      this.watch = setInterval(() => this.checkStall(ws), 1000);
      this.onStatus({ state: 'open' });
    };
    ws.onmessage = (ev) => {
      if (ws !== this.ws || typeof ev.data !== 'string' || ev.data === 'PONG' || !ev.data.startsWith('{')) return;
      if (isRetiredReply(ev.data)) return this.retire(ev.data);
      this.retired = false;
      this.ingest(parseChainlink(ev.data));
    };
    ws.onclose = () => { if (ws !== this.ws) return; clearInterval(this.ping); clearInterval(this.watch); this.ws = null; if (!this.closed) this.retry(); else this.onStatus({ state: 'closed' }); };
    ws.onerror = () => { try { ws.close(); } catch {} };
  }

  retire(raw) {
    this.retired = true;
    try { this.retiredMsg = String(JSON.parse(raw).body.message); } catch { this.retiredMsg = 'refused'; }
    this.drop();
    this.onStatus({ state: 'retired', message: this.retiredMsg });
    this.timer = setTimeout(() => { this.attempt = 0; this.open(); }, RETIRED_RETRY_MS);
  }

  // A price from another source (the page passes Coinbase trades). Used only while Chainlink is retired or has said
  // nothing of ours for FALLBACK_AFTER_MS, so a live Chainlink feed is never mixed with it.
  fallback(ts, price, src = 'coinbase') {
    const recv = this.now();
    if (!this.symbol || !(this.retired || recv - this.lastOwn > FALLBACK_AFTER_MS)) { this.usingFallback = false; return false; }
    if (recv - this.lastFb < FALLBACK_EVERY_MS) return false;
    const b = this.buf.get(this.symbol) || [];
    const last = b[b.length - 1];
    if (!Number.isFinite(price) || !Number.isFinite(ts) || (last && ts <= last.ts)) return false;
    this.lastFb = recv; this.usingFallback = true;
    this.ingest([{ symbol: this.symbol, ts, price }], src);
    return true;
  }

  ingest(list, src = null) {
    const recv = this.now();
    for (const t of list) {
      if (t.symbol !== this.symbol) continue; // unfiltered feed: a frame without a symbol could be any coin
      const b = this.buf.get(this.symbol) || [];
      const last = b[b.length - 1];
      if (last && t.ts <= last.ts) {
        if (t.ts < last.ts && !b.some((x) => x.ts === t.ts)) { b.push({ ts: t.ts, price: t.price }); b.sort((x, y) => x.ts - y.ts); this.buf.set(this.symbol, b); this.onTick({ ts: t.ts, price: t.price, recv, late: true }); }
        continue;
      }
      b.push({ ts: t.ts, price: t.price });
      while (b.length && b[0].ts < recv - KEEP_MS) b.shift();
      this.buf.set(this.symbol, b);
      this.lastRecv = recv; this.lagMs = recv - t.ts;
      if (!src) { this.lastOwn = recv; this.stalls = 0; this.usingFallback = false; }
      this.onTick(src ? { ts: t.ts, price: t.price, recv, src } : { ts: t.ts, price: t.price, recv });
    }
  }

  // Open but silent for stallMs (since the open or the last tick of ours): drop it and open a fresh one.
  checkStall(ws) {
    if (ws !== this.ws || this.closed) return;
    const since = Math.max(this.openedAt, this.lastOwn || 0);
    if (this.now() - since < this.stallMs) return;
    this.stalls++;
    this.onStatus({ state: 'stalled', stalls: this.stalls });
    this.drop();
    if (this.stalls <= 3) this.open(); else this.retry(); // a feed that stays quiet backs off like a closed one
  }

  retry() {
    this.ws = null;
    const delay = Math.min(30000, 500 * 2 ** this.attempt) * (0.75 + Math.random() * 0.5);
    this.attempt++;
    this.onStatus({ state: 'reconnecting', inMs: Math.round(delay) });
    this.timer = setTimeout(() => this.open(), delay);
  }

  close() { this.closed = true; this.drop(); this.onStatus({ state: 'closed' }); }
}
