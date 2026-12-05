#!/usr/bin/env node
// Verify the chart's data path against LIVE Polymarket, with the same modules the page uses.
// Run anywhere that can reach Polymarket (Node 22+, no install):
//
//   node app/tools/verify_live.mjs                       # the most-traded open market
//   node app/tools/verify_live.mjs <url|slug|token> --tf 5m --days 7 --listen 30
//
// It prints PASS/FAIL lines for: the outcome token used, bars on the timeframe's grid,
// each bar's close equal to the last raw sample in its interval, no bar without a sample,
// volume only where trade history covers, indicator warm-up, live WebSocket ticks reaching
// the forming bar, every tick reaching the target check, and the whale panel's data (trade rows
// carry wallets, /holders answers in the shape js/whales.js reads). Exit code 1 on any FAIL.

import { PolymarketAPI } from '../js/api.js';
import { MarketSession } from '../js/store.js';
import { LiveFeed } from '../js/ws.js';
import { tfById, cleanSamples } from '../js/candles.js';
import { IndicatorInstance } from '../js/indicators/engine.js';
import { TargetWatcher, makeTarget } from '../js/targets.js';
import { WhaleBook, summarizeHolders } from '../js/whales.js';

const args = process.argv.slice(2);
const opt = (k, d) => { const i = args.indexOf(`--${k}`); return i >= 0 ? args[i + 1] : d; };
const ref = args.find((a, i) => !a.startsWith('--') && !(i > 0 && args[i - 1].startsWith('--')));
const tf = tfById(opt('tf', '5m'));
const days = +opt('days', 7), listen = +opt('listen', 30), oi = +opt('outcome', 0);
let fails = 0;
const check = (ok, what, detail = '') => { console.log(`${ok ? 'PASS' : 'FAIL'}  ${what}${detail ? '  — ' + detail : ''}`); if (!ok) fails++; };

const api = new PolymarketAPI({ proxy: false });
const markets = ref ? await api.resolve(ref) : await api.trending(5);
if (!markets.length) { console.log('No market found.'); process.exit(1); }
const market = markets[0];
console.log(`Market: ${market.question}\nOutcome: ${market.outcomes[oi]}  token ${market.tokens[oi]}\nTimeframe: ${tf.label}, last ${days} days (the page loads 6 months; --days keeps this check quick)\n`);

const now = Math.floor(Date.now() / 1000);
const s = new MarketSession({ api, market, outcomeIndex: oi, tf });
s.from = Math.max(s.from, now - days * 86400);
const requested = [];
const origChunk = api.historyChunk.bind(api);
api.historyChunk = (token, ...rest) => { requested.push(token); return origChunk(token, ...rest); };
await s.load();
const bars = s.bars;

check(requested.length > 0 && requested.every((t) => t === s.token || t === s.compToken), 'price history requested only for this market\'s outcome tokens', `${requested.length} requests`);
check(bars.length > 0, 'bars built from Polymarket prices-history', `${bars.length} bars, ${s.statusText()}`);
if (tf.sec) {
  check(bars.every((b) => b.time % tf.sec === 0), `every bar starts on the ${tf.label} grid`);
  check(bars.every((b, i) => i === 0 || b.time > bars[i - 1].time), 'bar times strictly increase');
  // Independent re-aggregation from the raw samples.
  const raw = cleanSamples(s.samples);
  const byBucket = new Map();
  for (const x of raw) { const k = Math.floor(x.t / tf.sec) * tf.sec; byBucket.set(k, x.p); }
  const histBars = bars.filter((b) => byBucket.has(b.time));
  check(histBars.length >= bars.length - 2, 'every bar has a real sample in its interval (live bars excepted)', `${bars.length - histBars.length} live-only`);
  const mism = histBars.filter((b) => b.lastT <= raw.at(-1).t && Math.abs(b.close - byBucket.get(b.time)) > 1e-12);
  check(mism.length === 0, 'each bar close = last raw sample of its interval', mism.length ? `${mism.length} mismatches` : '');
  const sp = s.quality.medianSpacing;
  console.log(`      median sample spacing ${sp}s, median samples per bar ${s.quality.medianN}, ${s.quality.missingIntervals} empty intervals left blank`);
}
const volBars = bars.filter((b) => b.volume !== null && b.volume !== undefined);
check(volBars.every((b) => s.coverageStart !== null && b.time >= s.coverageStart), 'volume only inside the trade history\'s coverage',
  s.coverageStart === null ? 'no trades returned' : `${volBars.length}/${bars.length} bars, coverage from ${new Date(s.coverageStart * 1000).toISOString()}${s.tradesComplete ? ' (complete)' : ' (API page limit)'}`);

for (const [id, p] of [['ema', { length: 50 }], ['rsi', { length: 14 }], ['macd', { fast: 12, slow: 26, signal: 9 }], ['bb', { length: 20, mult: 2 }]]) {
  const ind = new IndicatorInstance(id, { params: p });
  ind.computeAll(bars, s.ctx);
  const k = ind.def.plots[0].key, first = ind.out[k]?.findIndex((v) => v !== null) ?? -1, need = ind.def.warmup(p);
  const ok = bars.length < need ? !ind.status.ok && ind.out[k].every((v) => v === null) : first === need - 1;
  check(ok, `${ind.label}: first value after exactly ${need} bars`, `last = ${ind.out[k]?.at(-1)?.toFixed(4)} ${ind.status.message}`);
}

// Whales: the Data API rows carry wallets, and /holders answers in the shape summarizeHolders reads.
{
  const rows = await api.recentTrades(market.conditionId).catch((e) => (check(false, 'Data API /trades for the whale panel', e.message), []));
  if (rows.length) {
    check(rows.every((r) => /^0x[0-9a-f]{40}$/.test(r.wallet)), 'every trade row has a wallet (proxyWallet)', `${rows.length} rows`);
    check(rows.every((r) => r.side === 'BUY' || r.side === 'SELL') && rows.every((r) => +r.outcomeIndex >= 0), 'every trade row has a side and an outcome index');
    const b = new WhaleBook({ minUsd: 500, nOutcomes: market.tokens.length }); b.add(rows);
    const sm = b.summary();
    console.log(`      newest ${rows.length} trades: ${sm.whaleCount} wallets >= $500, favor ${sm.favorUsd.map((v, i) => `${market.outcomes[i]} $${Math.round(v)}`).join(' / ')}, ${sm.sells.length} whale sell fills`);
  }
  try {
    const raw = await api.holders(market.conditionId);
    const hs = summarizeHolders(raw, market);
    check(Array.isArray(raw) && raw.length > 0 && hs.total > 0, 'Data API /holders answers [{token, holders:[{proxyWallet, amount, outcomeIndex}]}]',
      `${hs.outcomes.map((o, i) => `${market.outcomes[i]} ${Math.round(o.shares)} sh in ${o.top.length}`).join(' / ')}; first row keys: ${Object.keys(raw?.[0]?.holders?.[0] || {}).join(',')}`);
  } catch (e) { check(false, 'Data API /holders', e.message); }
}

// Live: WebSocket ticks reach the forming bar and every one reaches the target check.
let ticks = 0, events = 0, checked = 0;
const w = new TargetWatcher();
w.setTargets([makeTarget(0.5)]);
s.on('tick', (t) => { checked++; w.tick(t.source, t.price, t.ts); });
s.on('tail', () => { ticks++; });
const feed = new LiveFeed({ onEvents: (e) => { events += e.length; s.applyLive(e); }, onStatus: (st) => st.state !== 'connecting' && console.log(`      websocket: ${st.state}`) });
feed.subscribe(market.tokens.map(String));
console.log(`\nListening to the live WebSocket for ${listen}s…`);
await new Promise((r) => setTimeout(r, listen * 1000));
feed.close();
check(events > 0, 'live WebSocket events received for this market', `${events} events`);
if (events > 0) {
  check(ticks > 0, 'live events updated the forming bar', `${ticks} updates, last close ${s.bars.at(-1)?.close}`);
  check(checked >= events, 'every event reached the target check', `${checked} stream ticks for ${events} events`);
  try { const mid = await api.json('clob', `/midpoint?token_id=${s.token}`, { ttl: 0 }); console.log(`      CLOB midpoint now ${mid.mid}, chart close ${s.bars.at(-1)?.close}`); } catch {}
}
s.dispose();
console.log(`\n${fails ? fails + ' check(s) FAILED' : 'All checks passed.'}`);
process.exit(fails ? 1 : 0);
