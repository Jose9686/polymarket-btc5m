// Strike metrics: node --test app/tests/strike.test.mjs
// Every expected number is worked out by hand from the tick list in the comment above it.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { StrikeTracker, strikeFromTicks, DEFINITIONS } from '../js/strike.js';
import { parseChainlink, ChainlinkFeed, isRetiredReply } from '../js/rtds.js';

const near = (a, b, eps = 1e-9, msg) => assert.ok(Math.abs(a - b) < eps, `${msg || ''} ${a} vs ${b}`);

// strike 100, band 5 bp -> lines 100.05 / 99.95. One tick a second from the open (t = 1000 s):
//   100.00 (at)  100.10 (above)  99.90 (below: cross 1, down)  100.00 (at: keeps "below")
//   100.20 (above: cross 2, up)  100.30
const START = 1000, TICKS = [100, 100.1, 99.9, 100, 100.2, 100.3];
function tracker(opts = {}) {
  const tr = new StrikeTracker({ start: START, end: START + 300, strike: 100, strikeSource: 'polymarket', bandBps: 5, lookbackSec: 0, ...opts });
  TICKS.forEach((p, i) => tr.push((START + i) * 1000, p));
  return tr;
}

test('strike crossings, last crossing, distance', () => {
  const m = tracker().metrics((START + 6) * 1000);
  assert.equal(m.crossings, 2, 'touching the strike is not a crossing');
  assert.deepEqual(m.lastCross, { ts: (START + 4) * 1000, dir: 1, price: 100.2 });
  near(m.distance, 0.3, 1e-9, 'distance $');
  near(m.distanceBps, 30, 1e-6, 'distance bp');
});

test('threshold crossings count each band line on its own', () => {
  // upper 100.05: 100(-) 100.1(+ x1) 99.9(- x2) 100(-) 100.2(+ x3) -> 3
  // lower 99.95:  100(+) 100.1(+) 99.9(- x1) 100(+ x2) 100.2(+)     -> 2
  const m = tracker().metrics((START + 6) * 1000);
  assert.deepEqual(m.lineCross, [3, 2]);
  assert.equal(m.thresholdCrossings, 5);
  near(m.lines[0], 100.05); near(m.lines[1], 99.95);
});

test('crossing frequency and zero-crossing rate', () => {
  const m = tracker().metrics((START + 6) * 1000);
  near(m.frequency, 20, 1e-9, '2 crossings in 6 s = 20 per minute');
  near(m.zcr, 2 / 5, 1e-12, '2 sign changes over 5 tick steps');
});

test('time above / below / at, each tick held until the next and the last until now', () => {
  // at 1 s, above 1 s, below 1 s, at 1 s, above 1 s, above until now (1 s)
  const m = tracker().metrics((START + 6) * 1000);
  assert.deepEqual(m.time, { above: 3000, below: 1000, at: 2000 });
  // metrics() does not change the tracker: asking twice gives the same answer
  assert.deepEqual(tracker().metrics((START + 6) * 1000).time, m.time);
});

test('trend metrics over the whole window', () => {
  // moves +0.1 -0.2 +0.1 +0.2 +0.1: 4 up, 1 down; same-as-previous 2 of 4 pairs; run 3 up
  const m = tracker().metrics((START + 6) * 1000);
  near(m.bias, 0.6); near(m.persistence, 0.5);
  assert.equal(m.run, 3); assert.equal(m.runDir, 1);
  near(m.efficiency, 0.3 / 0.7, 1e-9, 'net 0.3 over a path of 0.7');
  // least squares through (0,100) (1,100.1) (2,99.9) (3,100) (4,100.2) (5,100.3), computed independently
  const x = [0, 1, 2, 3, 4, 5], y = TICKS, n = 6, mx = 2.5, my = y.reduce((a, b) => a + b) / n;
  const sxy = x.reduce((a, xi, i) => a + (xi - mx) * (y[i] - my), 0), sxx = x.reduce((a, xi) => a + (xi - mx) ** 2, 0), syy = y.reduce((a, yi) => a + (yi - my) ** 2, 0);
  near(m.velocity, sxy / sxx, 1e-9, 'slope $/s');
  near(m.velocityBpsMin, (sxy / sxx / 100) * 1e4 * 60, 1e-6, 'bp/min of the strike');
  near(m.strength, (sxy * sxy) / (sxx * syy), 1e-9, 'R²');
  assert.equal(m.strengthDir, 1);
});

test('trend lookback: only recent ticks, anchored on the price standing when it began', () => {
  const tr = tracker({ lookbackSec: 2 });
  // now 1005 s, from 1003 s: ticks at 1003, 1004, 1005 -> 100, 100.2, 100.3
  let m = tr.metrics((START + 5) * 1000);
  assert.equal(m.trendTicks, 3); near(m.efficiency, 1); near(m.bias, 1); near(m.net, 0.3, 1e-9);
  // now 1005.5 s, from 1003.5 s: 1003 is the anchor (it was standing at 1003.5)
  m = tr.metrics((START + 5) * 1000 + 500);
  assert.equal(m.trendTicks, 3);
  // whole-window crossings are not affected by the lookback
  assert.equal(m.crossings, 2);
});

test('a strike that arrives after the ticks replays them', () => {
  const tr = new StrikeTracker({ start: START, end: START + 300, bandBps: 5, lookbackSec: 0 });
  TICKS.forEach((p, i) => tr.push((START + i) * 1000, p));
  assert.equal(tr.metrics((START + 6) * 1000).crossings, undefined, 'no strike, no strike metrics');
  tr.setStrike(100, 'open-tick');
  assert.deepEqual(tr.metrics((START + 6) * 1000), { ...tracker().metrics((START + 6) * 1000), strikeSource: 'open-tick' });
  tr.setBand(15); // lines 100.15 / 99.85: upper 100.1(-)..100.2(+ x1); lower never crossed
  assert.deepEqual(tr.metrics((START + 6) * 1000).lineCross, [1, 0]);
});

test('ticks outside the window, out of order or repeated are not counted; the clock stops at the end', () => {
  const tr = tracker();
  assert.equal(tr.push((START - 1) * 1000, 90), false, 'before the open');
  assert.equal(tr.push((START + 3) * 1000, 90), false, 'out of order');
  assert.equal(tr.push((START + 5) * 1000, 100.3), false, 'same tick again');
  assert.equal(tr.push((START + 301) * 1000, 90), false, 'after the close');
  const end = tr.metrics((START + 300) * 1000), later = tr.metrics((START + 900) * 1000);
  assert.deepEqual(later.time, end.time, 'time stops at the window end');
  assert.equal(later.ended, true);
  assert.equal(end.time.above + end.time.below + end.time.at, 300000);
});

test('strike from the ticks: the open second, else the first tick after (with how late)', () => {
  assert.deepEqual(strikeFromTicks([{ ts: 999900, price: 1 }, { ts: 1000400, price: 2 }], 1000), { price: 2, source: 'open-tick', ts: 1000400 });
  assert.deepEqual(strikeFromTicks([{ ts: 1002000, price: 3 }], 1000), { price: 3, source: 'first-tick', ts: 1002000, lateMs: 2000 });
  assert.equal(strikeFromTicks([{ ts: 999000, price: 3 }], 1000), null);
});

test('every metric the owner asked for has a definition', () => {
  for (const k of ['crossings', 'thresholds', 'frequency', 'zcr', 'timeSide', 'lastCross', 'distance', 'persistence', 'efficiency', 'velocity', 'bias', 'strength']) assert.ok(DEFINITIONS[k]?.length > 40, k);
});

test('RTDS Chainlink messages: one update or a batch', () => {
  assert.deepEqual(parseChainlink(JSON.stringify({ topic: 'crypto_prices_chainlink', type: 'update', timestamp: 1, payload: { symbol: 'btc/usd', timestamp: 1763380000000, value: 95123.45 } })),
    [{ symbol: 'btc/usd', ts: 1763380000000, price: 95123.45 }]);
  const batch = parseChainlink({ topic: 'crypto_prices_chainlink', payload: { symbol: 'btc/usd', data: [{ timestamp: 1763380001000, value: 2 }, { timestamp: 1763380000000, value: 1 }] } });
  assert.deepEqual(batch.map((x) => x.price), [1, 2], 'sorted by time');
  assert.deepEqual(parseChainlink('{"topic":"crypto_prices","payload":{"value":1,"timestamp":1}}'), [], 'not the Chainlink topic');
  assert.deepEqual(parseChainlink('not json'), []);
});

test('ChainlinkFeed subscribes like the trader-box recorder and hands on every tick at once', () => {
  const sockets = [];
  class FakeWS { constructor(url) { this.url = url; this.sent = []; this.readyState = 0; sockets.push(this); } send(m) { this.sent.push(m); } close() { this.readyState = 3; } }
  const got = [];
  const f = new ChainlinkFeed({ WebSocketImpl: FakeWS, onTick: (t) => got.push(t), now: () => 1763380000500 });
  f.subscribe('btc/usd');
  const ws = sockets[0];
  ws.readyState = 1; ws.onopen();
  assert.equal(ws.url, 'wss://ws-live-data.polymarket.com');
  assert.deepEqual(JSON.parse(ws.sent[0]), { action: 'subscribe', subscriptions: [{ topic: 'crypto_prices_chainlink', type: '*' }] });
  ws.onmessage({ data: JSON.stringify({ topic: 'crypto_prices_chainlink', payload: { symbol: 'btc/usd', timestamp: 1763380000000, value: 95000 } }) });
  ws.onmessage({ data: JSON.stringify({ topic: 'crypto_prices_chainlink', payload: { symbol: 'eth/usd', timestamp: 1763380000000, value: 3000 } }) });
  ws.onmessage({ data: JSON.stringify({ topic: 'crypto_prices_chainlink', payload: { timestamp: 1763380001000, value: 3001 } }) });
  assert.equal(got.length, 1, 'other symbols are ignored'); // a frame with no symbol could be any coin on the unfiltered feed
  assert.equal(got[0].price, 95000); assert.equal(got[0].recv - got[0].ts, 500, 'feed lag measured');
  assert.equal(f.ticks().length, 1);
  f.close();
});

test('ChainlinkFeed reconnects when the socket stays open but goes quiet (CL 309 s, 2026-11-20)', () => {
  const sockets = [], st = [];
  class FakeWS { constructor(url) { this.url = url; this.sent = []; this.readyState = 0; sockets.push(this); } send(m) { this.sent.push(m); } close() { this.readyState = 3; } }
  let t = 1763380000000;
  const f = new ChainlinkFeed({ WebSocketImpl: FakeWS, onTick: () => {}, onStatus: (s) => st.push(s.state), now: () => t, stallMs: 6000 });
  f.subscribe('btc/usd');
  sockets[0].readyState = 1; sockets[0].onopen();
  sockets[0].onmessage({ data: JSON.stringify({ topic: 'crypto_prices_chainlink', payload: { symbol: 'btc/usd', timestamp: t, value: 95000 } }) });
  t += 5000; f.checkStall(sockets[0]);
  assert.equal(sockets.length, 1, 'quiet for 5 s is fine');
  t += 2000; f.checkStall(sockets[0]);
  assert.equal(sockets.length, 2, 'quiet for 7 s: a fresh socket at once');
  assert.ok(st.includes('stalled'));
  assert.equal(sockets[0].readyState, 3, 'the silent socket is closed');
  sockets[1].readyState = 1; sockets[1].onopen();
  assert.deepEqual(JSON.parse(sockets[1].sent[0]).subscriptions[0].topic, 'crypto_prices_chainlink', 'and subscribed again');
  f.close();
});

// 2026-12-04 10:35Z, the owner: "i dont see the chart". RTDS answered the subscribe with a 400 "moved to PolyBolt" and went silent.
const MOVED = '{"body":{"message":"Price topics moved to PolyBolt (wss://ws-live-v2.polymarket.com/ws), please visit https://docs.polymarket.com/migrate/rtds-to-polybolt to learn more"},"statusCode":400}\n';

test('RTDS retired: the "moved to PolyBolt" reply marks the feed retired and Coinbase ticks draw the price', () => {
  assert.ok(isRetiredReply(MOVED.trim()));
  assert.ok(!isRetiredReply('{"topic":"crypto_prices_chainlink","payload":{}}'));
  const sockets = [], st = [], got = [];
  class FakeWS { constructor(url) { this.url = url; this.sent = []; this.readyState = 0; sockets.push(this); } send(m) { this.sent.push(m); } close() { this.readyState = 3; } }
  let t = 1796380000000;
  const f = new ChainlinkFeed({ WebSocketImpl: FakeWS, onTick: (x) => got.push(x), onStatus: (s) => st.push(s.state), now: () => t });
  f.subscribe('btc/usd');
  sockets[0].readyState = 1; sockets[0].onopen();
  sockets[0].onmessage({ data: MOVED.trim() });
  assert.ok(f.retired); assert.ok(st.includes('retired'));
  assert.equal(sockets[0].readyState, 3, 'the refused socket is closed, not hammered');
  assert.ok(f.fallback(t - 100, 92000));
  assert.equal(got.at(-1).src, 'coinbase'); assert.equal(f.ticks().at(-1).price, 92000);
  t += 100; assert.ok(!f.fallback(t - 50, 92001), 'at most one fallback point per 250 ms');
  t += 300; assert.ok(f.fallback(t - 50, 92002));
  assert.ok(!f.fallback(t - 5000, 91000), 'an older trade is not added');
  f.close();
});

test('fallback stays off while Chainlink ticks, and takes over after 5 s of silence', () => {
  const sockets = [], got = [];
  class FakeWS { constructor(url) { this.url = url; this.sent = []; this.readyState = 0; sockets.push(this); } send(m) { this.sent.push(m); } close() { this.readyState = 3; } }
  let t = 1796380000000;
  const f = new ChainlinkFeed({ WebSocketImpl: FakeWS, onTick: (x) => got.push(x), now: () => t, stallMs: 1e9 });
  f.subscribe('btc/usd');
  sockets[0].readyState = 1; sockets[0].onopen();
  sockets[0].onmessage({ data: JSON.stringify({ topic: 'crypto_prices_chainlink', payload: { symbol: 'btc/usd', timestamp: t - 1000, value: 95000 } }) });
  t += 2000; assert.ok(!f.fallback(t, 95010), 'Chainlink is live: never mixed');
  assert.ok(!f.usingFallback);
  t += 4000; assert.ok(f.fallback(t, 95020), 'silent 6 s: Coinbase draws');
  assert.ok(f.usingFallback);
  sockets[0].onmessage({ data: JSON.stringify({ topic: 'crypto_prices_chainlink', payload: { symbol: 'btc/usd', timestamp: t + 10, value: 95030 } }) });
  assert.ok(!f.usingFallback, 'a Chainlink tick takes over again');
  f.close();
});
