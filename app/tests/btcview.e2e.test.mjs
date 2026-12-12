// Browser test of the window view (btc.html): node --test app/tests/btcview.e2e.test.mjs
//
// One REAL window replayed on a fake clock: btc-updown-5m-1780540200 (2026-06-04 02:30 UTC) from
// research/btc5m_data/btc5m_odds.csv.gz. Real: its open / high / low / close (Coinbase 5-minute
// candle) and Polymarket's real Up price at minutes 0-4 (0.445, 0.64, 0.825, 0.965, 0.995), which
// becomes the book (mid +- 0.5c). SYNTHETIC: the per-second Chainlink path (open -> low at 60 s ->
// high at 240 s -> close, straight lines between) and the hour of 1-minute Coinbase candles behind
// the volatility (a seeded random walk, ~5 bp a minute). The cloud container cannot reach
// Polymarket, Chainlink or Coinbase, so nothing here is live.
import { test, before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdirSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
let chromium, devices;
try { ({ chromium, devices } = require('playwright')); } catch { chromium = null; }

const START = 1780540200, END = START + 300;
const OHLC = { open: 62918.01, high: 63365.22, low: 62817.15, close: 63199.51 };
const UP_BY_MIN = [0.445, 0.64, 0.825, 0.965, 0.995];
const SHOTS = process.env.SHOTS || join(tmpdir(), 'polychart-shots');
mkdirSync(SHOTS, { recursive: true });
const PORT = 19000 + Math.floor(Math.random() * 1000);

// Chainlink price at second s of the window (s < 0: flat at the open; s > 300: flat at the close)
function path(s) {
  const pts = [[0, OHLC.open], [60, OHLC.low], [240, OHLC.high], [300, OHLC.close]];
  if (s <= 0) return OHLC.open; if (s >= 300) return OHLC.close;
  for (let i = 1; i < pts.length; i++) if (s <= pts[i][0]) { const [a, pa] = pts[i - 1], [b, pb] = pts[i]; return pa + ((pb - pa) * (s - a)) / (b - a); }
}
function candles() { // newest first, like Coinbase; 90 one-minute candles ending at the window's open
  let x = 7, p = OHLC.open; const rnd = () => ((x = (x * 16807) % 2147483647) / 2147483647) - 0.5;
  const rows = [];
  for (let t = START - 60; t >= START - 90 * 60; t -= 60) { const c = p; p = p / Math.exp(rnd() * 2 * 0.0005 * Math.sqrt(3)); rows.push([t, Math.min(p, c), Math.max(p, c), p, c, 1]); }
  rows.unshift([START, OHLC.open, OHLC.open, OHLC.open, OHLC.open, 1]);
  return rows;
}
const tokens = (ts) => [`${ts}1`.padEnd(40, '1'), `${ts}2`.padEnd(40, '2')];
function upDownMarket(slug) {
  const ts = +slug.split('-').at(-1);
  return { id: slug, slug, question: `Bitcoin Up or Down - ${new Date(ts * 1000).toISOString().slice(11, 16)} UTC`, conditionId: `0x${ts.toString(16).padStart(64, '0')}`,
    outcomes: '["Up","Down"]', clobTokenIds: JSON.stringify(tokens(ts)), outcomePrices: '["0.5","0.5"]',
    startDate: new Date(ts * 1000).toISOString(), endDate: new Date((ts + 300) * 1000).toISOString(), active: true, closed: false, volume: '100', icon: '' };
}
const bookMsg = (asset, mid, ts) => ({ event_type: 'book', asset_id: asset, bids: [{ price: String(+(mid - 0.005).toFixed(3)), size: '500' }], asks: [{ price: String(+(mid + 0.005).toFixed(3)), size: '500' }], timestamp: String(ts) });

let srv, browser, page, clob = [], rtds = [], cb = [];
let US_BOOK_404 = false, US_NO_BID = false;
let US_BID = '0.6100', US_ASK = '0.6200'; // the app's Up bid in the market/slug mock
let ME = null; // a saved key + live trading, with orders recorded (the Follow test)
let JT_TODAY = null, JRN = null; // the server's journal (journal.py), for the daily loss limit and the Journal tab
let PATS_LIVE = { patterns: [], weights: {}, n: {}, min_n: 100 };
// what the server's prediction record (predlog.py summary) returns, for the Record tab
const PREDS = Object.fromEntries(['5m', '15m'].map((iv) => {
  const cps = iv === '5m' ? [60, 120, 180, 240] : [180, 360, 540, 720];
  const b = (start, n) => ({ start, n, model: [60, 70, 80, 90], model_n: [n, n, n, n], poly: [55, 65, 75, 95], brier: [0.2, 0.18, 0.12, 0.08], kalshi_same: [n, n] });
  return [iv, { iv, checkpoints: cps, n: 10, all: b(START - 36000, 10), hour: [b(START - 3600, 4), b(START - 7200, 6)], six: [b(START - 21600, 10)], day: [b(START - 86400, 10)],
    patterns: { trader1: { label: 'Bull flag', dir: 'Up', n: 12, hit: 58.3, model: 66.7, poly: 75, w: 0.3, gain: 0.001, active: false } },
    windows: [{ start: START - 900, strike: 62900, close: 62950, winner: 'Up', kalshi: 'Up', pUp: [0.6, 0.4, 0.7, 0.9], poly: [0.55, 0.6, 0.7, 0.95] }] }];
}));
before(async () => {
  if (!chromium) return;
  srv = spawn('python3', [new URL('../serve.py', import.meta.url).pathname, '--port', String(PORT), '--quiet', '--no-preds', '--cache-dir', join(tmpdir(), `bv-cache-${PORT}`)], { stdio: 'ignore' });
  for (let i = 0; i < 50; i++) { try { if ((await fetch(`http://127.0.0.1:${PORT}/healthz`)).ok) break; } catch {} await new Promise((r) => setTimeout(r, 100)); }
  browser = await chromium.launch();
});
after(async () => { await browser?.close(); srv?.kill(); });

async function newPage(opts, { clockSkewMs = 0, serverTime = null } = {}) {
  const ctx = await browser.newContext(opts);
  const p = await ctx.newPage();
  p.on('pageerror', (e) => { console.error('PAGE ERROR', e); throw e; });
  await p.clock.install({ time: (START - 5) * 1000 + clockSkewMs });
  await p.route('**/api/**', (route) => {
    const u = new URL(route.request().url()), q = u.searchParams;
    const json = (b) => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(b) });
    if (u.pathname === '/api/time') return serverTime ? json({ ms: serverTime() }) : route.fulfill({ status: 404, body: '{}' });
    if (u.pathname === '/api/gamma/markets') return json(q.getAll('slug').filter((s) => /^btc-updown-(5m|15m)-\d+$/.test(s)).map(upDownMarket));
    if (u.pathname === '/api/web/api/crypto/crypto-price') return json({ openPrice: q.get('eventStartTime') === new Date(START * 1000).toISOString().replace('.000', '') ? OHLC.open : null });
    if (u.pathname.startsWith('/api/coinbase/')) return json(candles());
    if (u.pathname === '/api/clob/book') return json({ bids: [], asks: [] });
    // Polymarket US (the owner's phone app): raw shapes as the gateway returned them on 2026-11-18
    const usM = u.pathname.match(/^\/api\/us\/v1\/market\/slug\/(cpc-btc-updown-(?:5m|15m)-[\d-]+z)$/);
    if (usM) {
      if (ME) ME.slug = usM[1];
      const d = usM[1].match(/(\d{4}-\d{2}-\d{2})-(\d{2})(\d{2})z$/), st = Date.parse(`${d[1]}T${d[2]}:${d[3]}:00Z`);
      return json({ market: { slug: usM[1], status: 'MARKET_STATUS_OPEN', bestBidQuote: US_NO_BID ? null : { px: { value: US_BID, currency: 'USD' }, qty: '10' }, bestAskQuote: { px: { value: US_ASK, currency: 'USD' }, qty: '10' }, assetPriceTerms: { indexSymbol: 'BRTI', windowStart: new Date(st).toISOString(), windowEnd: new Date(st + 300000).toISOString(), priceToBeat: { value: '62923.45', currency: 'USD' }, settlementPrice: st < START * 1000 ? null : { value: '63199.80', currency: 'USD' } } } });
    }
    if (US_BOOK_404 && /\/book$/.test(u.pathname) && u.pathname.startsWith('/api/us/')) return route.fulfill({ status: 404, contentType: 'application/json', body: '{"code":5}' });
    if (/^\/api\/us\/v1\/markets\/cpc-btc-updown-(5m|15m)-[\d-]+z\/book$/.test(u.pathname)) {
      return json({ marketData: { bids: US_NO_BID ? [] : [{ px: { value: '0.5800', currency: 'USD' }, qty: '5.1' }], offers: [{ px: { value: '0.5900', currency: 'USD' }, qty: '1472' }], state: 'MARKET_STATE_OPEN', transactTime: new Date().toISOString() } });
    }
    // Kalshi's 15-minute market (raw shape as the API returned it on 2026-11-19): same strike as the US target
    if (u.pathname === '/api/kalshi/markets' && q.get('series_ticker') === 'KXBTC15M') {
      const open = new Date(START * 1000).toISOString().replace('.000', '');
      return json({ markets: q.get('status') === 'open' ? [{ ticker: 'KXBTC15M-26JUN032245-45', open_time: open, close_time: new Date((START + 900) * 1000).toISOString().replace('.000', ''), floor_strike: 62923.45, yes_bid_dollars: '0.6100', yes_ask_dollars: '0.6300', status: 'active' }] : [] });
    }
    if (ME && u.pathname.startsWith('/api/me/')) {
      const path = u.pathname.slice(8), body = route.request().postDataJSON?.() || null;
      if (path === 'status') return json({ configured: true });
      if (path === 'trade-settings') return json({ live: true, max_usd: 10, min_edge: 1, sell_floor: 10, daily_loss: 0, slip: 3 });
      if (path === 'positions') return json({ positions: ME.pos && ME.slug ? { [ME.slug]: ME.pos } : {} });
      if (path === 'balance') return json({ balances: [{ buyingPower: '100' }] });
      if (path === 'quote') { ME.quotes.push(body); if (body.action === 'SELL') return json({ live: true, slug: body.slug, side: body.side, action: 'SELL', plan: { qty: 10, limit: Math.max(body.min_price ?? 0.01, 0.6), best: +US_BID, avg: +US_BID, usd: 10 * US_BID, levels: [], floor: body.min_price ?? 0.01 }, settings: { max_usd: 10 } }); const qty = Math.min(2, body.usd / 0.62); return json({ live: true, slug: body.slug, side: body.side, action: body.action, plan: { qty, limit: 0.65, best: 0.62, avg: 0.62, usd: qty * 0.62, fair: body.fair ?? null, levels: [] }, settings: { max_usd: 10 } }); }
      if (path === 'order') { ME.orders.push(body); if (body.action === 'SELL') { ME.pos = null; return json({ filled: body.qty, avg: +US_BID, usd: body.qty * US_BID, fee: 0.02 }); } return json({ filled: body.qty, avg: 0.62, usd: body.qty * 0.62, fee: 0.01 }); }
    }
    if (u.pathname === '/api/journal/today' && JT_TODAY) return json(JT_TODAY);
    if (u.pathname === '/api/journal' && JRN) return json({ ...JRN, book: q.get('book') });
    if (u.pathname === '/api/preds') return json(PREDS[q.get('iv')]);
    if (u.pathname === '/api/patterns') return json(PATS_LIVE);
    return route.fulfill({ status: 404, body: '{}' });
  });
  clob = []; rtds = []; cb = [];
  await p.routeWebSocket('wss://ws-subscriptions-clob.polymarket.com/ws/market', (ws) => { clob.push(ws); ws.onMessage((m) => { if (m === 'PING') ws.send('PONG'); }); });
  await p.routeWebSocket('wss://ws-live-data.polymarket.com', (ws) => { rtds.push(ws); ws.onMessage((m) => { if (m === 'PING') ws.send('PONG'); }); });
  await p.routeWebSocket('wss://ws-feed.exchange.coinbase.com', (ws) => { cb.push(ws); });
  return p;
}

// Advance the fake clock second by second, sending one Chainlink tick, one Coinbase trade and the
// minute's Polymarket book each second, like the live feeds.
async function play(p, from, to, onSec) {
  for (let s = from; s <= to; s++) {
    const ms = (START + s) * 1000, price = path(s);
    rtds.at(-1)?.send(JSON.stringify({ topic: 'crypto_prices_chainlink', type: 'update', timestamp: ms, payload: { symbol: 'btc/usd', timestamp: ms, value: price } }));
    cb.at(-1)?.send(JSON.stringify({ type: 'ticker', product_id: 'BTC-USD', price: String(price * 1.0002), time: new Date(ms).toISOString(), last_size: String((0.05 + ((s * 7919) % 13) * 0.1).toFixed(3)), side: path(s + 1) >= price ? 'buy' : 'sell' }));
    if (s >= 0 && s < 300) { const mid = UP_BY_MIN[Math.floor(s / 60)], [u, d] = tokens(START); clob.at(-1)?.send(JSON.stringify([bookMsg(u, mid, ms), bookMsg(d, 1 - mid, ms)])); }
    await p.clock.runFor(1000);
    if (onSec) await onSec(s);
  }
}
const text = (p, id) => p.$eval(`#${id}`, (e) => e.textContent);

test('replays a real window: strike, P(Up), Polymarket odds, gap flag, S2 signal, settlement', { skip: !chromium && 'playwright not installed' }, async () => {
  page = await newPage({ ...devices['iPhone 13'] });
  await page.goto(`http://127.0.0.1:${PORT}/btc.html`);
  await page.clock.runFor(500);
  await play(page, -4, 0);
  assert.equal(await text(page, 'win'), '02:30–02:35 UTC', 'rolled to the window that opened');
  const seen = { flag: null, s2: null, gaps: [] };
  await play(page, 1, 299, async (s) => {
    if (s % 15) return;
    const st = await page.evaluate(() => { const c = window.btcview.current(); return { pUp: c.mWeb?.pUp, poly: c.polyUp, gap: c.gap, strike: window.btcview.W.tracker.strike, src: window.btcview.W.tracker.strikeSource }; });
    seen.gaps.push({ s, ...st });
    const flagged = await page.$eval('#gapbox', (e) => e.classList.contains('flag'));
    if (st.gap) assert.equal(flagged, Math.abs(st.gap.gap) >= 5 || (flagged && Math.abs(st.gap.gap) >= 4), `flag at ${s}s matches |gap| ${st.gap.gap}`);
    if (flagged && !seen.flag) { seen.flag = { s, ...st }; await page.screenshot({ path: join(SHOTS, 'btcview-phone-gap.png') }); }
    const sig = await text(page, 'sig');
    if (!seen.s2 && /S2/.test(sig)) { seen.s2 = { s, sig, why: await text(page, 'sig-why'), banner: await text(page, 'bn-text'), sub: await text(page, 'bn-sub') }; await page.screenshot({ path: join(SHOTS, 'btcview-phone-s2.png') }); }
    if (s === 90) { seen.wait = { banner: await text(page, 'bn-text'), sub: await text(page, 'bn-sub') }; await page.screenshot({ path: join(SHOTS, 'btcview-phone-wait.png') }); }
    if (s === 240) seen.hold = await text(page, 'bn-text');
  });
  const g60 = seen.gaps.find((x) => x.s === 60);
  assert.equal(g60.strike, OHLC.open); assert.equal(g60.src, 'polymarket');
  assert.ok(Math.abs(g60.poly - 0.64) < 1e-9, 'Polymarket Up = the book mid of minute 1');
  assert.ok(Math.abs(g60.gap.gap - (g60.poly - g60.pUp) * 100) < 1e-9);
  assert.ok(seen.flag, 'a 5+ point gap was flagged');
  assert.equal(seen.wait.banner, 'WAIT');
  assert.equal(seen.s2.banner, 'BUY UP', 'the banner says BUY UP when the rule fires');
  assert.match(seen.s2.sub, /ask 97\.0¢ · fair \d+%/);
  assert.equal(seen.hold, 'HOLD UP', 'then HOLD UP');
  assert.equal(await page.$eval('.bv-odds', (e) => getComputedStyle(e).display), 'none', 'simple mode hides the numbers');
  assert.ok(seen.s2 && seen.s2.s >= 180 && seen.s2.s <= 270 && /HOLD UP \(S2\)/.test(seen.s2.sig), `S2 Up fired in minute 3 (${JSON.stringify(seen.s2)})`);
  await page.screenshot({ path: join(SHOTS, 'btcview-phone-late.png') });
  console.log('gap path', seen.gaps.map((x) => `${x.s}s P(Up) ${(x.pUp * 100).toFixed(0)} poly ${(x.poly * 100).toFixed(0)} gap ${x.gap?.gap.toFixed(1)}`).join(' | '));
  console.log('first flag', JSON.stringify(seen.flag), 'S2', JSON.stringify(seen.s2));
  // the close: roll to the next window and settle the gap log by Chainlink (closed Up)
  await play(page, 300, 306);
  assert.equal(await text(page, 'win'), '02:35–02:40 UTC');
  const log = await page.evaluate(() => window.btcview.gapLog());
  assert.ok(log.length >= 1 && log.every((r) => r.start === START && r.winner === 'Up'), JSON.stringify(log));
  assert.match(await text(page, 't-log'), /of 1 windows/);
  // the owner, 2026-11-18: "make a sign on the price and time when it closes and starts ... and verify the strike"
  await page.clock.runFor(6000);
  const marks = await page.evaluate(() => window.btcview.markers());
  assert.ok(marks.some((t) => /^02:30 start app \$62,923\.45 ✓/.test(t)), marks.join(' | '));
  assert.ok(marks.some((t) => /^02:35 close app \$63,199\.80 UP ✓$/.test(t)), marks.join(' | '));
  await page.screenshot({ path: join(SHOTS, 'btcview-phone-roll.png') });
  // one continuous chart: this window's strike stays drawn across 02:30-02:35 after the next window opens
  const segs = await page.evaluate(() => window.btcview.strikeSegs());
  assert.ok(segs.some((p) => p.time === START && p.value === OHLC.open) && segs.some((p) => p.time === START + 299 && p.value === OHLC.open), JSON.stringify(segs));
  await page.context().close();
});

test('desktop layout shows the whole table', { skip: !chromium && 'playwright not installed' }, async () => {
  page = await newPage({ viewport: { width: 1440, height: 900 } });
  await page.goto(`http://127.0.0.1:${PORT}/btc.html`);
  await page.clock.runFor(500);
  await play(page, -4, 200);
  await page.click('#details');
  assert.ok(await page.$eval('#t-prev', (e) => e.offsetParent !== null), 'extra rows visible on desktop');
  assert.notEqual(await text(page, 't-vol'), '—');
  await page.screenshot({ path: join(SHOTS, 'btcview-desktop.png') });
  await page.context().close();
});

test('the Key explains the page and closes', { skip: !chromium && 'playwright not installed' }, async () => {
  page = await newPage({ ...devices['iPhone 13'] });
  await page.goto(`http://127.0.0.1:${PORT}/btc.html`);
  await page.clock.runFor(500);
  assert.equal(await page.$eval('#key', (e) => e.hidden), true);
  await page.click('#keybtn');
  assert.equal(await page.$eval('#key', (e) => e.hidden), false);
  assert.match(await text(page, 'key'), /BUY UP.*Strike.*Up.*Down.*edge.*Delay/s);
  await page.screenshot({ path: join(SHOTS, 'btcview-phone-key.png') });
  await page.click('#keyclose');
  assert.equal(await page.$eval('#key', (e) => e.hidden), true);
  await page.context().close();
});

// the owner, 2026-11-18: "like 20 sec on the timer". A phone clock 20 s fast must not move the countdown.
test('a phone clock 20 s fast is corrected from the Chainlink timestamps', { skip: !chromium && 'playwright not installed' }, async () => {
  page = await newPage({ ...devices['iPhone 13'] }, { clockSkewMs: 20000 });
  await page.goto(`http://127.0.0.1:${PORT}/btc.html`);
  await page.clock.runFor(500);
  await play(page, -4, 30); // true time is now START + 31 s
  const off = await page.evaluate(() => window.btcview.CLOCK);
  assert.equal(off.src, 'chainlink');
  assert.ok(Math.abs(off.offset + 20000) < 1500, `offset ${off.offset}`);
  assert.equal(await text(page, 'win'), '02:30–02:35 UTC');
  const cd = await text(page, 'bn-cd'), [mm, ss] = cd.split(':').map(Number), left = mm * 60 + ss;
  assert.ok(Math.abs(left - 269) <= 2, `countdown ${cd}, want ~4:29`);
  assert.match(await text(page, 'lat'), /phone clock fast (19|20|21) s, fixed/);
  await page.context().close();
});

test('the server clock (/api/time) corrects the phone before any tick', { skip: !chromium && 'playwright not installed' }, async () => {
  const t0 = Date.now();
  page = await newPage({ ...devices['iPhone 13'] }, { clockSkewMs: -20000, serverTime: () => (START + 100) * 1000 + (Date.now() - t0) });
  await page.goto(`http://127.0.0.1:${PORT}/btc.html`);
  await page.clock.runFor(1000);
  const off = await page.evaluate(() => window.btcview.CLOCK);
  assert.equal(off.src, 'server');
  assert.equal(await text(page, 'win'), '02:30–02:35 UTC');
  await page.context().close();
});

// the owner, 2026-11-18: "i want a tab where i can see up and down for the odds".
test('Odds tab: Up and Down side by side, both lines; next window prefetched before the roll', { skip: !chromium && 'playwright not installed' }, async () => {
  page = await newPage({ ...devices['iPhone 13'] });
  await page.goto(`http://127.0.0.1:${PORT}/btc.html`);
  await page.clock.runFor(500);
  await play(page, -4, -1);
  assert.equal(await page.evaluate(() => window.btcview.W.next?.market.slug), `btc-updown-5m-${START}`, 'next window listed before it opens');
  await play(page, 0, 0);
  assert.equal(await page.evaluate(() => window.btcview.W.market?.slug), `btc-updown-5m-${START}`, 'market set the second the window opens');
  await play(page, 1, 70);
  await page.click('#tab-odds');
  await page.clock.runFor(300);
  assert.equal(await text(page, 'oc-up-px'), '64¢');
  assert.equal(await text(page, 'oc-down-px'), '36¢');
  assert.match(await text(page, 'oc-up-ba'), /bid 6[34](\.5)?¢ · ask 6[45](\.5)?¢/);
  assert.match(await text(page, 'oc-down-fair'), /fair \d+%/);
  assert.equal(await page.$eval('#chart-wrap', (e) => getComputedStyle(e).display), 'none');
  const pts = await page.evaluate(() => ({ up: window.btcview.perSec.poly.filter((x) => x.value != null).length, dn: window.btcview.perSec.polyDn.filter((x) => x.value != null).length }));
  assert.ok(pts.up > 60 && pts.dn > 60, JSON.stringify(pts));
  await page.screenshot({ path: join(SHOTS, 'btcview-phone-odds.png') });
  await page.click('#tab-chart');
  assert.notEqual(await page.$eval('#chart-wrap', (e) => getComputedStyle(e).display), 'none');
  await page.context().close();
});

// the owner, 2026-11-18: "cant we just connect with polymarket to verify the strike price and the seconds left".
// His app is Polymarket US: its target labels the strike line, its window end drives the countdown, its price sits beside ours.
test('Polymarket US (the phone app): target on the strike line, app price beside ours, countdown to its window end', { skip: !chromium && 'playwright not installed' }, async () => {
  page = await newPage({ ...devices['iPhone 13'] });
  await page.goto(`http://127.0.0.1:${PORT}/btc.html`);
  await page.clock.runFor(500);
  await play(page, -4, 12);
  const us = await page.evaluate(() => window.btcview.W.us);
  assert.equal(us.slug, `cpc-btc-updown-5m-${new Date(START * 1000).toISOString().slice(0, 10)}-${new Date(START * 1000).toISOString().slice(11, 16).replace(':', '')}z`);
  assert.equal(us.target, 62923.45);
  assert.equal(await page.evaluate(() => window.btcview.winEnd()), START + 300);
  // 2026-11-20: the app's ask (from the US market's own quotes, mock 0.61 / 0.62) is the big number (what the owner pays); polymarket.com's sits beside it as "web"
  assert.equal(await text(page, 'up-ask'), '62¢');
  assert.equal(await text(page, 'dn-ask'), '39¢');
  assert.match(await text(page, 'up-fair'), /^app ask · fair \d+% · web \d+¢$/);
  assert.equal(await page.evaluate(() => window.btcview.current().src), 'app', "fair value from the app's target, not polymarket.com's");
  // the owner: "make a big sign of what the price is" - the live Chainlink price, green above the strike, red below
  assert.match(await text(page, 'px-big'), /^\$6\d,\d{3}\.\d{2}$/);
  assert.match(await text(page, 'px-dist'), /^[▲▼] [+−]\$\d+\.\d{2} vs app target \$62,923\.45( \(Coinbase, gap not measured\))?$/);
  assert.match(await page.$eval('#px-big', (e) => e.className), /^(up|down)$/);
  assert.match(await text(page, 'px-cb'), /^Coinbase \$6\d,\d{3}\.\d{2}$/);
  assert.match(await text(page, 'px-win'), /^Likely (UP|DOWN) \d{2}%$/);
  const mk = await page.evaluate(() => window.btcview.W.openMk.text);
  assert.match(mk, /start app \$62,923\.45 ✓ · ours [+−]\d+/);
  await page.context().close();
});

// the owner, 2026-11-18: "tell me when to sell or buy". He types his side and price; the banner advises on it.
test("I'm in: the banner gives HOLD / SELL for the position he typed", { skip: !chromium && 'playwright not installed' }, async () => {
  page = await newPage({ ...devices['iPhone 13'] });
  await page.goto(`http://127.0.0.1:${PORT}/btc.html`);
  await page.clock.runFor(500);
  await play(page, -4, 10);
  await page.click('#mine-btn');
  await page.click('#mine-up');
  await page.fill('#mine-px', '50');
  await page.press('#mine-px', 'Enter');
  await play(page, 11, 14);
  assert.match(await text(page, 'bn-text'), /^(HOLD|SELL) UP$/);
  assert.match(await text(page, 'bn-sub'), /^your position · /);
  assert.match(await text(page, 'mine-info'), /^you: UP at 50¢ · now 61¢ \(\+11¢\)/); // the app's bid (the US market's quote, mock 0.61)
  await page.click('#mine-btn'); // Out
  await play(page, 15, 16);
  assert.doesNotMatch(await text(page, 'bn-sub'), /your position/);
  await page.context().close();
});

// the owner, 2026-11-19: "can the chart stay at least the last 15 min when i reload"
test('a reload keeps the last 15 minutes: candles, odds lines, markers and the strike', { skip: !chromium && 'playwright not installed' }, async () => {
  page = await newPage({ ...devices['iPhone 13'] });
  await page.goto(`http://127.0.0.1:${PORT}/btc.html`);
  await page.clock.runFor(500);
  await play(page, -4, 310);
  await page.clock.runFor(6000);
  const before = await page.evaluate(() => { window.btcview.saveHist(); const b = window.btcview; return { n: b.perSec.price.length, first: b.perSec.price[0].time, poly: b.perSec.poly.filter((x) => x.value != null).length, marks: b.markers() }; });
  assert.ok(before.n > 50 && before.poly > 200, JSON.stringify(before));
  await page.reload();
  await page.clock.runFor(500);
  const after = await page.evaluate(() => { const b = window.btcview; return { restored: b.restored, n: b.perSec.price.length, first: b.perSec.price[0]?.time, poly: b.perSec.poly.filter((x) => x.value != null).length, marks: b.markers(), segs: b.strikeSegs() }; });
  assert.ok(after.restored >= before.n - 1, `candles back after reload (${after.restored} of ${before.n})`);
  assert.equal(after.first, before.first);
  assert.ok(after.poly >= before.poly - 1, 'odds line back');
  assert.ok(after.marks.some((t) => /^02:35 close app \$63,199\.80 UP ✓$/.test(t)), after.marks.join(' | '));
  assert.equal(after.marks.filter((t) => /^02:35 start/.test(t)).length, 1, 'no second start marker for the window we reloaded in');
  assert.ok(after.segs.some((p) => p.time === START && p.value === OHLC.open), 'the old window strike is drawn again');
  // and the live feed carries on from there
  await play(page, 311, 320);
  assert.ok((await page.evaluate(() => window.btcview.perSec.price.at(-1).time)) >= START + 315);
  await page.screenshot({ path: join(SHOTS, 'btcview-phone-reload.png') });
  await page.context().close();
});

// the owner, 2026-11-19: "can you add like scrolls on the bottom and the top of the chart UI"
test('zoom bar on top and time scrollbar below move the chart; scrolling back is not undone by the next window', { skip: !chromium && 'playwright not installed' }, async () => {
  page = await newPage({ ...devices['iPhone 13'] });
  await page.goto(`http://127.0.0.1:${PORT}/btc.html`);
  await page.clock.runFor(500);
  await play(page, -4, 290);
  const vis = async () => { await page.clock.runFor(100); return page.evaluate(() => window.btcview.visible()); }; // the chart redraws on the (fake) next frame
  assert.equal(await page.$eval('#sc-live', (e) => e.classList.contains('on')), true);
  await page.click('#zoombar .zb[data-min="5"]');
  let v = await vis();
  assert.ok(Math.abs(v.to - v.from - 300) <= 6, JSON.stringify(v));
  // drag the scrollbar all the way left: the oldest data
  await page.$eval('#sc-range', (e) => { e.value = '0'; e.dispatchEvent(new Event('input')); e.dispatchEvent(new Event('change')); });
  v = await vis();
  const first = await page.evaluate(() => window.btcview.perSec.price[0].time);
  assert.ok(Math.abs(v.from - Math.min(first, START - 150)) <= 6, `scrolled to the start (${JSON.stringify(v)}, first ${first})`);
  assert.equal(await page.$eval('#sc-live', (e) => e.classList.contains('on')), false);
  assert.match(await text(page, 'sc-at'), /^\d\d:\d\d$/);
  await page.screenshot({ path: join(SHOTS, 'btcview-phone-scrolled.png') });
  // the next window opens: he stays where he scrolled
  await play(page, 291, 305);
  assert.equal(await text(page, 'win'), '02:35–02:40 UTC');
  const v2 = await vis();
  assert.ok(Math.abs(v2.from - v.from) <= 6, `not yanked back (${JSON.stringify(v)} -> ${JSON.stringify(v2)})`);
  // ▶ moves forward, Live goes back to now
  await page.click('#sc-fwd');
  assert.ok((await vis()).from > v2.from + 100);
  await page.click('#sc-live');
  const v3 = await vis();
  assert.ok(Math.abs(v3.to - (START + 600 + 5)) <= 6, JSON.stringify(v3));
  assert.equal(await page.$eval('#sc-live', (e) => e.classList.contains('on')), true);
  await page.click('#zoombar .zb[data-min="15"]');
  const v4 = await vis();
  assert.ok(Math.abs(v4.to - v4.from - Math.min(900, v3.to - first)) <= 6 && Math.abs(v4.to - v3.to) <= 6, JSON.stringify(v4)); // 15 minutes, or all there is
  await page.screenshot({ path: join(SHOTS, 'btcview-phone-zoom15.png') });
  await page.context().close();
});

// the owner, 2026-11-19: "do for the 15 min window as well" + "the 15 min kalshi strike and polymarket strike"
test('15m view: 15-minute window, both strikes, Kalshi Up line, no 5m buy rule', { skip: !chromium && 'playwright not installed' }, async () => {
  page = await newPage({ ...devices['iPhone 13'] });
  await page.goto(`http://127.0.0.1:${PORT}/btc.html?iv=15m`);
  await page.clock.runFor(500);
  await play(page, -4, 200);
  assert.equal(await text(page, 'title'), 'Bitcoin 15m');
  assert.equal(await text(page, 'win'), '02:30–02:45 UTC');
  assert.equal(await page.$eval('#iv-15m', (e) => e.classList.contains('on')), true);
  assert.match(await text(page, 'px-kal'), /^Kalshi strike \$62,923\.45 · same as your app · polymarket\.com \$62,918\.01 \(−\$5\.44\) · Up 61¢\/63¢$/);
  const kal = await page.evaluate(() => window.btcview.perSec.kal.filter((x) => x.value != null).length);
  assert.ok(kal > 100, `Kalshi Up line drawn (${kal} points)`);
  assert.match(await text(page, 'bn-sub'), /no buy rule for 15-minute windows/);
  assert.match(await text(page, 'cd'), /^1[0-1]:\d\d$/, 'about 11 minutes left');
  await page.screenshot({ path: join(SHOTS, 'btcview-phone-15m.png') });
  await page.click('#tab-odds');
  await page.clock.runFor(500);
  await page.screenshot({ path: join(SHOTS, 'btcview-phone-15m-odds.png') });
  await page.context().close();
});

// the owner, 2026-11-19: "track your predictions and how it turns over by window by hour and by 6 and by day ... for both"
test('Record tab shows the scored predictions for 5m and 15m, by window, hour, 6 hours and day', { skip: !chromium && 'playwright not installed' }, async () => {
  page = await newPage({ ...devices['iPhone 13'] });
  await page.goto(`http://127.0.0.1:${PORT}/btc.html`);
  await page.clock.runFor(500);
  await page.click('#tab-rec');
  await page.clock.runFor(500);
  assert.equal(await page.$eval('#recview', (e) => e.hidden), false);
  assert.equal(await page.$eval('#chart-wrap', (e) => getComputedStyle(e).display), 'none');
  const r5 = await text(page, 'rec-5m'), r15 = await text(page, 'rec-15m');
  assert.match(r5, /5m windows.*picked the winner 60 · 70 · 80 · 90% of 10 windows \(at 1m · 2m · 3m · 4m\)\. Polymarket's favourite: 55 · 65 · 75 · 95%/s);
  assert.match(r15, /15m windows.*at 3m · 6m · 9m · 12m.*Kalshi had the same result in 10 of 10/s);
  assert.match(await page.$eval('#rec-5m table', (e) => e.innerText), /UP\s+✓✗✓✓\s+✓✓✓✓/);
  await page.screenshot({ path: join(SHOTS, 'btcview-phone-record.png') });
  await page.click('.rec-pick button[data-by="hour"]');
  assert.equal(await page.$$eval('#rec-5m table:first-of-type tr', (e) => e.length), 3);
  await page.click('.rec-pick button[data-by="six"]');
  await page.click('.rec-pick button[data-by="day"]');
  assert.match(await page.$eval('#rec-15m table', (e) => e.innerText), /10\s+60 · 70 · 80 · 90\s+55 · 65 · 75 · 95/);
  await page.click('#tab-chart');
  assert.equal(await page.$eval('#recview', (e) => e.hidden), true);
  await page.context().close();
});

// the owner, 2026-11-19: "make sure the price chart is up to date as fast as we can"
test('live line: the chart moves on every Coinbase trade, at Chainlink level, ahead of the next Chainlink tick', { skip: !chromium && 'playwright not installed' }, async () => {
  page = await newPage({ ...devices['iPhone 13'] });
  await page.goto(`http://127.0.0.1:${PORT}/btc.html`);
  await page.clock.runFor(500);
  await play(page, -4, 30);
  const basis = await page.evaluate(() => window.btcview.LIVE.basis);
  const want = path(30) - path(30) * 1.0002;
  assert.ok(Math.abs(basis - want) < 3, `gap Chainlink - Coinbase measured (${basis} vs ${want})`);
  // three Coinbase trades in the next 3 seconds, no Chainlink tick yet (Chainlink is ~1.5 s behind)
  for (const [k, px] of [[1, 63000], [2, 63010], [3, 63020]]) {
    cb.at(-1).send(JSON.stringify({ type: 'ticker', product_id: 'BTC-USD', price: String(px), time: new Date((START + 30 + k) * 1000).toISOString() }));
    await page.clock.runFor(1000);
  }
  const st = await page.evaluate(() => ({ clSec: window.btcview.LIVE.clSec, pts: window.btcview.LIVE.pts }));
  const last = st.pts.at(-1);
  assert.equal(last.time, START + 33, 'the live line reaches the newest trade');
  assert.ok(Math.abs(last.value - (63020 + basis)) < 0.01, JSON.stringify(last));
  assert.ok(st.clSec <= START + 30 && st.pts[0].time === st.clSec, 'it starts at the last Chainlink tick');
  // the next Chainlink tick takes over the seconds it covers
  await play(page, 31, 32);
  const st2 = await page.evaluate(() => window.btcview.LIVE.pts.map((p) => p.time));
  assert.equal(st2[0], START + 32);
  await page.context().close();
});

// the owner, 2026-12-04 10:39Z: "i dont see the chart". Polymarket retired RTDS price topics: the subscribe gets a 400 "moved to
// PolyBolt" and nothing else. The price must still draw, from Coinbase.
test('Chainlink retired by Polymarket: price candles and the live line draw from Coinbase', { skip: !chromium && 'playwright not installed' }, async () => {
  page = await newPage({ ...devices['iPhone 13'] });
  await page.goto(`http://127.0.0.1:${PORT}/btc.html`);
  await page.clock.runFor(500);
  rtds.at(-1).send('{"body":{"message":"Price topics moved to PolyBolt (wss://ws-live-v2.polymarket.com/ws), please visit https://docs.polymarket.com/migrate/rtds-to-polybolt to learn more"},"statusCode":400}');
  await page.clock.runFor(200);
  const before = await page.evaluate(() => window.btcview.perSec.price.length);
  for (let s = -4; s <= 20; s++) {
    cb.at(-1).send(JSON.stringify({ type: 'ticker', product_id: 'BTC-USD', price: String(path(s)), time: new Date((START + s) * 1000).toISOString() }));
    await page.clock.runFor(1000);
  }
  const st = await page.evaluate(() => ({ retired: window.btcview.cl.retired, fb: window.btcview.cl.usingFallback, candles: window.btcview.perSec.price.length, live: window.btcview.LIVE.pts.length, last: window.btcview.cl.ticks().at(-1), feeds: document.getElementById('feeds').textContent }));
  assert.ok(st.retired && st.fb, JSON.stringify(st));
  assert.ok(st.candles > before + 3, `price candles drawn (${before} -> ${st.candles})`);
  assert.ok(st.live >= 1, 'live line drawn');
  assert.equal(st.last.price, path(20));
  assert.match(st.feeds, /retired by Polymarket/);
  await page.screenshot({ path: join(SHOTS, 'btcview-chainlink-retired.png') });
  await page.context().close();
});

// the owner, 2026-12-07: short-timeframe indicators behind chips, and "can i have the option to close the odds chart"
test('indicator chips: defaults, panes come and go, the odds chart closes and comes back, all remembered', { skip: !chromium && 'playwright not installed' }, async () => {
  page = await newPage({ viewport: { width: 1100, height: 900 } });
  const errs = []; page.on('pageerror', (e) => errs.push(String(e)));
  await page.goto(`http://127.0.0.1:${PORT}/btc.html`);
  await page.clock.runFor(500);
  await play(page, -4, 90);
  const st = () => page.evaluate(() => ({ ind: window.btcview.ind(), panes: window.btcview.panes(), n: window.btcview.taTrades(), lg: document.getElementById('lg-ind').textContent, noodds: document.body.classList.contains('noodds') }));
  let s = await st();
  assert.deepEqual(Object.keys(s.ind).filter((k) => s.ind[k]).sort(), ['avwap', 'ema', 'odds', 'orng', 'rsi'], 'a few on by default');
  assert.equal(s.panes, 3, 'price + odds + RSI');
  assert.ok(s.n > 50, `Coinbase trades with size kept: ${s.n}`);
  assert.match(s.lg, /9\/21 EMA.*VWAP from window start.*opening range.*guide/);
  await page.click('#indbar .zb[data-ind="macd"]'); await page.click('#indbar .zb[data-ind="cvd"]'); await page.clock.runFor(1200);
  assert.equal((await st()).panes, 5);
  await page.click('#indbar .zb[data-ind="odds"]'); await page.clock.runFor(1200);
  s = await st();
  assert.equal(s.panes, 4, 'odds pane closed, RSI/MACD/CVD stay'); assert.equal(s.noodds, true);
  await page.locator('#chart-wrap').screenshot({ path: join(SHOTS, 'btcview-ind-noodds.png') });
  await page.reload(); await page.clock.runFor(500); await play(page, 91, 95);
  s = await st(); assert.equal(s.ind.odds, false, 'remembered'); assert.equal(s.panes, 4);
  await page.click('#indbar .zb[data-ind="odds"]'); await page.clock.runFor(1200);
  s = await st(); assert.equal(s.panes, 5); assert.equal(s.noodds, false);
  for (const k of ['macd', 'cvd', 'rsi']) await page.click(`#indbar .zb[data-ind="${k}"]`);
  await page.clock.runFor(1200);
  assert.equal((await st()).panes, 2, 'price + odds');
  assert.deepEqual(errs, []);
  await page.evaluate(() => localStorage.removeItem('polychart.btcview.ind.v1'));
});

// the owner, 2026-12-04: "5m 1m 30 sec 15 sec 1 sec and tick by tick ... I want the candles to be like that on my chart"
test('candle timeframe bar: tick, 1s, 15s, 30s, 1m, 5m rebuild the same prices, and the pick survives a reload', { skip: !chromium && 'playwright not installed' }, async () => {
  page = await newPage({ ...devices['iPhone 13'] });
  await page.goto(`http://127.0.0.1:${PORT}/btc.html`);
  await page.clock.runFor(500);
  await play(page, -4, 70);
  const seen = {};
  for (const tf of [0, 1, 15, 30, 60, 300, 5]) {
    await page.click(`#tfbar .zb[data-tf="${tf}"]`);
    await page.clock.runFor(200);
    seen[tf] = await page.evaluate(() => { const c = window.btcview.perSec.price; return { n: c.length, first: c[0]?.time, last: c.at(-1), lg: document.getElementById('lg-candle').textContent, on: document.querySelector('#tfbar .zb.on')?.dataset.tf }; });
    assert.equal(+seen[tf].on, tf);
  }
  const lastPx = seen[5].last.close;
  for (const tf of [0, 1, 15, 30, 60, 300]) assert.equal(seen[tf].last.close, lastPx, `tf ${tf}: last close is the last price`);
  assert.ok(seen[0].n >= seen[1].n && seen[1].n >= 70, `tick by tick: one bar per distinct tick (${seen[0].n}), 1s: one per second (${seen[1].n})`);
  assert.ok(seen[15].n <= 7 && seen[30].n <= 4, JSON.stringify({ s15: seen[15].n, s30: seen[30].n }));
  assert.ok(seen[300].n < seen[60].n && seen[300].first % 300 === 0 && seen[60].first % 60 === 0, 'minute charts also hold Coinbase minutes from before the page opened');
  assert.match(seen[0].lg, /tick by tick/); assert.match(seen[300].lg, /5m candles/);
  // acceleration is drawn ON the candles (the owner, 2026-12-07): no separate pane, a projected path ahead of the last candle, and the
  // legend always says it is a guide and shows its live hit rate
  const spd = await page.evaluate(() => ({ lg: document.getElementById('lg-speed').textContent, note: document.querySelector('.bv-legend.spd').textContent, shown: getComputedStyle(document.querySelector('.bv-legend.spd')).display, proj: window.btcview.proj(), panes: window.btcview.panes() }));
  assert.match(spd.lg, /^speed [+−]\$\d+\.\d\d\/s · (rising|falling|flat)/, spd.lg);
  assert.match(spd.lg, /guide right .*coin flip = 50%/, spd.lg);
  assert.match(spd.note, /guide, not a signal/); assert.notEqual(spd.shown, 'none', 'shown in simple mode too');
  assert.equal(spd.panes, 3, 'price + odds + RSI 7 (on by default); the speed pane is gone');
  assert.ok(spd.proj.path > 1, `projected path drawn on the price pane: ${JSON.stringify(spd.proj)}`);
  await page.click('#tfbar .zb[data-tf="15"]');
  await play(page, 71, 75);
  const st = await page.evaluate(() => window.btcview.perSec.price.at(-1));
  assert.equal(st.time % 15, 0, 'live ticks keep building 15 s candles');
  await page.locator('#chart-wrap').screenshot({ path: join(SHOTS, 'btcview-tf-15s.png') });
  await page.evaluate(() => window.btcview.saveHist());
  await page.reload(); await page.clock.runFor(500);
  const after = await page.evaluate(() => ({ on: document.querySelector('#tfbar .zb.on')?.dataset.tf, n: window.btcview.perSec.price.length, t: window.btcview.perSec.price.at(-1)?.time }));
  assert.equal(after.on, '15'); assert.ok(after.n >= 5 && after.t % 15 === 0, JSON.stringify(after));
  await page.context().close();
});

// the owner, 2026-11-19: chart patterns, "add it to your best guess like the percentage"
test('chart patterns: marker on the chart, shown under the price, counted in Likely only once proven', { skip: !chromium && 'playwright not installed' }, async () => {
  PATS_LIVE = { patterns: [{ t: START + 60, name: 'trader1', label: 'Bull flag', dir: 'Up', price: 62900 }], weights: {}, n: { trader1: 12 }, min_n: 100 };
  page = await newPage({ ...devices['iPhone 13'] });
  await page.goto(`http://127.0.0.1:${PORT}/btc.html`);
  await page.clock.runFor(500);
  await play(page, -4, 70);
  await page.clock.runFor(5000);
  assert.ok((await page.evaluate(() => window.btcview.markers())).includes('Bull flag ↑'));
  assert.equal(await text(page, 'px-pat'), 'Pattern: Bull flag ↑ at 02:31 · not counted yet: unproven (12 of 100 scored)');
  const base = await page.evaluate(() => window.btcview.current().m.pUp);
  // once the record earns it a weight, it moves the Likely %
  PATS_LIVE = { ...PATS_LIVE, weights: { trader1: 0.8 }, n: { trader1: 140 } };
  await page.clock.runFor(5500);
  await play(page, 71, 72);
  const st = await page.evaluate(() => ({ adj: window.btcview.patternNow().adj, m: window.btcview.current().m.pUp }));
  assert.ok(st.adj > st.m, JSON.stringify(st));
  assert.match(await text(page, 'px-pat'), /^Pattern: Bull flag ↑ at 02:31 · counted in Likely: \+\d+ pts$/);
  const pct = Math.round(Math.max(st.adj, 1 - st.adj) * 100);
  assert.match(await text(page, 'px-win'), new RegExp(`^Likely (UP|DOWN) ${Math.min(pct, 99)}%$`));
  await page.screenshot({ path: join(SHOTS, 'btcview-phone-pattern.png') });
  // the Record tab scores it
  await page.click('#tab-rec');
  await page.clock.runFor(500);
  assert.match(await page.$eval('#rec-5m', (e) => e.innerText), /Chart patterns[\s\S]*Bull flag ↑\s+12\s+58\.3%\s+66\.7%\s+75%\s+not yet \(12\/100\)/);
  PATS_LIVE = { patterns: [], weights: {}, n: {}, min_n: 100 };
  await page.context().close();
});

// the owner, 2026-11-20: "your prediction for the whole window like the beginning of the window til the end" + "predict the next window"
test('whole-window forecast: the open cone stays on the chart; the next window is called a coin flip, with its record', { skip: !chromium && 'playwright not installed' }, async () => {
  PATS_LIVE = { patterns: [], weights: {}, n: {}, min_n: 100, open: { at: 3, pUp: 0.52 },
    next: { start: START + 300, pUp: 0.4954, k: 1, same: 0.4954, n: 52645, side: 'Up' },
    forecasts: { pre: { n: 40, called: 40, hit: 52.5, brier: 0.2497 }, open: { n: 40, called: 38, hit: 55.3, brier: 0.248 } } };
  page = await newPage({ ...devices['iPhone 13'] });
  await page.goto(`http://127.0.0.1:${PORT}/btc.html`);
  await page.clock.runFor(500);
  await play(page, -4, 70);
  await page.clock.runFor(5500);
  await play(page, 71, 72);
  const fc = await text(page, 'px-fc');
  assert.match(fc, /^Whole window: at open UP 52% → now (UP|DOWN) \d+% · close 68% range \$[\d,]+–\$[\d,]+ \(white dashes\) · record 55\.3% of 38/, fc);
  assert.match(fc, /Next window 02:35: DOWN 50\.5% · coin flip: the same result came up 49\.5% of 52,645 windows · record 52\.5% of 40$/, fc);
  await page.screenshot({ path: join(SHOTS, 'btcview-phone-forecast.png') });
  PATS_LIVE = { patterns: [], weights: {}, n: {}, min_n: 100 };
  await page.context().close();
});

// the owner, 2026-11-19: "can you add a zoom in and zoom out"
test('zoom: + / − on time, ↕+ / ↕− on price, kept by Live, a reload and the next window', { skip: !chromium && 'playwright not installed' }, async () => {
  page = await newPage({ ...devices['iPhone 13'] });
  await page.goto(`http://127.0.0.1:${PORT}/btc.html`);
  await page.clock.runFor(500);
  await play(page, -4, 200);
  const vis = async () => { await page.clock.runFor(100); return page.evaluate(() => window.btcview.visible()); };
  const pr = async () => { await page.clock.runFor(100); return page.evaluate(() => window.btcview.priceRange()); };
  const v0 = await vis();
  await page.click('#tz-in');
  const v1 = await vis();
  const nowS = await page.evaluate(() => (Date.now() + window.btcview.CLOCK.offset) / 1000);
  assert.ok(Math.abs((v1.to - v1.from) - (v0.to - v0.from) / 2) <= 6 && v1.from < nowS && nowS < v1.to && v1.to - nowS < 0.3 * (v1.to - v1.from), `zoomed in, now near the right edge: ${nowS} ${JSON.stringify(v0)} -> ${JSON.stringify(v1)}`);
  await page.click('#tz-out'); await page.click('#tz-out');
  const v2 = await vis();
  assert.ok(v2.to - v2.from > v0.to - v0.from, JSON.stringify(v2));
  const p0 = await pr();
  await page.click('#pz-in');
  const p1 = await pr();
  assert.ok(Math.abs((p1.to - p1.from) - 0.6 * (p0.to - p0.from)) < 1, `${JSON.stringify(p0)} -> ${JSON.stringify(p1)}`);
  assert.equal(await page.$eval('#pz-in', (e) => e.classList.contains('on')), true);
  await page.click('#pz-out'); await page.click('#pz-out');
  const p2 = await pr();
  assert.ok(p2.to - p2.from > p0.to - p0.from);
  await page.screenshot({ path: join(SHOTS, 'btcview-phone-zoom.png') });
  // the owner: "i dont want the zoom to be reset": Live goes back to now and keeps both zooms, and so does a reload
  const v2w = v2.to - v2.from;
  await page.click('#sc-live');
  await play(page, 201, 203);
  assert.equal(await page.$eval('#pz-in', (e) => e.classList.contains('on')), true);
  const p3 = await pr(), v3 = await vis();
  assert.ok(Math.abs((p3.to - p3.from) - (p2.to - p2.from)) < 1, `price zoom kept: ${JSON.stringify(p2)} -> ${JSON.stringify(p3)}`);
  assert.ok(Math.abs((v3.to - v3.from) - v2w) <= 2, `time zoom kept: ${v2w} -> ${JSON.stringify(v3)}`);
  await page.reload();
  await page.clock.runFor(500);
  await play(page, 204, 210);
  const p4 = await pr(), v4 = await vis();
  assert.ok(Math.abs((p4.to - p4.from) - (p2.to - p2.from)) < 1, `price zoom survives a reload: ${JSON.stringify(p4)}`);
  assert.ok(Math.abs((v4.to - v4.from) - v2w) <= 2, `time zoom survives a reload: ${JSON.stringify(v4)}`);
  // the next window keeps it too
  await play(page, 211, 310);
  const v5 = await vis();
  assert.ok(Math.abs((v5.to - v5.from) - v2w) <= 2, `time zoom kept into the next window: ${JSON.stringify(v5)}`);
  await page.context().close();
});

// the owner 2026-11-19: "lets put the zoom buttons up here or better yet we can also on keyboard too"
test('laptop: zoom buttons sit beside Live at the top, and the keyboard zooms and scrolls', { skip: !chromium && 'playwright not installed' }, async () => {
  page = await newPage({ viewport: { width: 1440, height: 900 } });
  await page.goto(`http://127.0.0.1:${PORT}/btc.html`);
  await page.clock.runFor(500);
  await play(page, -4, 200);
  const box = async (sel) => page.$eval(sel, (e) => { const r = e.getBoundingClientRect(); return { x: r.x, y: r.y, w: r.width }; });
  const live = await box('#sc-live');
  for (const id of ['#tz-out', '#tz-in', '#pz-out', '#pz-in']) {
    const b = await box(id);
    assert.ok(Math.abs(b.y - live.y) < 4 && b.x < live.x && live.x - b.x < 400 && b.w > 0, `${id} ${JSON.stringify(b)} vs live ${JSON.stringify(live)}`);
  }
  assert.ok(await page.$eval('#kb-hint', (e) => e.offsetHeight > 0), 'key hint shown on a laptop');
  const vis = async () => { await page.clock.runFor(100); return page.evaluate(() => window.btcview.visible()); };
  const pr = async () => { await page.clock.runFor(100); return page.evaluate(() => window.btcview.priceRange()); };
  await page.mouse.click(300, 400);
  const v0 = await vis();
  await page.keyboard.press('Equal');
  const v1 = await vis();
  assert.ok(Math.abs((v1.to - v1.from) - (v0.to - v0.from) / 2) <= 6, `= zooms time in: ${JSON.stringify(v0)} -> ${JSON.stringify(v1)}`);
  await page.keyboard.press('Shift+Equal');
  const v1b = await vis();
  assert.ok(v1b.to - v1b.from < v1.to - v1.from, '+ (Shift+=) zooms time in too');
  await page.keyboard.press('Minus'); await page.keyboard.press('Minus');
  const v2k = await vis();
  assert.ok(v2k.to - v2k.from > 1.5 * (v1b.to - v1b.from), `minus zooms time out: ${JSON.stringify(v1b)} -> ${JSON.stringify(v2k)}`);
  await page.keyboard.press('ArrowLeft');
  const v3 = await vis();
  assert.ok(v3.to < v1.to - 10, 'left arrow scrolls back');
  assert.equal(await page.$eval('#sc-live', (e) => e.classList.contains('on')), false);
  const p0 = await pr();
  await page.keyboard.press('ArrowUp');
  const p1 = await pr();
  assert.ok(Math.abs((p1.to - p1.from) - 0.6 * (p0.to - p0.from)) < 1, 'up arrow zooms price in');
  await page.keyboard.press('ArrowDown'); await page.keyboard.press('ArrowDown');
  assert.ok((await pr()).to - (await pr()).from > p1.to - p1.from, 'down arrow zooms price out');
  await page.keyboard.press('l');
  await page.clock.runFor(200);
  assert.equal(await page.$eval('#sc-live', (e) => e.classList.contains('on')), true, 'L goes back to live');
  assert.equal(await page.$eval('#pz-in', (e) => e.classList.contains('on')), true, 'L keeps his price zoom');
  await page.keyboard.press('0');
  await page.clock.runFor(200);
  assert.equal(await page.$eval('#pz-in', (e) => e.classList.contains('on')), false, '0 is the one reset');
  // follow (the owner: "can we do the chart function to just follow it"): zoomed in, the view rides with the clock
  await page.keyboard.press('Equal'); await page.keyboard.press('Equal');
  const f0 = await vis();
  const pf0 = await pr();
  await page.keyboard.press('ArrowUp');
  await play(page, 201, 230);
  const f1 = await vis(), nowS = await page.evaluate(() => (Date.now() + window.btcview.CLOCK.offset) / 1000);
  assert.ok(Math.abs((f1.to - f1.from) - (f0.to - f0.from)) <= 2 && f1.to - f0.to > 20 && f1.from < nowS && nowS < f1.to, `follows: ${nowS} ${JSON.stringify(f0)} -> ${JSON.stringify(f1)}`);
  const pf1 = await pr(), lp = await page.evaluate(() => window.btcview.LIVE.pts.at(-1).value);
  assert.ok(Math.abs((pf1.from + pf1.to) / 2 - lp) < 0.1 * (pf1.to - pf1.from) && pf1.to - pf1.from < pf0.to - pf0.from, `price centred on live ${lp}: ${JSON.stringify(pf1)}`);
  await page.keyboard.press('ArrowLeft');
  const f2 = await vis();
  await play(page, 231, 240);
  const f3 = await vis();
  assert.ok(Math.abs(f3.to - f2.to) <= 1, `scrolled back: stays put ${JSON.stringify(f2)} -> ${JSON.stringify(f3)}`);
  await page.keyboard.press('l');
  await page.screenshot({ path: join(SHOTS, 'btcview-laptop-zoombar.png') });
  await page.context().close();
});

// the owner 2026-11-20: "can you make the window chart adjustable by size" (it was squeezed to a strip under the trade panel)
test('chart size: never squeezed, drag bar resizes it, ⤢ fills the screen, both survive a reload', { skip: !chromium && 'playwright not installed' }, async () => {
  page = await newPage({ viewport: { width: 1440, height: 900 } });
  await page.goto(`http://127.0.0.1:${PORT}/btc.html`);
  await page.clock.runFor(500);
  await play(page, -4, 30);
  const ch = () => page.$eval('#chart-wrap', (e) => e.getBoundingClientRect().height);
  const h0 = await ch();
  assert.ok(h0 >= 320, `default chart height ${h0}`);
  await page.$eval('#chart-grip', (e) => e.scrollIntoView({ block: 'center' }));
  const g = await page.$eval('#chart-grip', (e) => { const r = e.getBoundingClientRect(); return { x: r.x + r.width / 2, y: r.y + r.height / 2 }; });
  await page.mouse.move(g.x, g.y); await page.mouse.down(); await page.mouse.move(g.x, g.y - 60, { steps: 4 }); await page.mouse.move(g.x, g.y - 100, { steps: 4 }); await page.mouse.up();
  const h1 = await ch();
  assert.ok(Math.abs(h1 - (h0 - 100)) <= 6, `dragged 100 px up: ${h0} -> ${h1}`);
  await page.reload(); await page.clock.runFor(500);
  assert.ok(Math.abs((await ch()) - h1) <= 2, 'size kept after a reload');
  await page.click('#ch-max');
  const bars = await page.evaluate(() => ['zoombar', 'chart-grip', 'scrollbar'].reduce((a, id) => a + document.getElementById(id).offsetHeight, 0));
  const hm = await ch();
  assert.ok(Math.abs(hm - (900 - bars)) <= 4, `fills the screen: ${hm} with bars ${bars}`);
  const top = await page.$eval('#zoombar', (e) => e.getBoundingClientRect().top);
  assert.ok(Math.abs(top) <= 2, `scrolled so the chart and its bars fill the view (zoombar top ${top})`);
  await page.screenshot({ path: join(SHOTS, 'btcview-laptop-chartmax.png') });
  await page.keyboard.press('f');
  assert.ok(Math.abs((await ch()) - h1) <= 2, 'F goes back to his size');
  await page.dblclick('#chart-grip');
  assert.ok(Math.abs((await ch()) - h0) <= 2, 'double-click: default size');
  await page.context().close();
});

// 2026-11-19 13:50Z: Polymarket US /book started answering 404 for live windows; /market/slug still has the best quotes
test('US book 404: the app price comes from the market instead, and /book is not asked again', { skip: !chromium && 'playwright not installed' }, async () => {
  US_BOOK_404 = true;
  page = await newPage({ ...devices['iPhone 13'] });
  let books = 0;
  page.on('request', (r) => { if (/\/api\/us\/.*\/book$/.test(r.url())) books++; });
  await page.goto(`http://127.0.0.1:${PORT}/btc.html`);
  await page.clock.runFor(500);
  await play(page, -4, 30);
  // 2026-11-20: the market's own quotes come first (the /book snapshot can freeze), so /book need not be asked at all
  const us = await page.evaluate(() => ({ bid: window.btcview.W.us?.bid, ask: window.btcview.W.us?.ask }));
  assert.deepEqual(us, { bid: 0.61, ask: 0.62 });
  assert.ok(books <= 2, `book asked ${books} times`);
  // the big price is in the app's terms: its target plus how far Coinbase (moved onto BRTI) is from it
  const d = await page.evaluate(() => window.btcview.current().m.dist);
  assert.ok(Math.abs(parseFloat((await text(page, 'px-big')).replace(/[$,]/g, '')) - (62923.45 + d)) < 0.02);
  US_BOOK_404 = false;
  await page.context().close();
});

// the owner, 2026-11-19: "I want to implement martingale system". Paper mode: no key, no order; the bet is sized, confirmed,
// and settled on the window's official result (the US market's close 63,199.80 >= target 62,923.45 = Up).
test('martingale paper bet: sized, confirmed, settled on the official result', { skip: !chromium && 'playwright not installed' }, async () => {
  page = await newPage({ ...devices['iPhone 13'] });
  await page.goto(`http://127.0.0.1:${PORT}/btc.html`);
  await page.clock.runFor(500);
  await play(page, -4, 30);
  assert.equal(await page.$eval('#mg-panel', (e) => getComputedStyle(e).display), 'none', 'off by default, panel not shown');
  await page.click('#mg-toggle');
  await page.clock.runFor(1500);
  assert.equal(await page.$eval('#tr-presets', (e) => getComputedStyle(e).display), 'none', 'presets step aside while martingale sizes the stake');
  assert.notEqual(await page.$eval('#mg-panel', (e) => getComputedStyle(e).display), 'none');
  assert.match(await text(page, 'mg-status'), /^paper · new window · starting bid next Up \$1\.00 \/ Down \$1\.00 · recovery bets aim for \+\$0\.25/);
  assert.equal(await page.$eval('#mg-start', (e) => e.value), '1', 'the owner, 2026-11-20: a starting bid box, $1 by default');
  assert.equal(await page.$eval('#mg-real', (e) => e.checked), false, 'real money is off by default');
  // the owner, 2026-11-20: automated, advisor entry + martingale. Off by default; on paper it says AUTO; with Real money it stands down.
  // the owner, 2026-11-20: the same-window Recovery panel sits beside the trading controls and updates live (advice only)
  await page.waitForFunction(() => document.getElementById('rcv-target')?.textContent === '+$0.01', null, { timeout: 15000 });
  assert.match(await text(page, 'rcv-status'), /^(AVAILABLE|INSUFFICIENT BUDGET|NO VALID OPPORTUNITY)$/);
  assert.match(await text(page, 'rcv-up'), /^(\$\d+\.\d\d at \d+(\.\d)?¢|covered|—)$/);
  assert.equal(await page.$eval('#mg-auto', (e) => e.checked), false, 'auto is off by default');
  await page.click('#mg-auto');
  assert.match(await text(page, 'mg-status'), /^paper · AUTO \(advisor entry\)/);
  await page.click('#mg-real');
  assert.match(await text(page, 'mg-status'), /Auto waiting: no key/);
  await page.click('#mg-real'); await page.click('#mg-auto');
  // the owner, 2026-11-20: "i dont want a second window" - one tap places it; no pop-up, the line under the buttons says so
  // the owner, 2026-11-20: "i want martingale to be used in market" - the MKT buttons stay live with Martingale ON (no key needed on paper)
  // the button is enabled by the next paint once the martingale ask is in: wait for it rather than reading it in the same tick
  await page.waitForFunction(() => document.getElementById('tr-mkt-up')?.disabled === false, null, { timeout: 15000 }).catch(() => {});
  assert.equal(await page.$eval('#tr-mkt-up', (e) => e.disabled), false, 'BUY UP MKT works with Martingale ON');
  await page.click('#tr-mkt-up');
  await page.waitForFunction(() => /Paper bet placed/.test(document.getElementById('tr-msg').textContent)); // the journal post goes first
  assert.match(await text(page, 'tr-msg'), /Paper bet placed: UP/);
  assert.equal(await page.$eval('#conf', (e) => e.hidden), true, 'no pop-up');
  await page.screenshot({ path: join(SHOTS, 'btcview-martingale-placed.png') });
  await page.clock.runFor(1500);
  // the owner, 2026-11-20: "I want to be profitable in the same window" - the status shows what the window nets either way
  assert.match(await text(page, 'mg-status'), /bet 1\/4 this window, \$\d+\.\d\d in · if Up wins \+\$\d+\.\d\d · if Down wins −\$\d+\.\d\d · next Up ✓ \/ Down \$\d+\.\d\d/);
  await play(page, 31, 306);
  await page.clock.runFor(12000);
  const st = await page.evaluate(() => JSON.parse(localStorage.getItem('polychart.mg.v1.btc.5m')));
  assert.equal(st.open, null, 'settled');
  assert.equal(st.stats.bets, 1); assert.equal(st.stats.cycles, 1); assert.ok(st.stats.pnl >= 0.01, JSON.stringify(st.stats)); // bet 1 is the $1 minimum, so it nets more than the 1c target
  assert.equal(st.log.at(-1).winner, 'Up');
  assert.match(await text(page, 'mg-totals'), /^Martingale today: /);
  await page.screenshot({ path: join(SHOTS, 'btcview-martingale-settled.png') });
});

// the owner, 2026-11-19 (ideas 2 and 3): the daily loss limit locks Buy and Martingale for the day, Sell never; the Journal tab
// shows every bet with entry, model %, exit and P&L, and the stats by day, hour and strategy.
test('daily loss limit locks the buy buttons; Journal tab lists bets and stats', { skip: !chromium && 'playwright not installed' }, async () => {
  const day = new Date(START * 1000).toISOString().slice(0, 10);
  JT_TODAY = { day, limit: 10, resets_at: START + 3600, real: { pnl: -3.5, locked: false }, paper: { pnl: -12.4, locked: true } };
  const agg = (n, pnl) => ({ bets: n, won: 1, win_pct: 50, staked: 20, pnl, roi_pct: Math.round(500 * pnl / 100), avg_edge: 2.5, open: 0 });
  JRN = { days: 30, today: JT_TODAY, tz: 'America/Chicago',
    stats: { all: agg(2, -15.9), by_day: { [day]: agg(2, -15.9) }, by_hour: { 21: agg(2, -15.9) }, by_strategy: { manual: agg(1, -3.5), martingale: agg(1, -12.4) }, by_iv: { '5m': agg(2, -15.9) }, by_side: { Up: agg(2, -15.9) } },
    bets: [{ book: 'real', strategy: 'manual', slug: 'cpc-btc-updown-5m-x', side: 'Up', iv: '5m', start: START - 600, first_at: START - 590, buy_usd: 6, entry: 0.6, price: 0.59, model_p: 0.66, edge: 6, exit: 0, status: 'lost', pnl: -6.12, approx: false },
           { book: 'paper', strategy: 'martingale', slug: 'cpc-btc-updown-5m-y', side: 'Down', iv: '5m', start: START - 300, first_at: START - 290, buy_usd: 4, entry: 0.5, price: 0.5, model_p: null, edge: null, exit: 1, status: 'won', pnl: 3.9, approx: false },
           { book: 'real', strategy: 'follow', slug: 'cpc-btc-updown-5m-z', side: 'Up', iv: '5m', start: START - 900, first_at: START - 890, buy_usd: 5, entry: 0.7, price: 0.69, model_p: 0.72, edge: 2, exit: 0.8, status: 'sold +', pnl: 0.61, approx: false }] };
  try {
    page = await newPage({ ...devices['iPhone 13'] });
    await page.goto(`http://127.0.0.1:${PORT}/btc.html`);
    await page.clock.runFor(500);
    await play(page, -4, 20);
    // manual buttons count the REAL book: down $3.50, not locked
    assert.match(await text(page, 'tr-lock'), /Today \(real\): −\$3\.50 · locks at −\$10/);
    // martingale in paper mode counts the PAPER book, which is past the limit
    await page.click('#mg-toggle');
    await page.clock.runFor(1500);
    assert.match(await text(page, 'tr-lock'), /Daily loss limit hit: paper bets −\$12\.40 today of your \$10 limit\. Buy is locked until midnight Chicago/);
    assert.equal(await page.$eval('#tr-buy-up', (e) => e.disabled), true, 'Buy Up locked');
    assert.equal(await page.$eval('#tr-buy-dn', (e) => e.disabled), true, 'Buy Down locked');
    await page.screenshot({ path: join(SHOTS, 'btcview-loss-limit.png') });
    await page.click('#mg-toggle');
    await page.click('#tab-jrn');
    await page.clock.runFor(500);
    assert.equal(await page.$eval('#jrnview', (e) => e.hidden), false);
    assert.equal(await page.$eval('#chart-wrap', (e) => getComputedStyle(e).display), 'none', 'the chart steps aside');
    const body = await text(page, 'jrn-body');
    assert.match(body, /−\$15\.90 on 2 settled bets/);
    assert.match(body, /UP 5m · Buttons/); assert.match(body, /DOWN 5m · Martingale paper/);
    assert.match(body, /\$6\.00 @ 60¢ \(ask 59¢\)/); assert.match(body, /66% \+6/); assert.match(body, /lost \$0−\$6\.12/);
    await page.screenshot({ path: join(SHOTS, 'btcview-journal.png') });
    assert.match(body, /UP 5m · Follow/);
    // the owner, 2026-11-20: a list of the Follow trades, and of the profitable ones
    await page.click('.jrn-show button[data-show="follow"]');
    let f = await text(page, 'jrn-body');
    assert.match(f, /Follow trades: 1 · P&L \+\$0\.61 on \$5\.00 staked · won 100%/);
    assert.doesNotMatch(f, /Martingale/);
    await page.click('.jrn-show button[data-show="wins"]');
    f = await text(page, 'jrn-body');
    assert.match(f, /Profitable trades: 2/); assert.doesNotMatch(f, /UP 5m · Buttons/);
    await page.click('.jrn-show button[data-show="all"]');
    // Follow is a hold on the Buy / Sell buttons themselves (the owner: "hold the actual button"), no row of its own
    assert.equal(await page.$('#tr-fol-row'), null);
    await page.click('.jrn-by button[data-by="strategy"]');
    const strat = await text(page, 'jrn-body');
    assert.match(strat, /Buttons1/); assert.match(strat, /Martingale1/);
    await page.click('.jrn-by button[data-by="hour"]');
    assert.match(await text(page, 'jrn-body'), /9 PM CT/);
  } finally { JT_TODAY = null; JRN = null; }
});

test('Follow: a tap on BUY UP sends one order; holding it keeps buying at the best price until the $ box is in', { skip: !chromium && 'playwright not installed' }, async () => {
  ME = { quotes: [], orders: [] };
  try {
    page = await newPage({ viewport: { width: 1280, height: 900 } });
    await page.goto(`http://127.0.0.1:${PORT}/btc.html`);
    await page.clock.runFor(500);
    await play(page, -4, 6);
    await page.fill('#tr-usd', '5');
    assert.equal(await page.$eval('#tr-buy-up', (e) => e.disabled), false, 'Buy Up is on with a key and the app price');
    const box = await (await page.$('#tr-buy-up')).boundingBox();
    // a tap: one order, a plain button one
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
    await page.mouse.down(); await page.clock.runFor(100); await page.mouse.up();
    await page.clock.runFor(1500);
    assert.equal(ME.orders.length, 1); assert.equal(ME.orders[0].strategy, 'manual'); assert.notEqual(ME.quotes[0].market, true);
    await page.clock.runFor(1500);
    // a hold: market orders of what is left of $5, one a second, then it stops by itself; no extra tap order on release
    ME.orders.length = 0; ME.quotes.length = 0;
    await page.mouse.down(); await page.clock.runFor(6000);
    assert.match(await text(page, 'tr-msg'), /Follow done\. Bought \$4\.9\d in 4 orders/);
    await page.mouse.up(); await page.clock.runFor(1500);
    assert.equal(ME.orders.length, 4, 'four orders: $1.24 x 4 = $4.96, then under 50c is left');
    assert.ok(ME.orders.every((o) => o.strategy === 'follow') && ME.quotes.every((q) => q.market === true));
    // let go early: it stops
    ME.orders.length = 0;
    await page.mouse.down(); await page.clock.runFor(1700); await page.mouse.up(); await page.clock.runFor(3000);
    assert.equal(ME.orders.length, 2); assert.match(await text(page, 'tr-msg'), /Follow stopped when you let go\. Bought \$2\.48 in 2 orders/);
  } finally { ME = null; }
});

test('PROFIT: armed on the position, waits for break-even, rides the price up, sells when it turns down', { skip: !chromium && 'playwright not installed' }, async () => {
  ME = { quotes: [], orders: [], pos: { netPosition: '10', cost: { value: '6.00', currency: 'USD' } } };
  try {
    page = await newPage({ viewport: { width: 1280, height: 900 } });
    await page.goto(`http://127.0.0.1:${PORT}/btc.html`);
    await page.clock.runFor(500);
    await play(page, -4, 6);
    for (let k = 0; k < 10 && await page.$eval('#tr-sell-pf', (e) => e.disabled); k++) await page.clock.runFor(1000); // the positions poll runs every 3 s
    assert.equal(await page.$eval('#tr-sell-pf', (e) => e.disabled), false, 'PROFIT is on with a position');
    await page.click('#tr-sell-pf');
    // bought at 60c: break-even + 1c = 60 + fee 1.44 + 1 = 63c; the bid is 61c, so it waits
    assert.match(await text(page, 'tr-sell-pf'), /PROFIT ≥63¢/);
    await play(page, 7, 10);
    assert.match(await text(page, 'tr-msg'), /Profit sell waiting: bid 61¢, sells at 63¢ or better/);
    assert.equal(ME.orders.length, 0);
    US_BID = '0.7000'; await play(page, 11, 14);
    assert.match(await text(page, 'tr-msg'), /riding: bid 70¢, top 70¢; sells if it drops to 68¢/);
    assert.equal(ME.orders.length, 0, 'never sells on the way up');
    US_BID = '0.6800'; await play(page, 15, 18);
    assert.equal(ME.orders.length, 1);
    assert.equal(ME.quotes.at(-1).min_price, 0.63, 'the limit is never under break-even');
    assert.match(await text(page, 'tr-msg'), /Profit sell: sold 10\.00 UP at 68¢ = \$6\.80, about \+\$0\.78/);
    assert.match(await text(page, 'tr-sell-pf'), /^PROFIT$/);
  } finally { ME = null; US_BID = '0.6100'; }
});

test('PEAK: a 15c run that turns 6c is flagged with its backtest; FADE buys the other side and sells at +8c', { skip: !chromium && 'playwright not installed' }, async () => {
  ME = { quotes: [], orders: [], pos: null };
  try {
    page = await newPage({ viewport: { width: 1280, height: 900 } });
    await page.goto(`http://127.0.0.1:${PORT}/btc.html`);
    await page.clock.runFor(500);
    US_BID = '0.4900'; US_ASK = '0.5100';
    await play(page, -4, 14);
    assert.match(await text(page, 'tr-peak'), /No peak or dip/);
    assert.match(await page.$eval('#tr-peak .pk-i', (e) => e.title), /peaks lost 4\.6¢ per \$1 \(99 trades, 77% won\); dips lost 5\.9¢ per \$1 \(103 trades, 71% won\)/, 'the backtest is one tap away');
    assert.equal(await page.$eval('#tr-fade', (e) => e.disabled), true);
    US_BID = '0.6900'; US_ASK = '0.7100'; await play(page, 15, 17);   // Up runs 50 -> 70
    assert.match(await text(page, 'tr-peak'), /No peak or dip/, 'a run alone is not a peak');
    US_BID = '0.6200'; US_ASK = '0.6400'; await play(page, 18, 19);   // and turns to 63: confirmed
    assert.match(await text(page, 'tr-peak'), /PEAK 50¢ → 70¢ → 63¢ backtest −?-4\.6¢\/\$1/);
    assert.match(await text(page, 'tr-fade'), /FADE PEAK: BUY DOWN/);
    assert.ok((await page.evaluate(() => window.btcview.markers())).includes('PEAK 70¢'), 'PEAK marked on the candle chart');
    await page.click('#tr-fade'); await page.clock.runFor(1500);
    assert.equal(ME.orders.length, 1);
    assert.deepEqual([ME.orders[0].side, ME.orders[0].action, ME.orders[0].strategy, ME.quotes[0].market], ['Down', 'BUY', 'peak', true]);
    assert.match(await text(page, 'tr-msg'), /Fade: bought 2\.00 DOWN at 62¢ = \$1\.24\. Sells at 70¢/);
    ME.pos = { netPosition: '-2', cost: { value: '1.24', currency: 'USD' } };
    US_BID = '0.2800'; US_ASK = '0.2900'; await play(page, 20, 23);   // Down bid = 1 - Up ask = 71c >= 70c target
    assert.equal(ME.orders.length, 2);
    assert.deepEqual([ME.orders[1].action, ME.orders[1].strategy], ['SELL', 'peak']);
    assert.equal(ME.quotes.at(-1).min_price, 0.65, 'the target sale never goes under break-even (62 + fee 1.4 + 1)');
  } finally { ME = null; US_BID = '0.6100'; US_ASK = '0.6200'; }
});

test('DIP (inverted peak): UP falls 15c and bounces 6c, fade = buy UP, with the dips backtest', { skip: !chromium && 'playwright not installed' }, async () => {
  try {
    page = await newPage({ viewport: { width: 1280, height: 900 } });
    await page.goto(`http://127.0.0.1:${PORT}/btc.html`);
    await page.clock.runFor(500);
    US_BID = '0.6900'; US_ASK = '0.7100'; await play(page, -4, 14);
    US_BID = '0.4900'; US_ASK = '0.5100'; await play(page, 15, 17);   // Up falls 70 -> 50
    US_BID = '0.5600'; US_ASK = '0.5800'; await play(page, 18, 19);   // and bounces to 57
    assert.match(await text(page, 'tr-peak'), /DIP 70¢ → 50¢ → 57¢ backtest -5\.9¢\/\$1/);
    assert.match(await text(page, 'tr-fade'), /FADE DIP: BUY UP/);
    const mk = await page.evaluate(() => window.btcview.markers());
    assert.equal(mk.filter((x) => /^DIP /.test(x)).length, 1, 'one DIP marker per turn, not one a second');
    assert.ok(mk.includes('DIP 50¢'));
    await page.screenshot({ path: join(SHOTS, 'btcview-dip-marker.png') });
  } finally { US_BID = '0.6100'; US_ASK = '0.6200'; }
});

// the owner's screen 2026-11-20 08:04Z: the app showed Down "–" (no Up bid), our Polymarket feed was 227 s old, and the page lit a
// "+40 edge" on Down off polymarket.com's stale 60c ask. A side the app has no ask for is "—", and a stale price never makes an edge.
test('no app ask on a side: shown as —, no edge, Buy off; never polymarket.com in its place', { skip: !chromium && 'playwright not installed' }, async () => {
  US_NO_BID = true;
  page = await newPage({ ...devices['iPhone 13'] });
  await page.goto(`http://127.0.0.1:${PORT}/btc.html`);
  await page.clock.runFor(500);
  await play(page, -4, 30);
  assert.equal(await text(page, 'dn-ask'), '—');
  assert.match(await text(page, 'dn-fair'), /^app: no ask/);
  assert.equal(await text(page, 'dn-edge'), '');
  assert.match(await page.$eval('#side-down', (e) => e.className), /stale/);
  assert.doesNotMatch(await text(page, 'bn-sub'), /Down looks/);
  US_NO_BID = false;
  await page.context().close();
});
