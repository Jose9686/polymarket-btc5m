// Polymarket's public, read-only endpoints (no key, no orders):
//   Gamma     gamma-api.polymarket.com   market metadata, search, outcome token ids
//   CLOB      clob.polymarket.com        /prices-history (price samples), /book (order book)
//   Data API  data-api.polymarket.com    /trades (real executions: price, size, time)
// When the page is served by serve.py, calls go through its same-origin proxy
// (/api/gamma, /api/clob, /api/data), which also caches them on disk.

export const SIX_MONTHS = 183 * 86400;

import { parseQuery, parseSlug, slugFor, windowStart, INTERVALS } from './recurring.js';

const DIRECT = { gamma: 'https://gamma-api.polymarket.com', clob: 'https://clob.polymarket.com', data: 'https://data-api.polymarket.com', web: 'https://polymarket.com', coinbase: 'https://api.exchange.coinbase.com', us: 'https://gateway.polymarket.us', kalshi: 'https://api.elections.kalshi.com/trade-api/v2' };

// Gamma sometimes carries the price to beat in the event's metadata.
function ptb(m) {
  const v = parseFloat(m.eventMetadata?.priceToBeat ?? m.events?.[0]?.eventMetadata?.priceToBeat);
  return Number.isFinite(v) && v > 0 ? v : null;
}

export class PolymarketAPI {
  constructor({ proxy = true, fetchImpl, now } = {}) {
    this.base = proxy ? { gamma: '/api/gamma', clob: '/api/clob', data: '/api/data', web: '/api/web', coinbase: '/api/coinbase', us: '/api/us', kalshi: '/api/kalshi' } : DIRECT;
    this.fetch = fetchImpl || ((...a) => fetch(...a));
    this.now = now || (() => Math.floor(Date.now() / 1000));
    this.cache = new Map(); // url -> {exp, value}
    this.inflight = new Map(); // url -> Promise (dedupes identical concurrent requests)
  }

  async json(host, path, { ttl = 30, signal } = {}) {
    const url = this.base[host] + path;
    const hit = ttl > 0 && this.cache.get(url); // ttl 0 = must be fresh, even if a cached copy exists
    if (hit && hit.exp > Date.now()) return hit.value;
    if (this.inflight.has(url)) return this.inflight.get(url);
    const p = (async () => {
      const r = await this.fetch(url, { signal });
      if (!r.ok) {
        const e = new Error(`${host} ${r.status}: ${(await r.text().catch(() => '')).slice(0, 200)}`);
        e.status = r.status; throw e;
      }
      const v = await r.json();
      if (ttl > 0) {
        this.cache.set(url, { exp: Date.now() + ttl * 1000, value: v });
        if (this.cache.size > 2000) this.cache.delete(this.cache.keys().next().value);
      }
      return v;
    })();
    this.inflight.set(url, p);
    try { return await p; } finally { this.inflight.delete(url); }
  }

  // ---------- markets ----------
  static normalizeMarket(m) {
    const parse = (x) => { try { return Array.isArray(x) ? x : JSON.parse(x || '[]'); } catch { return []; } };
    const ts = (x) => (x ? Math.floor(Date.parse(x) / 1000) : null);
    return {
      id: m.id, conditionId: m.conditionId, question: m.question || m.title, slug: m.slug,
      outcomes: parse(m.outcomes), tokens: parse(m.clobTokenIds), prices: parse(m.outcomePrices).map(Number),
      endTs: ts(m.endDate || m.endDateIso), startTs: ts(m.startDate || m.createdAt), closed: !!m.closed, active: !!m.active,
      image: m.icon || m.image || '', volume: +m.volume || 0, eventSlug: m.events?.[0]?.slug || m.eventSlug || '',
      priceToBeat: ptb(m),
    };
  }

  // Accepts a polymarket.com URL, an event or market slug, a condition id, an outcome token id, or free text.
  async resolve(input) {
    const q = String(input || '').trim();
    if (!q) return [];
    const norm = (list) => (list || []).map(PolymarketAPI.normalizeMarket).filter((m) => m.tokens.length);
    const url = q.match(/polymarket\.com\/(?:[a-z]{2}\/)?event\/([^/?#]+)(?:\/([^/?#]+))?/i);
    if (url) {
      if (url[2]) { const r = norm(await this.json('gamma', `/markets?slug=${encodeURIComponent(url[2])}`, { ttl: 300 })); if (r.length) return r; }
      return this.eventMarkets(url[1]);
    }
    if (/^0x[0-9a-f]{64}$/i.test(q)) return norm(await this.json('gamma', `/markets?condition_ids=${q}`, { ttl: 300 }));
    if (/^\d{30,}$/.test(q)) return norm(await this.json('gamma', `/markets?clob_token_ids=${q}`, { ttl: 300 }));
    const series = parseSlug(q);
    if (series && series.ts === null) return this.upDownWindows([series]); // 'btc-updown-5m' = the live window
    if (/^[a-z0-9-]+$/.test(q) && q.includes('-')) {
      const r = norm(await this.json('gamma', `/markets?slug=${encodeURIComponent(q)}`, { ttl: 300 }));
      if (r.length) return r;
      const e = await this.eventMarkets(q);
      if (e.length) return e;
    }
    const rec = parseQuery(q);
    if (rec) {
      // "btc 5 min": the live window(s) first, then whatever text search finds.
      const [live, found] = await Promise.all([this.upDownWindows(rec).catch(() => []), this.search(q).catch(() => [])]);
      const seen = new Set(live.map((m) => m.conditionId));
      return [...live, ...found.filter((m) => !seen.has(m.conditionId))];
    }
    return this.search(q);
  }

  // The live window of each recurring Up/Down series, then the next one. Slugs are computed from the
  // clock, so one Gamma call covers them all. A window not listed yet is simply absent; when the
  // live one is missing (listing lags the clock) the one that just ended stands in for it.
  async upDownWindows(series, { now = this.now() } = {}) {
    const want = [];
    for (const { coin, iv } of series) {
      const sec = INTERVALS[iv], w = windowStart(now, sec);
      want.push({ coin, iv, sec, slots: [w, w + sec, w - sec] });
    }
    const slugs = want.flatMap((x) => x.slots.map((t) => slugFor(x.coin, x.iv, t)));
    const rows = await this.json('gamma', `/markets?${slugs.map((x) => `slug=${x}`).join('&')}`, { ttl: 10 });
    const by = new Map((Array.isArray(rows) ? rows : []).map((m) => [m.slug, PolymarketAPI.normalizeMarket(m)]));
    const out = [];
    for (const x of want) {
      const [cur, next, prev] = x.slots.map((t) => by.get(slugFor(x.coin, x.iv, t)));
      const tag = (m, state) => m && m.tokens.length && out.push({ ...m, eventSlug: m.eventSlug || m.slug, live: state });
      if (cur) tag(cur, 'live'); else tag(prev, 'ended');
      tag(next, 'next');
    }
    // Every series' live window before any 'next' one.
    const rank = { live: 0, ended: 1, next: 2 };
    return out.sort((a, b) => rank[a.live] - rank[b.live]);
  }

  // Polymarket's own price to beat (the Chainlink open) of an Up/Down window, from the endpoint its
  // website uses: polymarket.com/api/crypto/crypto-price. null until Polymarket has published it.
  // Same call as scripts/poly5m_backfill.py. 'fifteen' verified 2026-11-19 (any other name silently returns another series).
  async priceToBeat(slug) {
    const s = parseSlug(slug);
    if (!s || s.ts === null) return null;
    const iso = (t) => new Date(t * 1000).toISOString().replace(/\.\d{3}Z$/, 'Z');
    const variant = s.iv === '5m' ? 'fiveminute' : 'fifteen';
    const j = await this.json('web', `/api/crypto/crypto-price?symbol=${s.coin.toUpperCase()}&eventStartTime=${iso(s.ts)}&variant=${variant}&endDate=${iso(s.ts + s.sec)}&twapEnabled=true&twapLookbackSeconds=60`, { ttl: 0 }); // the TWAP pair is what polymarket.com shows (without it: a spot open, $40 off on 2026-11-18)
    const v = parseFloat(j?.openPrice);
    return Number.isFinite(v) && v > 0 ? v : null;
  }

  // The window that starts when this one ends. Retries while Gamma has not listed it yet.
  async nextWindow(m, { tries = 6, waitMs = 3000, sleep = (ms) => new Promise((r) => setTimeout(r, ms)) } = {}) {
    const s = parseSlug(m.slug);
    if (!s || s.ts === null) return null;
    const slug = slugFor(s.coin, s.iv, s.ts + s.sec);
    for (let i = 0; i < tries; i++) {
      const rows = await this.json('gamma', `/markets?slug=${slug}`, { ttl: 0 }).catch(() => []);
      const n = (Array.isArray(rows) ? rows : []).map(PolymarketAPI.normalizeMarket).find((x) => x.tokens.length);
      if (n) return { ...n, eventSlug: n.eventSlug || n.slug, live: 'live' };
      if (i < tries - 1) await sleep(waitMs);
    }
    return null;
  }

  async eventMarkets(slug) {
    const ev = await this.json('gamma', `/events?slug=${encodeURIComponent(slug)}`, { ttl: 300 });
    const e = Array.isArray(ev) ? ev[0] : ev;
    return (e?.markets || []).map((m) => PolymarketAPI.normalizeMarket({ ...m, events: [{ slug }] })).filter((m) => m.tokens.length);
  }

  async search(text) {
    const r = await this.json('gamma', `/public-search?q=${encodeURIComponent(text)}&limit_per_type=12`, { ttl: 120 });
    const out = [];
    for (const e of r?.events || []) for (const m of e.markets || []) {
      const n = PolymarketAPI.normalizeMarket({ ...m, events: [{ slug: e.slug }] });
      if (n.tokens.length) out.push(n);
    }
    // Gamma ranks by text relevance and mixes in markets that closed years ago; open ones first.
    return out.map((m, i) => [m, i]).sort((a, b) => (a[0].closed - b[0].closed) || (a[1] - b[1])).map((x) => x[0]);
  }

  async trending(limit = 30) {
    const r = await this.json('gamma', `/markets?active=true&closed=false&order=volume24hr&ascending=false&limit=${limit}`, { ttl: 120 });
    return (r || []).map(PolymarketAPI.normalizeMarket).filter((m) => m.tokens.length);
  }

  // ---------- price history ----------
  // One request per UTC-aligned chunk, so every chunk is cacheable and past chunks never change.
  static chunkSpan(fidelity) { return Math.max(1, Math.min(30, fidelity)) * 86400; }

  async historyChunk(token, start, end, fidelity, signal) {
    const done = end < this.now() - 120; // a chunk that ended is immutable
    const r = await this.json('clob', `/prices-history?market=${token}&startTs=${start}&endTs=${end}&fidelity=${fidelity}`, { ttl: done ? 86400 : 20, signal });
    return (r?.history || []).map((h) => ({ t: +h.t, p: +h.p }));
  }

  // Newest chunk first; onChunk(samples) after each so the chart can draw before the six months arrive.
  async priceHistory(token, { fidelity, from, to, onChunk, signal, concurrency = 4 }) {
    const span = PolymarketAPI.chunkSpan(fidelity);
    const chunks = [];
    for (let s = Math.floor(to / span) * span; s + span > from; s -= span) chunks.push([Math.max(s, from), Math.min(s + span - 1, to)]);
    let next = 0, emptyRun = 0, stop = false, seen = false;
    const worker = async () => {
      while (!stop && next < chunks.length) {
        const [a, b] = chunks[next++];
        let samples;
        try { samples = await this.historyChunkAdaptive(token, a, b, fidelity, signal); }
        catch (e) { if (e.name === 'AbortError') throw e; samples = []; onChunk?.([], { error: e.message, start: a, end: b }); continue; }
        // Many consecutive empty chunks going back, after data was seen = before the market existed.
        if (samples.length) { seen = true; emptyRun = 0; } else emptyRun++;
        if (seen && emptyRun >= 6) stop = true;
        onChunk?.(samples, { start: a, end: b });
      }
    };
    await Promise.all(Array.from({ length: concurrency }, worker));
  }

  // The API rejects some long ranges at fine fidelity; halve the range until it accepts.
  async historyChunkAdaptive(token, a, b, fidelity, signal, depth = 0) {
    try { return await this.historyChunk(token, a, b, fidelity, signal); }
    catch (e) {
      if (e.status !== 400 || depth > 4 || b - a < 3600) throw e;
      const m = Math.floor((a + b) / 2);
      return [...await this.historyChunkAdaptive(token, a, m, fidelity, signal, depth + 1), ...await this.historyChunkAdaptive(token, m + 1, b, fidelity, signal, depth + 1)];
    }
  }

  // ---------- trades (real executions) ----------
  // A Data API trade row -> the chart's shape. v2 (since 2026-11-02, v1 retired) answers in snake_case
  // (proxy_wallet, token_id, outcome_index, transaction_hash); the v1 camelCase names are still read.
  static tradeRow(x) {
    const oi = x.outcomeIndex ?? x.outcome_index;
    return { t: +x.timestamp, price: +x.price, size: +x.size, side: x.side, asset: String(x.asset ?? x.token_id), outcomeIndex: oi, tx: x.transactionHash ?? x.transaction_hash,
      wallet: String(x.proxyWallet ?? x.proxy_wallet ?? '').toLowerCase(), name: x.name || x.pseudonym || '', outcome: x.outcome || '' };
  }

  // One page of Data API v2 /trades for a market, newest first: {rows, next} (next = cursor or null).
  async tradesPage(conditionId, { limit = 500, cursor = null, ttl = 15, signal } = {}) {
    const q = `/v2/trades?condition=${conditionId}&taker_only=true&limit=${limit}${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ''}`;
    const r = await this.json('data', q, { ttl, signal });
    const data = Array.isArray(r) ? r : Array.isArray(r?.data) ? r.data : [];
    const pg = r?.pagination || {};
    return { rows: data.map(PolymarketAPI.tradeRow), next: pg.has_more === false ? null : pg.next_cursor || null };
  }

  // The newest page of trades, never from the browser cache (whale panel polling).
  async recentTrades(conditionId, { limit = 500, signal } = {}) {
    return (await this.tradesPage(conditionId, { limit, ttl: 0, signal })).rows;
  }

  // Top holders of each outcome token right now (Data API v2 /holders), in the v1 shape js/whales.js
  // reads: [{token, holders:[{proxyWallet, amount, outcomeIndex, name, pseudonym}]}].
  async holders(conditionId, { limit = 20, signal } = {}) {
    const r = await this.json('data', `/v2/holders?condition=${conditionId}&limit=${limit}`, { ttl: 10, signal });
    const groups = Array.isArray(r) ? r : Array.isArray(r?.data) ? r.data : [];
    return groups.map((g) => ({ token: String(g.token ?? g.token_id), holders: (g.holders || []).map((h) => ({
      proxyWallet: h.proxyWallet ?? h.proxy_wallet, amount: +h.amount, outcomeIndex: h.outcomeIndex ?? h.outcome_index, name: h.name || '', pseudonym: h.pseudonym || '' })) }));
  }

  // Returns {trades, coverageStart, complete}. coverageStart is the time from which the
  // returned list is the COMPLETE trade record; before it volume is unknown.
  // error: set when the FIRST page failed, so "Polymarket has no trades" and "the request failed"
  // are never confused (a later page failing stops the walk; the record is then incomplete).
  async trades(conditionId, { since, maxPages = 30, signal, onPage } = {}) {
    const all = [];
    let complete = false, cursor = null, error = null;
    for (let page = 0; page < maxPages; page++) {
      let r;
      try { r = await this.tradesPage(conditionId, { limit: 500, cursor, ttl: page === 0 ? 15 : 300, signal }); }
      catch (e) { if (e.name === 'AbortError') throw e; if (page === 0) error = e.message; break; }
      all.push(...r.rows);
      onPage?.(all);
      if (!r.next || !r.rows.length) { complete = true; break; }
      if (since && r.rows[r.rows.length - 1].t < since) { complete = true; break; }
      cursor = r.next;
    }
    all.sort((a, b) => a.t - b.t);
    // Complete: every trade since `since` (or since the market began) is here. Incomplete: only from
    // one second after the oldest trade we reached, since that second itself may be partial.
    const coverageStart = complete ? (since ?? 0) : all.length ? all[0].t + 1 : null;
    return { trades: since ? all.filter((t) => t.t >= since) : all, coverageStart, complete, error };
  }

  // Polymarket US (gateway.polymarket.us, public, no login): the market the owner's phone app trades. It
  // settles on CF Benchmarks' BRTI, averaged over the last minute; its target and window are the
  // exchange's own numbers. Its book holds only Up (Yes); Down = 1 - Up.
  static usSlug(coin, startSec, iv = '5m') {
    const d = new Date(startSec * 1000).toISOString(); // 2026-11-18T07:20:00.000Z
    // each market has its own prefix (measured 2026-12-01; markets.py on the server): BTC cpc-btc, ETH cpceth-eth, ...
    const pre = { btc: 'cpc', eth: 'cpceth', sol: 'cpcsol', xrp: 'cpcxrp', gold: 'cpausp', silver: 'cpagsp', wti: 'cpwtif', natgas: 'cpngf' }[coin] || 'cpc';
    return `${pre}-${coin}-updown-${iv}-${d.slice(0, 10)}-${d.slice(11, 13)}${d.slice(14, 16)}z`; // 15m verified 2026-11-19
  }
  async usMarket(coin, startSec, signal, iv = '5m') {
    const slug = PolymarketAPI.usSlug(coin, startSec, iv);
    const j = await this.json('us', `/v1/market/slug/${slug}`, { ttl: 0, signal });
    const m = j?.market, a = m?.assetPriceTerms;
    if (!m || !a) return null;
    const num = (x) => { const v = parseFloat(x?.value ?? x); return Number.isFinite(v) ? v : null; };
    return { slug, start: Date.parse(a.windowStart) / 1000, end: Date.parse(a.windowEnd) / 1000, target: num(a.priceToBeat),
      settle: num(a.settlementPrice), index: a.indexSymbol, status: m.status,
      bid: num(m.bestBidQuote?.px ?? m.bestBidQuote), ask: num(m.bestAskQuote?.px ?? m.bestAskQuote) }; // Up side; used when /book is down
  }
  // Kalshi's 15-minute market for the window that opens at startSec (KXBTC15M ...). Same strike and close as
  // Polymarket US (both: 60-second BRTI average; checked to the cent 2026-11-19). Up = Yes.
  async kalshi15(coin, startSec, { settled = false, signal } = {}) {
    const series = `KX${coin.toUpperCase()}15M`;
    const j = await this.json('kalshi', `/markets?series_ticker=${series}&status=${settled ? 'settled' : 'open'}&limit=${settled ? 8 : 4}`, { ttl: settled ? 10 : 2, signal });
    const m = (j?.markets || []).find((x) => Date.parse(x.open_time) / 1000 === startSec);
    if (!m) return null;
    const num = (x) => { const v = parseFloat(x); return Number.isFinite(v) ? v : null; };
    return { ticker: m.ticker, start: startSec, end: Date.parse(m.close_time) / 1000, strike: num(m.floor_strike), bid: num(m.yes_bid_dollars), ask: num(m.yes_ask_dollars),
      last: num(m.last_price_dollars), settle: num(m.expiration_value), result: m.result || null };
  }
  // Live US bid/ask from serve.py's socket relay (usstream.py). null = no fresh data (204), the relay is off,
  // or this page talks to the exchange directly: the caller then polls REST as before.
  async usLive(slug, signal) {
    if (this.base.us !== '/api/us') return null;
    const r = await this.fetch(`/api/us/live?slug=${encodeURIComponent(slug)}`, { signal, cache: 'no-store' });
    if (r.status !== 200) return null;
    const j = await r.json();
    const num = (x) => (typeof x === 'number' && Number.isFinite(x) ? x : null);
    return { bid: num(j.bid), ask: num(j.ask), last: num(j.last), ts: num(j.ts_ms) };
  }
  async usBook(slug, signal) {
    const j = await this.json('us', `/v1/markets/${slug}/book`, { ttl: 1, signal });
    const d = j?.marketData; if (!d) return null;
    const lv = (l) => ({ price: parseFloat(l.px?.value), size: parseFloat(l.qty) });
    const bids = (d.bids || []).map(lv), asks = (d.offers || []).map(lv);
    return { bids, asks, bid: bids[0]?.price ?? null, ask: asks[0]?.price ?? null, ts: Date.parse(d.transactTime) || null };
  }

  async book(token, signal) {
    return this.json('clob', `/book?token_id=${token}`, { ttl: 2, signal });
  }
}
