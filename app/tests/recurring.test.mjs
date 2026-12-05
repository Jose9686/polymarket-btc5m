// Unit tests for the recurring Up/Down market finder: node --test app/tests/recurring.test.mjs
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { parseQuery, parseSlug, slugFor, windowStart } from '../js/recurring.js';
import { PolymarketAPI } from '../js/api.js';

test('free text that asks for a 5- or 15-minute Up/Down series', () => {
  const one = (t) => JSON.stringify(parseQuery(t));
  for (const t of ['btc 5 min', 'BTC 5 min', 'bitcoin 5m', 'btc 5-minute up or down', 'btc5m', 'Bitcoin 5 minutes', 'btc 5'])
    assert.equal(one(t), '[{"coin":"btc","iv":"5m"}]', t);
  assert.equal(one('eth 15 minutes'), '[{"coin":"eth","iv":"15m"}]');
  assert.equal(one('sol 15m'), '[{"coin":"sol","iv":"15m"}]');
  assert.equal(one('bitcoin up or down'), '[{"coin":"btc","iv":"5m"},{"coin":"btc","iv":"15m"}]');
  for (const t of ['bitcoin 100k', 'MicroStrategy 5000 btc', 'trump', '5 min', 'btc above 70000', ''])
    assert.equal(parseQuery(t), null, t);
});

test('slugs: built from the window start, parsed back, and the series slug means "live"', () => {
  assert.equal(windowStart(1761892499, 300), 1761892200);
  assert.equal(slugFor('btc', '5m', 1761892200), 'btc-updown-5m-1761892200');
  assert.deepEqual(parseSlug('btc-updown-5m-1761892200'), { coin: 'btc', iv: '5m', sec: 300, ts: 1761892200 });
  assert.deepEqual(parseSlug('eth-updown-15m'), { coin: 'eth', iv: '15m', sec: 900, ts: null });
  assert.equal(parseSlug('will-trump-win'), null);
  assert.equal(parseSlug('cpc-btc-updown-5m-2026-10-31-0630z'), null, 'polymarket.us slugs are a different venue');
});

// A fake Gamma that lists the given window starts and returns closed junk for text search.
function fakeApi(listed, now) {
  const calls = [];
  const mk = (slug) => { const ts = +slug.split('-').at(-1); return { id: slug, slug, question: `Bitcoin Up or Down ${ts}`, conditionId: `0x${ts}`, outcomes: '["Up","Down"]', clobTokenIds: `["${ts}1","${ts}2"]`, outcomePrices: '["0.5","0.5"]', endDate: new Date((ts + 300) * 1000).toISOString(), active: true, closed: false }; };
  const old = { id: 'o', slug: 'mstr', question: 'MicroStrategy purchases >5000 BTC?', conditionId: '0xold', outcomes: '["Yes","No"]', clobTokenIds: '["1","2"]', outcomePrices: '["0","1"]', closed: true };
  const open = { ...old, id: 'p', slug: 'btc-100k', question: 'BTC above 100k?', conditionId: '0xopen', closed: false };
  const fetchImpl = async (url) => {
    calls.push(url);
    const u = new URL(url, 'http://x');
    let body = [];
    if (u.pathname.endsWith('/markets')) body = u.searchParams.getAll('slug').filter((s) => listed.includes(+s.split('-').at(-1))).map(mk);
    if (u.pathname.endsWith('/public-search')) body = { events: [{ slug: 'e', markets: [old, open] }] };
    return { ok: true, json: async () => body, text: async () => '' };
  };
  return { api: new PolymarketAPI({ fetchImpl, now: () => now }), calls };
}

test('"btc 5 min" resolves to the live window, then the next, then open text-search hits, closed last', async () => {
  const now = 1761892350, w = 1761892200;
  const { api, calls } = fakeApi([w - 300, w, w + 300], now);
  const list = await api.resolve('btc 5 min');
  assert.deepEqual(list.map((m) => [m.slug, m.live ?? null]), [
    [`btc-updown-5m-${w}`, 'live'], [`btc-updown-5m-${w + 300}`, 'next'], ['btc-100k', null], ['mstr', null]]);
  assert.equal(calls.filter((c) => c.includes('/markets?')).length, 1, 'one Gamma call for all the windows');
});

test('when the live window is not listed yet, the one that just ended stands in', async () => {
  const w = 1761892200;
  const { api } = fakeApi([w - 300], w + 5);
  const list = await api.upDownWindows([{ coin: 'btc', iv: '5m' }]);
  assert.deepEqual(list.map((m) => [m.slug, m.live]), [[`btc-updown-5m-${w - 300}`, 'ended']]);
});

test('the series slug "btc-updown-5m" opens the live window', async () => {
  const w = 1761892200;
  const { api } = fakeApi([w, w + 300], w + 100);
  const list = await api.resolve('btc-updown-5m');
  assert.equal(list[0].slug, `btc-updown-5m-${w}`);
  assert.equal(list[0].live, 'live');
});

test('nextWindow retries until Gamma lists the next window', async () => {
  const w = 1761892200;
  let listed = [w];
  const { api } = fakeApi(listed, w + 299);
  let waits = 0;
  const sleep = async () => { waits++; if (waits === 2) listed.push(w + 300); };
  const n = await api.nextWindow({ slug: `btc-updown-5m-${w}` }, { sleep });
  assert.equal(n.slug, `btc-updown-5m-${w + 300}`);
  assert.equal(waits, 2);
  assert.equal(await api.nextWindow({ slug: 'will-trump-win' }), null);
});
