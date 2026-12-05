// node --test app/tests/datav2.test.mjs
// Data API v2 (v1 retired 2026-11-02). The rows below were measured live from the server on
// 2026-11-18 for btc-updown-5m-1794982800 (trimmed to the fields the chart reads).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { PolymarketAPI } from '../js/api.js';
import { summarizeHolders, normTrade } from '../js/whales.js';

const C = '0x4e515f456976598fea86fe068006d44065dd6533c040d05c8e0c4f71740c3c10';
const T1 = '7923560348339772479530086583698710507147834028015761458813986733560928447826', T0 = '12564311267658598123035974299034711777168049201770750131022080225441176843810';
const PAGE1 = { data: [
  { proxy_wallet: '0x01221b892f9cabd56affeb786653f3f3f102fba5', side: 'SELL', token_id: T1, condition_id: C, size: 2.08, price: 0.99, timestamp: 1794983102, outcome: 'Down', outcome_index: 1, name: 'trader7', pseudonym: 'trader8', transaction_hash: '0x8625f2a824fede00fc2464bc5a27c51d9e81017dadaef4970b776436f6832788' },
  { proxy_wallet: '0x3836a4709dbd18ecaf2b242aeffd90389649918d', side: 'SELL', token_id: T1, condition_id: C, size: 5.08, price: 0.99, timestamp: 1794983090, outcome: 'Down', outcome_index: 1, name: 'trader9', pseudonym: 'trader10', transaction_hash: '0xc4bf' },
], pagination: { limit: 2, offset: 0, has_more: true, next_cursor: 'eyJkYXRh' } };
const PAGE2 = { data: [{ proxy_wallet: '0xadcd5faaef36fe7805393d81e938dc590bde1da7', side: 'SELL', token_id: T1, condition_id: C, size: 16.12, price: 0.99, timestamp: 1794983080, outcome: 'Down', outcome_index: 1, transaction_hash: '0xaa' }],
  pagination: { limit: 500, offset: 2, has_more: false, next_cursor: null } };
const HOLDERS = { data: [
  { token_id: T0, holders: [{ proxy_wallet: '0x9aeaa90ef8a96fa61f15955031eccf2fc6a1d8a4', token_id: T0, pseudonym: 'trader11', amount: 2079.622281, outcome_index: 0, name: 'trader12' }] },
  { token_id: T1, holders: [{ proxy_wallet: '0x5f006a1474504aeeadb96406bf5fa58871167cd8', token_id: T1, pseudonym: '', amount: 327.837504, outcome_index: 1, name: '' }] },
] };

function api(log) {
  return new PolymarketAPI({ fetchImpl: async (url) => {
    log.push(url);
    const u = new URL(url, 'http://x');
    const body = u.pathname === '/api/data/v2/holders' ? HOLDERS : u.searchParams.get('cursor') === 'eyJkYXRh' ? PAGE2 : PAGE1;
    return { ok: true, status: 200, json: async () => body, text: async () => '' };
  } });
}

test('trades: v2 paths and params, snake_case rows mapped, cursor walked to the end', async () => {
  const log = [], r = await api(log).trades(C);
  assert.match(log[0], /^\/api\/data\/v2\/trades\?condition=0x4e51.*&taker_only=true&limit=500$/);
  assert.match(log[1], /&cursor=eyJkYXRh$/);
  assert.equal(log.length, 2);
  assert.equal(r.complete, true); assert.equal(r.error, null);
  assert.deepEqual(r.trades.map((t) => t.t), [1794983080, 1794983090, 1794983102]);
  const t = r.trades[2];
  assert.equal(t.asset, T1); assert.equal(t.outcomeIndex, 1); assert.equal(t.wallet, '0x01221b892f9cabd56affeb786653f3f3f102fba5'); assert.equal(t.tx.slice(0, 6), '0x8625');
  const n = normTrade(t);
  assert.equal(n.oi, 1); assert.equal(n.side, 'SELL'); assert.ok(Math.abs(n.usd - 2.0592) < 1e-9);
});

test('recentTrades: one page, no cache', async () => {
  const log = [], rows = await api(log).recentTrades(C);
  assert.equal(rows.length, 2); assert.equal(log.length, 1);
});

test('holders: v2 answer reshaped for summarizeHolders', async () => {
  const log = [], raw = await api(log).holders(C);
  assert.match(log[0], /^\/api\/data\/v2\/holders\?condition=0x4e51.*&limit=20$/);
  assert.equal(raw[0].token, T0); assert.equal(raw[0].holders[0].proxyWallet, '0x9aeaa90ef8a96fa61f15955031eccf2fc6a1d8a4');
  const s = summarizeHolders(raw, { tokens: [T0, T1] });
  assert.ok(Math.abs(s.total - (2079.622281 + 327.837504)) < 1e-6); assert.equal(s.favors, 0);
});
