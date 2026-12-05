import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { TargetWatcher, makeTarget } from '../js/targets.js';
import { OrderBook } from '../js/orderbook.js';
import { normalize, LiveFeed } from '../js/ws.js';
import { PolymarketAPI } from '../js/api.js';
import { MarketSession } from '../js/store.js';
import { tfById } from '../js/candles.js';

const TRADES = JSON.parse(readFileSync(new URL('./fixtures/fed_trades.json', import.meta.url)));
const TOKEN = TRADES[0].asset;
const COND = '0x876506d8b2bd7a0d3fa4fe18c024eee6e1dd81ee24c26795dadd6cfe4a7b5d0d';

test('a cross target fires on the exact tick that crosses, in either direction', () => {
  const hits = [];
  const w = new TargetWatcher((t, h) => hits.push([t.id, h.price, h.ts]));
  w.setTargets([makeTarget(0.6, { id: 'up' }), makeTarget(0.6, { id: 'bid', source: 'bid' })]);
  w.tick('last', 0.55, 1); w.tick('last', 0.59, 2);
  assert.equal(hits.length, 0);
  w.tick('last', 0.61, 3);
  assert.deepEqual(hits, [['up', 0.61, 3]]);
  w.tick('last', 0.55, 4); w.tick('last', 0.65, 5);
  assert.equal(hits.length, 1, 'fires once unless re-armed');
  w.tick('bid', 0.7, 6); w.tick('bid', 0.6, 7);
  assert.deepEqual(hits[1], ['bid', 0.6, 7], 'downward cross, landing exactly on the target');
});

test('re-arming targets fire on every crossing; level targets need to leave the zone first', () => {
  const hits = [];
  const w = new TargetWatcher((t, h) => hits.push([t.id, h.ts]));
  w.setTargets([makeTarget(0.5, { id: 'x', rearm: true }), makeTarget(0.5, { id: 'a', mode: 'above', rearm: true })]);
  [0.4, 0.6, 0.62, 0.4, 0.6].forEach((p, i) => w.tick('last', p, i));
  assert.deepEqual(hits, [['x', 1], ['a', 1], ['x', 3], ['x', 4], ['a', 4]]);
});

test('order book: deltas, spread, displayed price and depth', () => {
  const b = new OrderBook();
  b.snapshot([{ price: '0.40', size: '100' }, { price: '0.45', size: '50' }], [{ price: '0.47', size: '30' }, { price: '0.60', size: '10' }], 1);
  assert.equal(b.bestBid, 0.45); assert.equal(b.bestAsk, 0.47);
  assert.ok(Math.abs(b.displayed - 0.46) < 1e-12);
  const d = b.depth(0.05);
  assert.ok(Math.abs(d.bid - 0.45 * 50) < 1e-9, '0.40 is 6¢ below the 0.46 mid, outside 5¢'); assert.ok(Math.abs(d.ask - 0.47 * 30) < 1e-9);
  b.set('SELL', 0.47, 0); b.lastTrade = 0.5;
  assert.equal(b.bestAsk, 0.6);
  assert.equal(b.displayed, 0.5, 'spread 15¢ > 10¢: Polymarket shows the last trade');
});

test('WebSocket messages normalize (both price_change shapes, trades, books)', () => {
  const ev = normalize([
    { event_type: 'book', asset_id: '1', bids: [{ price: '0.4', size: '1' }], asks: [], timestamp: '1760000000123' },
    { event_type: 'price_change', market: '0x', price_changes: [{ asset_id: '1', price: '0.41', size: '5', side: 'BUY', best_bid: '0.41', best_ask: '0.43' }], timestamp: '1760000001000' },
    { event_type: 'price_change', asset_id: '2', changes: [{ price: '0.6', side: 'SELL', size: '0' }], timestamp: '1760000002000' },
    { event_type: 'last_trade_price', asset_id: '1', price: '0.42', size: '12.5', side: 'BUY', timestamp: '1760000003000' },
    { event_type: 'tick_size_change', asset_id: '1' },
  ]);
  assert.deepEqual(ev.map((e) => e.type), ['book', 'change', 'change', 'trade']);
  assert.equal(ev[0].ts, 1760000000);
  assert.equal(ev[1].bestAsk, 0.43);
  assert.equal(ev[2].asset, '2');
  assert.deepEqual([ev[3].price, ev[3].size, ev[3].tsMs], [0.42, 12.5, 1760000003000]);
});

class FakeWS {
  static all = [];
  constructor(url) { this.url = url; this.sent = []; this.readyState = 0; FakeWS.all.push(this); }
  send(m) { this.sent.push(m); }
  close() { this.readyState = 3; this.onclose?.(); }
  open() { this.readyState = 1; this.onopen?.(); }
  msg(o) { this.onmessage?.({ data: JSON.stringify(o) }); }
}

test('live feed subscribes, filters assets, reconnects and resubscribes', async () => {
  FakeWS.all = [];
  const got = [], status = [];
  const f = new LiveFeed({ WebSocketImpl: FakeWS, onEvents: (e) => got.push(...e), onStatus: (s) => status.push(s.state + (s.reconnect ? '+re' : '')) });
  f.subscribe(['1', '2']);
  FakeWS.all[0].open();
  assert.deepEqual(JSON.parse(FakeWS.all[0].sent[0]), { assets_ids: ['1', '2'], type: 'market' });
  FakeWS.all[0].msg({ event_type: 'last_trade_price', asset_id: '9', price: '0.1', size: '1' });
  FakeWS.all[0].msg({ event_type: 'last_trade_price', asset_id: '1', price: '0.1', size: '1' });
  assert.equal(got.length, 1, 'other assets are dropped');
  FakeWS.all[0].close(); // network drop
  assert.ok(status.includes('reconnecting'));
  await new Promise((r) => setTimeout(r, 900));
  assert.equal(FakeWS.all.length, 2);
  FakeWS.all[1].open();
  assert.ok(status.includes('open+re'), 'reconnect is reported so the gap is refetched');
  assert.equal(FakeWS.all[1].sent.length, 1);
  f.close();
});

// A fetch that answers from the real cached trades, recording every URL asked for.
function fakeFetch(log) {
  return async (url) => {
    log.push(url);
    const u = new URL(url, 'http://x');
    let body;
    if (u.pathname.endsWith('/trades')) {
      const off = +(u.searchParams.get('cursor') || 0), all = TRADES.slice().reverse();
      // newest first, in the Data API v2 envelope and field names; the cursor here is just the offset
      body = { data: all.slice(off, off + 500).map((t) => ({ timestamp: t.t, price: t.price, size: t.size, side: t.side, token_id: t.asset, transaction_hash: t.tx, condition_id: COND })),
        pagination: { has_more: off + 500 < all.length, next_cursor: off + 500 < all.length ? String(off + 500) : null } };
    } else if (u.pathname.endsWith('/prices-history')) {
      const a = +u.searchParams.get('startTs'), b = +u.searchParams.get('endTs');
      body = { history: TRADES.filter((t) => t.asset === u.searchParams.get('market') && t.t >= a && t.t <= b).map((t) => ({ t: t.t, p: t.price })) };
    } else body = [];
    return { ok: true, status: 200, json: async () => body, text: async () => '' };
  };
}

test('identical concurrent requests are made once, and finished chunks are cached', async () => {
  const log = [];
  const api = new PolymarketAPI({ fetchImpl: fakeFetch(log), now: () => TRADES.at(-1).t + 10 * 86400 });
  await Promise.all([api.historyChunk(TOKEN, 0, 100, 1), api.historyChunk(TOKEN, 0, 100, 1)]);
  await api.historyChunk(TOKEN, 0, 100, 1);
  assert.equal(log.length, 1);
});

test('a session loads the selected outcome token only, and switching disposes cleanly', async () => {
  const log = [];
  const now = TRADES.at(-1).t + 3600;
  const api = new PolymarketAPI({ fetchImpl: fakeFetch(log), now: () => now });
  const market = { conditionId: COND, tokens: [TOKEN, '999'], outcomes: ['Yes', 'No'], endTs: now + 86400, startTs: TRADES[0].t - 3600 };
  const s = new MarketSession({ api, market, outcomeIndex: 0, tf: tfById('15m'), now: () => now });
  let resets = 0; s.on('reset', () => resets++);
  await s.load();
  assert.ok(log.some((u) => u.includes(`prices-history?market=${TOKEN}`)));
  assert.ok(!log.some((u) => u.includes('prices-history?market=undefined')));
  assert.equal(s.bars.length, 47, 'same 47 fifteen-minute bars as the reference');
  assert.ok(s.bars.every((b) => b.volume !== null), 'trade history complete for this span');
  const vol = s.bars.reduce((a, b) => a + b.volume, 0), want = TRADES.reduce((a, t) => a + t.size, 0);
  assert.ok(Math.abs(vol - want) < 1e-6, `volume ${vol} = sum of real trade sizes ${want}`);
  assert.ok(resets >= 1);
  assert.match(s.statusText(), /less than 6 months/);
  // tick from the WebSocket on the forming bar
  let tail = 0; s.on('tail', () => tail++);
  const ticks = []; s.on('tick', (t) => ticks.push(t.source));
  s.applyLive([{ type: 'book', asset: TOKEN, bids: [{ price: '0.30', size: '10' }], asks: [{ price: '0.32', size: '10' }], ts: now, tsMs: now * 1000 }]);
  assert.equal(tail, 1);
  assert.deepEqual(ticks, ['bid', 'ask', 'mid', 'displayed']);
  assert.ok(Math.abs(s.bars.at(-1).close - 0.31) < 1e-12);
  assert.ok(s.bars.at(-1).book && Math.abs(s.bars.at(-1).book.spread - 0.02) < 1e-12);
  // the other outcome's ticks never move this outcome's price
  const before = s.bars.at(-1).close;
  s.applyLive([{ type: 'trade', asset: '999', price: 0.9, size: 1, ts: now, tsMs: now * 1000 }]);
  assert.equal(s.bars.at(-1).close, before);
  s.dispose();
  assert.equal(s.bars.length, 0);
  s.applyLive([{ type: 'trade', asset: TOKEN, price: 0.5, size: 1, ts: now, tsMs: now * 1000 }]);
  assert.equal(s.bars.length, 0, 'a disposed session ignores late events');
});

test('tick timeframe: one bar per real trade, live trades appended', async () => {
  const now = TRADES.at(-1).t + 60;
  const api = new PolymarketAPI({ fetchImpl: fakeFetch([]), now: () => now });
  const market = { conditionId: COND, tokens: [TOKEN, '999'], outcomes: ['Yes', 'No'], endTs: null, startTs: TRADES[0].t - 60 };
  const s = new MarketSession({ api, market, tf: tfById('tick'), now: () => now });
  await s.load();
  assert.equal(s.bars.length, TRADES.length);
  s.applyLive([{ type: 'trade', asset: TOKEN, price: 0.33, size: 4, side: 'BUY', ts: now, tsMs: now * 1000 }]);
  assert.equal(s.bars.length, TRADES.length + 1);
  assert.equal(s.availability().ohlc.ok, false);
  s.dispose();
});

// A recurring window that just opened: Polymarket has price samples but no trade yet.
function windowFetch({ trades = [], history = [], failTrades = false } = {}) {
  return async (url) => {
    const u = new URL(url, 'http://x');
    if (u.pathname.endsWith('/trades')) {
      if (failTrades) return { ok: false, status: 403, json: async () => ({}), text: async () => 'forbidden' };
      return { ok: true, status: 200, json: async () => trades, text: async () => '' };
    }
    if (u.pathname.endsWith('/prices-history')) {
      const a = +u.searchParams.get('startTs'), b = +u.searchParams.get('endTs');
      return { ok: true, status: 200, json: async () => ({ history: history.filter((h) => h.t >= a && h.t <= b) }), text: async () => '' };
    }
    return { ok: true, status: 200, json: async () => [], text: async () => '' };
  };
}
const W0 = 1762577100; // a 5-minute window start
const winMarket = { conditionId: COND, slug: `btc-updown-5m-${W0}`, tokens: ['111', '222'], outcomes: ['Up', 'Down'], endTs: W0 + 300, startTs: W0 - 86400 };

test('tick chart with no trades yet shows the price, then switches to trades on the first one', async () => {
  const now = W0 + 100;
  const history = [{ t: W0 - 600, p: 0.5 }, { t: W0, p: 0.51 }, { t: W0 + 60, p: 0.55 }];
  const api = new PolymarketAPI({ fetchImpl: windowFetch({ history }), now: () => now });
  const s = new MarketSession({ api, market: winMarket, tf: tfById('tick'), now: () => now });
  await s.load();
  assert.equal(s.tickPrices, true);
  assert.deepEqual(s.bars.map((b) => b.close), [0.51, 0.55], 'price points from the window open, not the day before');
  assert.ok(s.bars.every((b) => b.volume === null), 'no volume invented for price points');
  assert.match(s.statusText(), /No trades yet.*2 price points/);
  assert.match(s.availability().volume.reason, /No trades yet/);
  assert.equal(s.emptyMessage(), null);
  s.applyLive([{ type: 'book', asset: '111', bids: [{ price: '0.57', size: '10' }], asks: [{ price: '0.59', size: '10' }], ts: now, tsMs: now * 1000 }]);
  assert.equal(s.bars.length, 3); assert.ok(Math.abs(s.bars.at(-1).close - 0.58) < 1e-12);
  let resets = 0; s.on('reset', () => resets++);
  s.applyLive([{ type: 'trade', asset: '111', price: 0.6, size: 5, side: 'BUY', ts: now + 1, tsMs: (now + 1) * 1000 }]);
  assert.equal(s.tickPrices, false); assert.equal(resets, 1);
  assert.deepEqual(s.bars.map((b) => [b.close, b.volume]), [[0.6, 5]], 'only real trades once one exists');
  s.dispose();
});

test('a window with nothing yet says so in one sentence; a failed trades request is named, not called "no trades"', async () => {
  const now = W0 + 20;
  let api = new PolymarketAPI({ fetchImpl: windowFetch(), now: () => now });
  let s = new MarketSession({ api, market: winMarket, tf: tfById('tick'), now: () => now });
  await s.load();
  assert.equal(s.bars.length, 0);
  assert.match(s.emptyMessage(), /opened 20 s ago and has no trades yet/);
  s.dispose();

  api = new PolymarketAPI({ fetchImpl: windowFetch({ failTrades: true }), now: () => now });
  s = new MarketSession({ api, market: winMarket, tf: tfById('tick'), now: () => now });
  await s.load();
  assert.match(s.tradesError, /403/);
  assert.match(s.availability().volume.reason, /Could not load trades.*403/);
  assert.match(s.emptyMessage(), /Could not load trades.*403/);
  s.applyLive([{ type: 'trade', asset: '111', price: 0.4, size: 2, side: 'SELL', ts: now, tsMs: now * 1000 }]);
  assert.equal(s.bars.length, 1, 'live trades are charted even when the REST request failed');
  s.dispose();
});

test('a window that has not opened yet says when it opens', async () => {
  const now = W0 - 30;
  const api = new PolymarketAPI({ fetchImpl: windowFetch(), now: () => now });
  const s = new MarketSession({ api, market: winMarket, tf: tfById('tick'), now: () => now });
  await s.load();
  assert.match(s.emptyMessage(), /opens at \d\d:\d\d UTC/);
  s.dispose();
});

test('header prices: half a cent reads 0.5¢ beside 99.5¢', async () => {
  const { fmtQuote } = await import('../js/chart.js');
  assert.equal(fmtQuote(0.005), '0.5¢'); assert.equal(fmtQuote(0.995), '99.5¢'); assert.equal(fmtQuote(0.5), '50¢'); assert.equal(fmtQuote(0.0123), '1.23¢');
});
