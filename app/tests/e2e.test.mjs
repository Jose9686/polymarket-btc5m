// Browser test of the whole page: node --test app/tests/e2e.test.mjs
// Starts serve.py, opens the page in Chromium, and answers Polymarket's API and WebSocket
// from tests/fixtures/e2e_markets.json, which holds REAL Polymarket trades of two markets
// (the desk's cached data-api rows). For prices-history the fixture serves those trades'
// own prices at their own times, so every sample the chart sees is a real Polymarket price.
// Screenshots land in $SHOTS (default: the OS temp dir).
import { test, before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { readFileSync, mkdirSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
let chromium;
try { ({ chromium } = require('playwright')); } catch { chromium = null; }

const MARKETS = JSON.parse(readFileSync(new URL('./fixtures/e2e_markets.json', import.meta.url)));
const REF = JSON.parse(readFileSync(new URL('./fixtures/reference.json', import.meta.url)));
// Real Data API trade rows WITH wallets (Dodgers-Braves, 2026-08-27) for the whale panel.
const WHALE = JSON.parse(readFileSync(new URL('./fixtures/whale_trades.json', import.meta.url))).markets['mlb-lad-atl-2026-08-27'];
const whaleExtra = []; // rows a later poll returns (a new whale sell)
function whaleGamma() {
  const ts = WHALE.rows.map((r) => r.timestamp), first = Math.min(...ts);
  return { id: 'whale', slug: 'mlb-lad-atl-2026-08-27', question: 'Dodgers vs. Braves', conditionId: WHALE.conditionId, outcomes: JSON.stringify(WHALE.outcomes),
    clobTokenIds: JSON.stringify(WHALE.tokens), outcomePrices: '["0.13","0.87"]', startDate: new Date((first - 3600) * 1000).toISOString(),
    endDate: new Date(Date.now() + 86400000).toISOString(), active: true, closed: false, volume: '583000', icon: '' };
}
const SHOTS = process.env.SHOTS || join(tmpdir(), 'polychart-shots');
mkdirSync(SHOTS, { recursive: true });
const PORT = 18000 + Math.floor(Math.random() * 1000);
const WS_URL = 'wss://ws-subscriptions-clob.polymarket.com/ws/market';

function gammaMarket(m) {
  const all = m.trades.flat();
  const first = Math.min(...all.map((t) => t.t)), last = Math.max(...all.map((t) => t.t));
  return {
    id: m.slug, question: m.question, conditionId: m.conditionId, slug: m.slug, outcomes: '["Yes","No"]',
    clobTokenIds: JSON.stringify(m.tokens), outcomePrices: JSON.stringify([String(m.trades[0].at(-1).price), m.trades[1].length ? String(m.trades[1].at(-1).price) : '0']),
    startDate: new Date((first - 3600) * 1000).toISOString(), endDate: new Date((last + 30 * 86400) * 1000).toISOString(),
    active: true, closed: (last + 30 * 86400) * 1000 < Date.now(), volume: '1000', icon: '',
  };
}

// Recurring Up/Down windows (btc-updown-5m-<start>) are listed on demand, as Polymarket lists them
// ahead of time. Their price history is empty here: these tests check finding and rolling, not prices.
function upDownMarket(slug) {
  const ts = +slug.split('-').at(-1), sec = slug.includes('-15m-') ? 900 : 300;
  return {
    id: slug, slug, question: `Bitcoin Up or Down - ${new Date(ts * 1000).toISOString().slice(11, 16)} UTC`, conditionId: `0x${ts.toString(16).padStart(64, '0')}`,
    outcomes: '["Up","Down"]', clobTokenIds: JSON.stringify([`${ts}1`.padEnd(40, '1'), `${ts}2`.padEnd(40, '2')]), outcomePrices: '["0.5","0.5"]',
    startDate: new Date(ts * 1000).toISOString(), endDate: new Date((ts + sec) * 1000).toISOString(), active: true, closed: false, volume: '100', icon: '',
  };
}
const OLD_BTC = { id: 'mstr', slug: 'microstrategy-5000', question: 'MicroStrategy purchases >5000 BTC August 5-11?', conditionId: '0x' + 'a'.repeat(64),
  outcomes: '["Yes","No"]', clobTokenIds: '["111","222"]', outcomePrices: '["0","1"]', startDate: '2025-08-01T00:00:00Z', endDate: '2025-08-12T00:00:00Z', active: true, closed: true, volume: '29216', icon: '' };

let srv, browser, page;
const requests = [];
let wsRoutes = [];
const rtds = []; // Polymarket live-data (Chainlink) sockets the page opened
const PTB = { open: 95000 }; // the price to beat the crypto-price endpoint answers

before(async () => {
  if (!chromium) return;
  srv = spawn('python3', [new URL('../serve.py', import.meta.url).pathname, '--port', String(PORT), '--quiet', '--cache-dir', join(tmpdir(), `pc-cache-${PORT}`)], { stdio: 'ignore' });
  for (let i = 0; i < 50; i++) { try { if ((await fetch(`http://127.0.0.1:${PORT}/healthz`)).ok) break; } catch {} await new Promise((r) => setTimeout(r, 100)); }
  browser = await chromium.launch();
  page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  page.on('pageerror', (e) => { console.error('PAGE ERROR', e); throw e; });
  await page.route('**/api/**', (route) => {
    const u = new URL(route.request().url());
    requests.push(u.pathname + u.search);
    const json = (b) => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(b) });
    const p = u.searchParams;
    if (u.pathname === '/api/gamma/markets') {
      const slugs = p.getAll('slug');
      if (slugs.some((x) => x.includes('-updown-'))) return json(slugs.filter((x) => /^btc-updown-5m-\d+$/.test(x)).map(upDownMarket));
      if (p.get('slug') === 'mlb-lad-atl-2026-08-27') return json([whaleGamma()]);
      if (p.get('slug')) return json(MARKETS.filter((m) => m.slug === p.get('slug')).map(gammaMarket));
      return json(MARKETS.map(gammaMarket));
    }
    if (u.pathname === '/api/gamma/events') return json([]);
    if (u.pathname === '/api/gamma/public-search' && /btc/i.test(p.get('q'))) return json({ events: [{ slug: 'mstr', markets: [OLD_BTC] }] });
    if (u.pathname === '/api/gamma/public-search') return json({ events: [{ slug: 'ev', markets: MARKETS.filter((m) => m.question.toLowerCase().includes(p.get('q').toLowerCase())).map(gammaMarket) }] });
    if (u.pathname === '/api/clob/prices-history') {
      const tok = p.get('market'), a = +p.get('startTs'), b = +p.get('endTs');
      const wi = WHALE.tokens.indexOf(tok);
      if (wi >= 0) return json({ history: WHALE.rows.filter((r) => r.timestamp >= a && r.timestamp <= b).map((r) => ({ t: r.timestamp, p: r.outcomeIndex === wi ? r.price : 1 - r.price })) });
      const m = MARKETS.find((x) => x.tokens.includes(tok));
      const tr = m ? m.trades[m.tokens.indexOf(tok)] : [];
      return json({ history: tr.filter((t) => t.t >= a && t.t <= b).map((t) => ({ t: t.t, p: t.price })) });
    }
    // Data API v2: {data, pagination:{has_more, next_cursor}}, snake_case rows (the shape measured live
    // on 2026-11-18). The fixture rows are v1 camelCase and are converted; the cursor here is the offset.
    const v2page = (rows, lim) => { const off = +(p.get('cursor') || 0), more = off + lim < rows.length; return json({ data: rows.slice(off, off + lim), pagination: { limit: lim, has_more: more, next_cursor: more ? String(off + lim) : null } }); };
    const snake = (r) => ({ proxy_wallet: r.proxyWallet, side: r.side, token_id: r.asset, condition_id: r.conditionId, size: r.size, price: r.price, timestamp: r.timestamp, outcome: r.outcome, outcome_index: r.outcomeIndex, name: r.name, pseudonym: r.pseudonym, transaction_hash: r.transactionHash });
    if (u.pathname === '/api/data/v2/trades' && p.get('condition') === WHALE.conditionId) return v2page([...whaleExtra, ...WHALE.rows].map(snake), +p.get('limit'));
    if (u.pathname === '/api/data/v2/holders') {
      // Synthetic answer in the v2 shape (no live holders data is recorded in the repo).
      return json({ data: p.get('condition') === WHALE.conditionId ? [
        { token_id: WHALE.tokens[0], holders: [{ proxy_wallet: '0x' + '1'.repeat(40), amount: 12000, outcome_index: 0, name: 'trader7' }] },
        { token_id: WHALE.tokens[1], holders: [{ proxy_wallet: '0x' + '2'.repeat(40), amount: 30000, outcome_index: 1, name: 'trader8' }, { proxy_wallet: '0x' + '3'.repeat(40), amount: 6000, outcome_index: 1, pseudonym: 'trader9' }] },
      ] : [] });
    }
    if (u.pathname === '/api/data/v2/trades') {
      const m = MARKETS.find((x) => x.conditionId === p.get('condition'));
      const rows = m ? m.trades.flat().sort((x, y) => y.t - x.t) : [];
      return v2page(rows.map((t) => ({ timestamp: t.t, price: t.price, size: t.size, side: t.side, token_id: t.asset, transaction_hash: t.tx, condition_id: m.conditionId })), 500);
    }
    if (u.pathname === '/api/clob/book') return json({ bids: [], asks: [] });
    if (u.pathname === '/api/web/api/crypto/crypto-price') return json({ openPrice: PTB.open, closePrice: null });
    return route.fulfill({ status: 404, body: '{}' });
  });
  await page.routeWebSocket(WS_URL, (ws) => {
    const r = { ws, subs: [] };
    ws.onMessage((m) => { if (m !== 'PING') r.subs.push(JSON.parse(m)); else ws.send('PONG'); });
    wsRoutes.push(r);
  });
  await page.routeWebSocket('wss://ws-live-data.polymarket.com', (ws) => {
    const r = { ws, subs: [] };
    ws.onMessage((m) => { if (m === 'PING') ws.send('PONG'); else r.subs.push(JSON.parse(m)); });
    rtds.push(r);
  });
});
after(async () => { await browser?.close(); srv?.kill(); });

const fed = MARKETS[0], juve = MARKETS[1];
const S = (fn) => page.evaluate(fn);
const shot = (name) => page.screenshot({ path: join(SHOTS, `${name}.png`) });
const idle = () => page.waitForTimeout(400);

test('loads the market, the selected outcome token and the default indicators', { skip: !chromium && 'playwright not installed' }, async () => {
  await page.goto(`http://127.0.0.1:${PORT}/?market=${fed.slug}&tf=15m`);
  await page.waitForFunction(() => window.polychart?.S.session?.loading.done, null, { timeout: 30000 });
  await idle();
  const info = await S(() => ({ tok: window.polychart.S.session.token, n: window.polychart.S.session.bars.length, ids: window.polychart.S.insts.map((i) => i.label), panes: window.polychart.view.chart.panes().length }));
  assert.equal(info.tok, fed.tokens[0]);
  assert.equal(info.n, REF.bars.length, 'same 47 fifteen-minute bars as the Python reference');
  assert.deepEqual(info.ids, ['Vol', 'RSI (14)', 'EMA (50)', 'MACD (12, 26, 9)']);
  assert.equal(info.panes, 4, 'price + volume + RSI + MACD panes; EMA is an overlay');
  const hist = requests.filter((r) => r.includes('prices-history'));
  assert.ok(hist.length > 0 && hist.every((r) => r.includes(`market=${fed.tokens[0]}`) || r.includes(`market=${fed.tokens[1]}`)), 'only this market\'s two tokens are requested');
  // legend values are the engine's values, and RSI equals the independent reference
  const rsiLast = REF.ind.rsi_14.at(-1);
  const legend = await page.locator('#legends').innerText();
  assert.ok(legend.includes(rsiLast.toFixed(2)), `legend shows RSI ${rsiLast.toFixed(2)}`);
  assert.match(legend, /needs 50 bars, this market has 47/, 'EMA(50) on 47 bars warns instead of plotting');
  assert.match(await page.locator('#status').innerText(), /47 bars .*less than 6 months/);
  await shot('01-loaded');
});

test('the Indicators menu lists the active indicators like the reference', { skip: !chromium }, async () => {
  await page.click('#btn-indicators');
  const txt = await page.locator('#ind-menu').innerText();
  for (const s of ['Volume (Vol)', 'Relative Strength Index (RSI) (14)', 'Exponential Moving Average (EMA) (50)', 'Moving Average Convergence Divergence (MACD) (12, 26, 9)', 'Add indicator']) assert.ok(txt.includes(s), s);
  await shot('02-menu');
});

test('search the library and add Bollinger Bands as an overlay', { skip: !chromium }, async () => {
  await page.click('#ind-menu .irow.add');
  await page.fill('#ind-menu .lib-search input', 'boll');
  await shot('03-library-search');
  const rows = page.locator('#ind-menu .fp-body .irow');
  assert.equal(await rows.count(), 2); // Bollinger Bands, Bollinger Band Width
  await rows.first().click();
  await idle();
  const r = await S(() => ({ n: window.polychart.S.insts.length, panes: window.polychart.view.chart.panes().length, bb: window.polychart.S.insts.at(-1).out.basis.filter((v) => v !== null).length }));
  assert.deepEqual(r, { n: 5, panes: 4, bb: 47 - 19 });
  // categories filter
  await page.fill('#ind-menu .lib-search input', '');
  await page.click('#ind-menu .chip:has-text("Polymarket")');
  const names = await page.locator('#ind-menu .fp-body .irow .nm').allInnerTexts();
  assert.equal(names.length, 11);
  assert.ok(names.some((n) => n.includes('Whale Flow')));
  assert.ok(names.some((n) => n.includes('Order Book Imbalance')));
  await page.click('#ind-menu .fp-head .ibtn'); // back
});

test('settings window changes RSI, and the setting persists across reloads', { skip: !chromium }, async () => {
  const row = page.locator('#ind-menu .irow', { hasText: 'Relative Strength Index' });
  await row.hover();
  await row.locator('button[title="Settings"]').click();
  await shot('04-settings-inputs');
  const len = page.locator('#settings-box .frow', { hasText: 'Length' }).locator('input');
  await len.fill('7'); await len.dispatchEvent('change');
  const ob = page.locator('#settings-box .frow', { hasText: 'Overbought' }).locator('input');
  await ob.fill('80'); await ob.dispatchEvent('change');
  await page.click('#settings-box .tabs button:has-text("Style")');
  await shot('05-settings-style');
  await page.click('#settings-box .btn.primary');
  await idle();
  assert.ok((await page.locator('#legends').innerText()).includes('RSI (7)'));
  await page.reload();
  await page.waitForFunction(() => window.polychart?.S.session?.loading.done, null, { timeout: 30000 });
  await idle();
  const after = await S(() => window.polychart.S.insts.map((i) => [i.id, i.params.length ?? null, i.params.ob ?? null]));
  assert.deepEqual(after.find((x) => x[0] === 'rsi'), ['rsi', 7, 80]);
  assert.ok(after.some((x) => x[0] === 'bb'), 'added Bollinger Bands persisted');
});

test('hide, collapse and remove from the legend', { skip: !chromium }, async () => {
  const bbRow = page.locator('#legends .lrow', { hasText: 'BB' });
  await bbRow.hover(); await bbRow.locator('button[title="Hide"]').click(); await idle();
  assert.equal(await S(() => window.polychart.S.insts.find((i) => i.id === 'bb').visible), false);
  await page.locator('#legends .lrow', { hasText: 'BB' }).hover();
  await page.locator('#legends .lrow', { hasText: 'BB' }).locator('button[title="Remove"]').click(); await idle();
  assert.equal(await S(() => window.polychart.S.insts.some((i) => i.id === 'bb')), false);
  const macd = page.locator('#legends .lrow', { hasText: 'MACD' });
  await macd.hover(); await macd.locator('button[title="Collapse panel"]').click(); await idle();
  const hgt = await S(() => { const v = window.polychart.view; return v.views.get(window.polychart.S.insts.find((i) => i.id === 'macd').uid).pane.getHeight(); });
  assert.ok(hgt <= 32, `collapsed MACD pane is ${hgt}px`);
  await page.locator('#legends .lrow', { hasText: 'MACD' }).hover();
  await page.locator('#legends .lrow', { hasText: 'MACD' }).locator('button[title="Expand panel"]').click(); await idle();
  assert.ok(await S(() => window.polychart.view.views.get(window.polychart.S.insts.find((i) => i.id === 'macd').uid).pane.getHeight()) > 60);
});

test('panes resize by dragging the separator, and the size is saved', { skip: !chromium }, async () => {
  const rects = await S(() => window.polychart.view.paneRects());
  const box = await page.locator('#chart').boundingBox();
  const sepY = box.y + rects[1].top + rects[1].height + 0.5; // between pane 1 and pane 2
  const h0 = rects[1].height;
  await page.mouse.move(box.x + 200, sepY); await page.mouse.down();
  await page.mouse.move(box.x + 200, sepY + 60, { steps: 6 }); await page.mouse.up(); await idle();
  const h1 = (await S(() => window.polychart.view.paneRects()))[1].height;
  assert.ok(h1 > h0 + 30, `pane grew from ${h0} to ${h1}`);
  await page.waitForTimeout(400);
  const saved = await S(() => JSON.parse(localStorage.getItem('polychart.v1.layout')).indicators.find((i) => i.id === 'volume').paneHeight);
  assert.ok(Math.abs(saved - h1) <= 2, `saved height ${saved}`);
  await shot('06-resized');
});

test('crosshair: every pane\'s legend shows the same bar', { skip: !chromium }, async () => {
  const box = await page.locator('#chart').boundingBox();
  await page.mouse.move(box.x + box.width * 0.55, box.y + 120); await idle();
  const r = await S(() => {
    const p = window.polychart, i = p.view.chart.timeScale().coordinateToLogical(0) ; return null;
  });
  const legend = await page.locator('#legends').innerText();
  const res = await S(() => {
    const p = window.polychart;
    // the bar under the mouse, from the chart itself
    const box = document.getElementById('chart').getBoundingClientRect();
    const idx = Math.round(p.view.chart.timeScale().coordinateToLogical(box.width * 0.55));
    const b = p.S.session.bars[idx], rsi = p.S.insts.find((i) => i.id === 'rsi');
    return { idx, close: b.close, rsi: rsi.valueAt('rsi', idx) };
  });
  assert.ok(res.idx < 46, 'hovering a past bar');
  assert.ok(legend.includes(`C ${(res.close * 100).toFixed(1)}¢`) || legend.includes(`C ${(res.close * 100).toFixed(2)}¢`), 'price legend at hovered bar');
  if (res.rsi !== null) assert.ok(legend.includes(res.rsi.toFixed(2)), 'RSI legend at the same bar');
  await shot('07-crosshair');
  void r;
});

test('timeframes recompute every indicator on that timeframe\'s bars', { skip: !chromium }, async () => {
  await page.click('#timeframes button[data-tf="1h"]');
  await page.waitForFunction(() => window.polychart.S.session.tf.id === '1h' && window.polychart.S.session.loading.done);
  await idle();
  const r = await S(() => { const p = window.polychart; return { n: p.S.session.bars.length, step: p.S.session.bars[1].time - p.S.session.bars[0].time, lens: p.S.insts.map((i) => Object.values(i.out)[0]?.length ?? 0) }; });
  const hours = new Set(fed.trades[0].map((t) => Math.floor(t.t / 3600))).size;
  assert.equal(r.n, hours);
  assert.equal(r.step % 3600, 0);
  assert.ok(r.lens.every((l) => l === r.n || l === 0));
  await page.click('#timeframes button[data-tf="tick"]');
  await page.waitForFunction(() => window.polychart.S.session.tf.id === 'tick' && window.polychart.S.session.loading.done);
  await idle();
  assert.equal(await S(() => window.polychart.S.session.bars.length), fed.trades[0].length, 'tick chart: one bar per real trade');
  await shot('08-tick');
  await page.click('#timeframes button[data-tf="15m"]');
  await page.waitForFunction(() => window.polychart.S.session.tf.id === '15m' && window.polychart.S.session.loading.done);
});

test('live ticks update the chart and a target fires on the exact tick', { skip: !chromium }, async () => {
  await idle();
  const ws = wsRoutes.at(-1);
  assert.ok(ws.subs.at(-1).assets_ids.includes(fed.tokens[0]));
  const now = Math.floor(Date.now() / 1000);
  // live book for the YES token: bid 30, ask 32 -> displayed 31
  ws.ws.send(JSON.stringify([{ event_type: 'book', asset_id: fed.tokens[0], bids: [{ price: '0.30', size: '100' }], asks: [{ price: '0.32', size: '80' }], timestamp: String(now * 1000) }]));
  await idle();
  let last = await S(() => window.polychart.S.session.bars.at(-1));
  assert.ok(Math.abs(last.close - 0.31) < 1e-9);
  assert.ok(Math.abs(last.book.spread - 0.02) < 1e-9);
  // target 33c on last trade, crossing
  await page.fill('#target-price', '33');
  await page.selectOption('#target-source', 'last');
  await page.click('#target-add');
  ws.ws.send(JSON.stringify({ event_type: 'last_trade_price', asset_id: fed.tokens[0], price: '0.32', size: '5', side: 'BUY', timestamp: String(now * 1000 + 10) }));
  ws.ws.send(JSON.stringify({ event_type: 'last_trade_price', asset_id: fed.tokens[0], price: '0.335', size: '7', side: 'BUY', timestamp: String(now * 1000 + 250) }));
  await idle();
  const t = await S(() => window.polychart.S.targets[0]);
  assert.equal(t.fired, true);
  assert.deepEqual([t.hits[0].ts, t.hits[0].price, t.hits[0].prev], [now * 1000 + 250, 0.335, 0.32]);
  assert.match(await page.locator('#toasts').innerText(), /Target 33\.0¢ hit: last trade 33\.5¢/);
  await page.click('#target-list-btn');
  await shot('09-target-hit');
  await page.click('#targets-panel .fp-head .ibtn');
  // target survives a reload (saved per outcome token)
  assert.equal(await S(() => JSON.parse(localStorage.getItem(`polychart.v1.targets.${window.polychart.S.session.token}`)).length), 1);
});

test('the WebSocket reconnects and resubscribes after a drop', { skip: !chromium }, async () => {
  const n = wsRoutes.length;
  await wsRoutes.at(-1).ws.close();
  await page.waitForFunction((k) => document.querySelector('#live-state').className.includes('open'), n, { timeout: 15000 });
  await page.waitForTimeout(300);
  assert.equal(wsRoutes.length, n + 1);
  assert.ok(wsRoutes.at(-1).subs[0].assets_ids.includes(fed.tokens[0]));
});

test('switching markets drops the old market\'s data and subscriptions', { skip: !chromium }, async () => {
  await page.fill('#market-q', 'Juventus');
  await page.waitForSelector('#market-results .row');
  await page.click('#market-results .row');
  await page.waitForFunction((tok) => window.polychart.S.session.token === tok && window.polychart.S.session.loading.done, juve.tokens[0], { timeout: 30000 });
  await idle();
  const r = await S(() => { const p = window.polychart; return { n: p.S.session.bars.length, outs: p.S.insts.map((i) => Object.values(i.out)[0]?.length ?? 0), targets: p.S.targets.length, lines: p.view.targetLines.size }; });
  assert.ok(r.n > 0 && r.outs.every((l) => l === r.n || l === 0), `indicator arrays match the new market: ${JSON.stringify(r)}`);
  assert.equal(r.targets, 0); assert.equal(r.lines, 0);
  await page.waitForTimeout(1200);
  assert.ok(wsRoutes.at(-1).subs.at(-1).assets_ids.includes(juve.tokens[0]));
  // a late tick for the old market changes nothing
  const before = await S(() => window.polychart.S.session.bars.at(-1).close);
  wsRoutes.at(-1).ws.send(JSON.stringify({ event_type: 'last_trade_price', asset_id: fed.tokens[0], price: '0.99', size: '1', timestamp: String(Date.now()) }));
  await idle();
  assert.equal(await S(() => window.polychart.S.session.bars.at(-1).close), before);
  await shot('10-juventus');
});

test('"btc 5 min" lists the live Bitcoin 5-minute window first, and Enter opens it', { skip: !chromium }, async () => {
  await page.fill('#market-q', '');
  await page.fill('#market-q', 'btc 5 min');
  await page.waitForSelector('#market-results .row .badge');
  const rows = await page.locator('#market-results .row').allInnerTexts();
  const w = Math.floor(Date.now() / 300000) * 300;
  assert.match(rows[0], /^LIVE/);
  assert.ok(rows[0].includes(`Bitcoin Up or Down - ${new Date(w * 1000).toISOString().slice(11, 16)} UTC`), rows[0]);
  assert.match(rows[1], /^NEXT/);
  assert.ok(rows.at(-1).includes('MicroStrategy'), 'old text-search hits come after the live windows');
  await shot('11-btc-5min-search');
  await page.press('#market-q', 'Enter');
  await page.waitForFunction((slug) => window.polychart.S.market?.slug === slug, `btc-updown-5m-${w}`);
  assert.equal(await S(() => new URL(location.href).searchParams.get('market')), 'btc-updown-5m', 'the URL follows the series, not one window');
});

test('when a 5-minute window ends the chart rolls to the next one on the same outcome', { skip: !chromium }, async () => {
  const ts = Math.floor(Date.now() / 1000) - 298; // ends in ~2 s
  await page.evaluate((t) => { const p = window.polychart; p.openMarket({ ...p.S.market, slug: `btc-updown-5m-${t}`, endTs: t + 300 }, 1); }, ts);
  await page.waitForFunction((slug) => window.polychart.S.market?.slug === slug, `btc-updown-5m-${ts + 300}`, { timeout: 15000 });
  const r = await S(() => ({ oi: window.polychart.S.oi, live: window.polychart.S.market.live, tok: window.polychart.S.session.token }));
  assert.equal(r.oi, 1, 'still charting Down');
  assert.equal(r.live, 'live');
  assert.ok(r.tok.startsWith(String(ts + 300)), 'the new window\'s own token');
  assert.ok(wsRoutes.at(-1).subs.length > 0);
});

test('strike panel: crossings and trend from live Chainlink ticks, tick by tick', { skip: !chromium }, async () => {
  // The live window is open (previous test). Make sure it has run 12 s so the ticks below are inside it.
  const w = await S(() => window.polychart.S.market.slug.split('-').at(-1) * 1);
  const wait = (w + 12) * 1000 - Date.now(); if (wait > 0) await page.waitForTimeout(wait);
  await page.waitForFunction(() => !document.querySelector('#strike-panel').hidden);
  assert.equal(await page.locator('#strike-btn').isHidden(), false, 'the Strike button shows on an Up/Down window');
  await page.waitForFunction(() => window.polychart.strike.tracker?.strikeSource === 'polymarket', null, { timeout: 8000 });
  const sock = rtds.at(-1);
  assert.deepEqual(sock.subs[0], { action: 'subscribe', subscriptions: [{ topic: 'crypto_prices_chainlink', type: '*' }] });
  // strike 95,000: 95010 + | 94990 - (x1) | 95020 + (x2) | 95030 + | 94980 - (x3) | 95040 + (x4)
  const prices = [95010, 94990, 95020, 95030, 94980, 95040], t0 = Date.now() - 7000;
  const lags = [];
  for (let i = 0; i < prices.length; i++) {
    sock.ws.send(JSON.stringify({ topic: 'crypto_prices_chainlink', type: 'update', timestamp: Date.now(), payload: { symbol: 'btc/usd', timestamp: t0 + i * 1000, value: prices[i] } }));
    // the number on screen follows each tick
    const sent = Date.now();
    await page.waitForFunction((n) => document.querySelector('#strike-panel .sp-row .sp-val')?.textContent === String(n), [0, 1, 2, 2, 3, 4][i], { timeout: 3000, polling: 'raf' });
    lags.push(Date.now() - sent);
  }
  const txt = await page.locator('#strike-panel').innerText();
  assert.match(txt, /Strike distance[\s\S]*▲ \+\$40\.00/i);
  assert.match(txt, /\+4\.2 bp · Up winning now/);
  assert.match(txt, /\$95,000\.00[\s\S]*Polymarket's price to beat/);
  assert.match(txt, /Strike-price crossings[\s\S]*4\s/);
  assert.match(txt, /Threshold crossings[\s\S]*0\s/, 'never left the ±5 bp band');
  assert.match(txt, /Zero-crossing rate[\s\S]*80\.0%[\s\S]*4 of 5 steps/);
  assert.match(txt, /Directional bias[\s\S]*\+20%/i, '3 up-ticks and 2 down-ticks');
  assert.match(await page.locator('#strike-btn').innerText(), /\+4\.2 bp · 4×/);
  console.log(`screen updated ${lags.join(', ')} ms after each tick was sent`);
  assert.ok(Math.max(...lags) < 1000, 'each tick reaches the screen within a second, end to end in the test harness');
  // Definitions are one click away
  await page.click('#strike-panel button[title="Definitions of every number"]');
  assert.match(await page.locator('#strike-panel .sp-defs').innerText(), /Directional efficiency ratio \(Kaufman\)/);
  await shot('14-strike-panel');
  await page.click('#strike-panel button[title="Definitions of every number"]');
});

test('whales: which side they favor, their sells on the chart, and a live sell alert', { skip: !chromium }, async () => {
  await page.goto(`http://127.0.0.1:${PORT}/?market=mlb-lad-atl-2026-08-27&outcome=0&tf=5m`);
  await page.waitForFunction(() => window.polychart?.S.session?.loading.done && window.polychart.whales.loaded, null, { timeout: 30000 });
  await page.click('#whales-btn');
  // These trades are from August; the default 24 h lookback is empty, so look at all of them.
  await page.selectOption('#whales-panel .wset select', 'all');
  await page.waitForFunction(() => window.polychart.whales.loaded);
  await idle();
  const txt = await page.locator('#whales-panel').innerText();
  assert.match(txt, /2 whale wallets/);
  assert.match(txt, /Atlanta Braves 100% · \$272K/, 'the whales favor the Braves');
  assert.match(txt, /trader10/);
  // Python, per wallet per minute: 45 fills -> 85,445 sh for $12,816.73 and 6,023 sh for $783.04.
  assert.match(txt, /trader12 sold 85,445 Los Angeles Dodgers at 15\.0¢ avg = \$13K/);
  assert.match(txt, /trader12 sold 6,023 Los Angeles Dodgers at 13\.0¢ avg = \$783/);
  assert.match(txt, /trader10 sold 369,746 Atlanta Braves at 99\.9¢ avg = \$369K/);
  assert.match(txt, /Top holders now[\s\S]*Atlanta Braves 75%/i, 'holders: 36,000 Braves shares vs 12,000 Dodgers');
  assert.match(await page.locator('#whales-btn').innerText(), /Atlanta Braves 100%/);
  const marks = await S(() => window.polychart.view.markerSets.whales.map((m) => m.text));
  assert.equal(marks.length, 3, 'one marker per whale, side and 5-minute bar');
  assert.ok(marks.every((m) => m.startsWith('🐋 SELL')));
  await shot('12-whales');

  // Live: a whale sells; the WebSocket trade (no wallet) triggers a poll that finds who it was.
  const now = Math.floor(Date.now() / 1000);
  whaleExtra.push({ ...WHALE.rows.find((r) => r.name === 'trader12'), timestamp: now, size: 20000, price: 0.2, transactionHash: '0xlive' });
  wsRoutes.at(-1).ws.send(JSON.stringify({ event_type: 'last_trade_price', asset_id: WHALE.tokens[0], price: '0.20', size: '20000', side: 'SELL', timestamp: String(now * 1000) }));
  await page.waitForFunction(() => document.querySelector('#toasts').innerText.includes('Whale'), null, { timeout: 8000 });
  assert.match(await page.locator('#toasts').innerText(), /Whale trader12 sold 20,000 Los Angeles Dodgers \(\$4\.0K\) at 20\.0¢/);
  assert.equal(await S(() => window.polychart.view.markerSets.whales.length), 4);

  // The Whale Flow indicator: the Braves whale's buy is a big negative bar on the Dodgers chart.
  const flow = await S(() => { const i = window.polychart.addIndicator('wflow'); return { ok: i.status.ok, min: Math.min(...i.out.net.filter((v) => v !== null)) }; });
  assert.ok(flow.ok);
  assert.ok(flow.min < -190000, `min ${flow.min}`);
  await shot('13-whale-flow');
});
