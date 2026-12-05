// One MarketSession = one market + one outcome token + one timeframe. It owns every
// observation the chart and ALL indicators read (one shared, normalized bar array), so
// indicators never fetch on their own and never disagree with the price pane.
// Switching market or timeframe disposes the session: requests are aborted, timers
// cleared, arrays dropped, listeners removed.

import { SIX_MONTHS } from './api.js';
import { cleanSamples, samplesToBars, attachVolume, attachComplement, tradesToTickBars, applyPrice, applyTradeVolume, dataQuality, SECONDS_PER_YEAR } from './candles.js';
import { OrderBook } from './orderbook.js';
import { attachWhaleFlow, signedUsd, WHALE_DEFAULTS } from './whales.js';
import { parseSlug } from './recurring.js';

const hhmm = (t) => new Date(t * 1000).toISOString().slice(11, 16);

export class MarketSession {
  constructor({ api, market, outcomeIndex = 0, tf, now }) {
    this.api = api; this.market = market; this.oi = outcomeIndex; this.tf = tf;
    this.now = now || (() => Math.floor(Date.now() / 1000));
    this.token = String(market.tokens[outcomeIndex]);
    this.compToken = market.tokens.length === 2 ? String(market.tokens[1 - outcomeIndex]) : null;
    this.abort = new AbortController();
    this.listeners = {};
    this.samples = []; this.compSamples = []; this.liveSamples = []; this.compLive = [];
    this.trades = []; this.liveTrades = []; this.tradeKeys = new Set();
    // Trades of EVERY outcome (whale flow needs both sides of a binary market), REST and live.
    this.allTrades = []; this.allKeys = new Set(); this.liveAll = []; this.coverageStart = null; this.tradesComplete = false; this.tradesLoaded = false;
    this.bars = []; this.bookByBar = new Map();
    this.book = new OrderBook(); this.compBook = new OrderBook();
    this.lastDisplayed = null; this.lastCompDisplayed = null;
    this.loading = { history: 0, chunks: 0, done: false, errors: [] };
    // Six months back from now, or from the end of a market that already closed; never before it opened.
    this.to = market.closed && market.endTs ? Math.min(this.now(), market.endTs + 86400) : null;
    this.from = Math.max((this.to ?? this.now()) - SIX_MONTHS, market.startTs ? market.startTs - 86400 : 0);
    this.rebuildTimer = null; this.disposed = false;
    this.tradesError = null; // the Data API request itself failed (not the same as "no trades")
    this.tickPrices = false; // tick chart showing price points because no trade exists yet
    this.windowOpen = parseSlug(market.slug)?.ts ?? null; // recurring Up/Down window: when it opens
  }

  on(ev, fn) { (this.listeners[ev] ||= []).push(fn); return () => { this.listeners[ev] = this.listeners[ev].filter((f) => f !== fn); }; }
  emit(ev, data) { for (const f of this.listeners[ev] || []) f(data); }

  get isTick() { return this.tf.sec === 0; }
  get ctx() {
    const sec = this.isTick ? this.tickSpacing() : this.tf.sec;
    return { tfSec: sec, barsPerYear: SECONDS_PER_YEAR / Math.max(1, sec), endTs: this.market.endTs, availability: this.availability(), market: this.market };
  }

  tickSpacing() {
    const b = this.bars;
    if (b.length < 2) return 60;
    return Math.max(1, (b[b.length - 1].time - b[0].time) / (b.length - 1));
  }

  availability() {
    const hasVol = this.bars.some((b) => b.volume !== null && b.volume !== undefined);
    const q = this.quality || { medianN: 0 };
    return {
      volume: hasVol ? { ok: true } : { ok: false, reason: !this.tradesLoaded ? 'Loading real trades for volume…'
        : this.tradesError ? `Could not load trades from Polymarket (${this.tradesError}).`
        : this.isTick ? 'No trades yet: volume starts with the first trade.'
        : 'No real trade volume available: Polymarket returned no trades for this outcome in the loaded range.' },
      ohlc: this.isTick
        ? { ok: false, reason: 'Tick bars are single trades with no high/low range; use a candle timeframe.' }
        : q.medianN >= 2 ? { ok: true } : { ok: false, reason: `Bars hold a single price sample each (Polymarket samples every ${Math.round((q.medianSpacing || 60) / 60)} min here), so they have no real high/low. Use a longer timeframe.` },
      complement: this.isTick ? { ok: false, reason: 'Not available on the tick chart.' } : this.compToken ? (this.compSamples.length ? { ok: true } : { ok: false, reason: 'Loading the other outcome…' }) : { ok: false, reason: 'This market has more than two outcomes.' },
      book: { ok: true },
      trades: this.isTick ? { ok: false, reason: 'Whale Flow needs candle bars; use a candle timeframe.' } : this.tradesLoaded ? (this.coverageStart === null ? { ok: false, reason: 'Polymarket returned no trades for this market in the loaded range.' } : { ok: true }) : { ok: false, reason: 'Loading real trades…' },
      endDate: this.market.endTs ? { ok: true } : { ok: false, reason: 'Polymarket lists no end date for this market.' },
    };
  }

  // ---------------- loading ----------------
  async load() {
    const sig = this.abort.signal;
    const guard = (p) => p.catch((e) => { if (e.name !== 'AbortError' && !this.disposed) this.loading.errors.push(e.message); });
    this.emit('status', { text: 'Loading Polymarket history…' });
    const tradesP = guard(this.loadTrades(sig));
    if (this.isTick) {
      await tradesP;
      // No trade yet (a window that just opened, or a quiet market): show Polymarket's price instead of nothing.
      if (!this.disposed && !this.trades.length && !this.liveTrades.length) await guard(this.loadTickPrices(sig));
      if (this.disposed) return;
      this.loading.done = true; this.rebuild(); return;
    }
    const fid = this.tf.fidelity;
    const histP = guard(this.api.priceHistory(this.token, {
      fidelity: fid, from: this.from, to: this.to ?? this.now(), signal: sig,
      onChunk: (s, info) => {
        if (this.disposed) return;
        if (info.error) this.loading.errors.push(info.error);
        this.samples.push(...s); this.loading.chunks++;
        this.scheduleRebuild(this.loading.chunks === 1 ? 0 : this.bars.length > 50000 ? 2000 : 400); // big histories redraw less often while loading
      },
    }));
    await histP;
    if (this.compToken) {
      await guard(this.api.priceHistory(this.compToken, {
        fidelity: fid, from: this.from, to: this.to ?? this.now(), signal: sig, concurrency: 2,
        onChunk: (s) => { if (!this.disposed) { this.compSamples.push(...s); this.scheduleRebuild(800); } },
      }));
    }
    await tradesP;
    if (this.disposed) return;
    this.loading.done = true;
    this.rebuild();
  }

  async loadTrades(signal) {
    try {
      const r = await this.api.trades(this.market.conditionId, { since: this.from, signal });
      if (this.disposed) return;
      this.mergeAll(r.trades);
      this.mergeTrades(r.trades.filter((t) => t.asset === this.token));
      this.coverageStart = r.coverageStart; this.tradesComplete = r.complete; this.tradesError = r.error || null;
    } catch (e) {
      if (e.name === 'AbortError' || this.disposed) throw e;
      this.tradesError = e.message;
    }
    this.tradesLoaded = true; // even after a failure, so live trades are still charted
    this.scheduleRebuild(0);
  }

  // Tick chart with no trades: Polymarket's price samples (1-minute fidelity), from the window's open
  // for a recurring Up/Down window, else the last day. Replaced by real trades as soon as one exists.
  async loadTickPrices(signal) {
    const to = this.to ?? this.now();
    const open = this.windowOpen && this.windowOpen < to ? this.windowOpen : 0;
    const from = Math.max(this.from, open, to - 86400), got = [];
    await this.api.priceHistory(this.token, { fidelity: 1, from, to, signal, concurrency: 2, onChunk: (x) => got.push(...x) });
    if (this.disposed) return;
    this.samples = cleanSamples(got);
    this.tickPrices = true;
  }

  // Shown over the chart when there is nothing to draw, instead of one warning per pane.
  emptyMessage() {
    if (this.bars.length) return null;
    if (!this.loading.done) return 'Loading Polymarket data…';
    if (!this.isTick) return this.statusText();
    const now = this.now();
    if (this.windowOpen && this.windowOpen > now) return `This window opens at ${hhmm(this.windowOpen)} UTC. The chart starts with its first trade.`;
    if (this.tradesError) return `Could not load trades from Polymarket (${this.tradesError}). Live trades will still appear here as they happen.`;
    if (this.windowOpen && now - this.windowOpen < 900) return `This window opened ${Math.max(0, now - this.windowOpen)} s ago and has no trades yet. The chart starts with the first trade.`;
    return 'Polymarket has no trades and no price history for this outcome yet. Live trades will appear here as they happen.';
  }

  mergeTrades(list) {
    for (const t of list) {
      const k = `${t.tx}|${t.t}|${t.price}|${t.size}|${t.side}`;
      if (this.tradeKeys.has(k)) continue;
      this.tradeKeys.add(k); this.trades.push(t);
    }
    this.trades.sort((a, b) => a.t - b.t);
    // Live trades already covered by REST are dropped so nothing is counted twice.
    const maxRest = this.trades.length ? this.trades[this.trades.length - 1].t : -Infinity;
    this.liveTrades = this.liveTrades.filter((t) => t.t > maxRest);
  }

  mergeAll(list) {
    for (const t of list) {
      const k = `${t.tx}|${t.t}|${t.asset}|${t.price}|${t.size}|${t.side}|${t.wallet || ''}`;
      if (this.allKeys.has(k)) continue;
      this.allKeys.add(k); this.allTrades.push(t);
    }
    this.allTrades.sort((a, b) => a.t - b.t);
    const maxRest = this.allTrades.length ? this.allTrades[this.allTrades.length - 1].t : -Infinity;
    this.liveAll = this.liveAll.filter((t) => t.t > maxRest);
  }

  outcomeOf(asset) { const i = this.market.tokens.map(String).indexOf(String(asset)); return i < 0 ? null : i; }

  // After a WebSocket reconnect: refetch the newest real data instead of bridging the gap.
  async refreshRecent() {
    if (this.disposed) return;
    const sig = this.abort.signal;
    try {
      if (!this.isTick) {
        const span = this.api.constructor.chunkSpan(this.tf.fidelity), now = this.now();
        const start = Math.floor(now / span) * span;
        this.samples.push(...await this.api.historyChunk(this.token, Math.max(start, now - 3 * 3600), now, this.tf.fidelity, sig));
      }
      const r = await this.api.trades(this.market.conditionId, { maxPages: 1, signal: sig });
      const covered = r.trades.filter((t) => t.t >= (this.coverageStart ?? Infinity));
      this.mergeAll(covered);
      this.mergeTrades(covered.filter((t) => t.asset === this.token));
      this.rebuild();
    } catch (e) { if (e.name !== 'AbortError') this.emit('status', { text: `Refresh after reconnect failed: ${e.message}` }); }
  }

  scheduleRebuild(ms) {
    if (this.rebuildTimer) return;
    this.rebuildTimer = setTimeout(() => { this.rebuildTimer = null; if (!this.disposed) this.rebuild(); }, ms);
  }

  rebuild() {
    if (this.disposed) return;
    clearTimeout(this.rebuildTimer); this.rebuildTimer = null;
    if (this.isTick) {
      const trades = [...this.trades, ...this.liveTrades];
      if (trades.length) this.tickPrices = false;
      this.bars = this.tickPrices ? cleanSamples([...this.samples, ...this.liveSamples]).map((x) => priceTick(x.t, x.p)) : tradesToTickBars(trades);
      this.quality = { medianN: 1, bars: this.bars.length, first: this.bars[0]?.time ?? null, last: this.bars.at(-1)?.time ?? null };
    } else {
      const all = cleanSamples([...this.samples, ...this.liveSamples]);
      this.samples = cleanSamples(this.samples);
      this.bars = samplesToBars(all, this.tf.sec);
      attachVolume(this.bars, this.tradesLoaded ? [...this.trades, ...this.liveTrades] : [], this.tf.sec, this.tradesLoaded ? this.coverageStart : null);
      if (this.compToken) {
        this.compSamples = cleanSamples(this.compSamples);
        attachComplement(this.bars, samplesToBars(cleanSamples([...this.compSamples, ...this.compLive]), this.tf.sec));
      }
      for (const b of this.bars) b.book = this.bookByBar.get(b.time) || null;
      attachWhaleFlow(this.bars, this.tradesLoaded ? [...this.allTrades, ...this.liveAll].map((t) => { const o = t.outcomeIndex ?? this.outcomeOf(t.asset); return { ...t, oi: o === null || o === undefined ? -1 : +o }; }) : [], this.tf.sec,
        this.tradesLoaded ? this.coverageStart : null, this.oi, { nOutcomes: this.market.tokens.length });
      const lastT = this.bars.length ? this.bars[this.bars.length - 1].time : -Infinity; // trades ahead of the last bar wait for it
      this.flowPending = this.liveAll.filter((t) => Math.floor(t.t / this.tf.sec) * this.tf.sec > lastT);
      this.quality = dataQuality(this.bars, all, this.tf.sec);
    }
    this.emit('reset', { bars: this.bars });
    this.emit('status', { text: this.statusText() });
  }

  statusText() {
    const q = this.quality || {};
    if (!this.bars.length && this.isTick && this.loading.done) return this.emptyMessage();
    if (!this.bars.length) return this.loading.done ? `Polymarket returned no price history for this outcome between ${new Date(this.from * 1000).toISOString().slice(0, 10)} and ${new Date((this.to ?? this.now()) * 1000).toISOString().slice(0, 10)}.` : 'Loading Polymarket history…';
    const days = q.first ? ((q.last - q.first) / 86400) : 0;
    const younger = this.market.startTs && this.market.startTs > this.now() - 183 * 86400;
    if (this.tickPrices) return `No trades yet${this.tradesError ? ` (trade request failed: ${this.tradesError})` : ''}: showing ${this.bars.length.toLocaleString()} price points (Polymarket's displayed price) until the first trade arrives.`;
    const parts = [`${this.bars.length.toLocaleString()} ${this.isTick ? 'trades' : 'bars'} · ${days >= 1 ? days.toFixed(0) + ' days' : (days * 24).toFixed(1) + ' h'} of history`];
    if (!this.loading.done) parts.push('loading older history…');
    else if (younger) parts.push(`market opened ${new Date(this.market.startTs * 1000).toISOString().slice(0, 10)}, less than 6 months`);
    if (!this.isTick && q.missingIntervals) parts.push(`${q.missingIntervals.toLocaleString()} empty intervals left blank`);
    if (this.tradesLoaded) parts.push(this.coverageStart === null ? 'no trade volume' : this.tradesComplete ? 'volume: all trades' : `volume from ${new Date(this.coverageStart * 1000).toISOString().slice(0, 16).replace('T', ' ')} UTC (API page limit)`);
    if (this.loading.errors.length) parts.push(`${this.loading.errors.length} request(s) failed`);
    return parts.join(' · ');
  }

  // ---------------- live ----------------
  // events: normalized WebSocket events for either outcome token.
  applyLive(events) {
    if (this.disposed) return;
    let changed = null;
    for (const e of events) {
      const mine = e.asset === this.token, comp = e.asset === this.compToken;
      if (!mine && !comp) continue;
      const book = mine ? this.book : this.compBook;
      if (e.type === 'book') book.snapshot(e.bids, e.asks, e.ts);
      else if (e.type === 'change') { book.set(e.side, e.price, e.size); book.ts = e.ts; }
      else if (e.type === 'trade') { book.lastTrade = e.price; this.liveFlow(e); }
      this.emit('quote', { oi: this.outcomeOf(e.asset), price: book.displayed });
      if (comp) { this.liveComp(e.ts); continue; }

      // Every stream a target can watch is reported on every tick.
      if (e.type === 'trade') this.emit('tick', { source: 'last', price: e.price, ts: e.tsMs, size: e.size, side: e.side });
      this.emit('tick', { source: 'bid', price: this.book.bestBid, ts: e.tsMs });
      this.emit('tick', { source: 'ask', price: this.book.bestAsk, ts: e.tsMs });
      this.emit('tick', { source: 'mid', price: this.book.mid, ts: e.tsMs });
      this.emit('tick', { source: 'displayed', price: this.book.displayed, ts: e.tsMs });

      if (this.isTick) {
        if (e.type === 'trade') {
          // Kept even while the REST trades are still loading; rebuild() merges both without double counting.
          this.liveTrades.push({ t: e.ts, price: e.price, size: e.size, side: e.side, asset: e.asset });
          if (this.tickPrices) { this.rebuild(); changed = null; continue; } // first real trade: price points give way to trades
          this.bars.push({ time: e.ts, open: e.price, high: e.price, low: e.price, close: e.price, n: 1, volume: e.size, pv: e.price * e.size, side: e.side });
          changed = 'append';
        } else if (this.tickPrices) {
          const p = this.book.displayed;
          if (p !== null && Number.isFinite(p) && p !== this.lastDisplayed) {
            this.lastDisplayed = p;
            this.liveSamples.push({ t: e.ts, p });
            this.bars.push(priceTick(e.ts, p));
            changed = 'append';
          }
        }
        continue;
      }
      const p = this.book.displayed;
      if (p !== null && Number.isFinite(p) && this.loading.chunks > 0) {
      // After the price, so a trade that opens a new interval lands in that interval's bar.
      if (e.type === 'trade' && this.tradesLoaded) {
        const t = { t: e.ts, price: e.price, size: e.size, side: e.side, asset: e.asset };
        this.liveTrades.push(t);
        if (applyTradeVolume(this.bars, this.tf.sec, e.ts, e.price, e.size)) changed ||= 'update';
      }
      const last = this.bars[this.bars.length - 1];
        if (p !== this.lastDisplayed || !last || Math.floor(e.ts / this.tf.sec) * this.tf.sec !== last.time) {
          this.lastDisplayed = p;
          this.liveSamples.push({ t: e.ts, p });
          const r = applyPrice(this.bars, this.tf.sec, e.ts, p);
          if (r === 'append') changed = 'append'; else if (r === 'update') changed ||= 'update';
        }
      }
      const last = this.bars[this.bars.length - 1];
      if (last && (e.type === 'book' || e.type === 'change')) {
        last.book = this.book.summary(); this.bookByBar.set(last.time, last.book); changed ||= 'update';
      }
    }
    if (this.flushFlow()) changed ||= 'update';
    if (changed) this.emit('tail', { kind: changed, bars: this.bars });
  }

  // A live trade of either outcome: reported (the whale panel polls for its wallet at once) and
  // added to the Whale Flow of the bar it falls in.
  liveFlow(e) {
    const oi = this.outcomeOf(e.asset);
    this.emit('trade', { asset: e.asset, oi, price: e.price, size: e.size, side: e.side, ts: e.ts });
    if (this.isTick || !this.tradesLoaded || oi === null) return;
    const t = { t: e.ts, price: e.price, size: e.size, side: e.side, asset: e.asset, outcomeIndex: oi };
    this.liveAll.push(t); (this.flowPending ||= []).push(t);
  }

  // Live trades join their bar's Whale Flow once that bar exists (a trade can open a new interval
  // before the price does). Returns true if a bar changed.
  flushFlow() {
    if (!this.flowPending?.length || !this.bars.length) return false;
    const last = this.bars[this.bars.length - 1], keep = [];
    let changed = false;
    for (const t of this.flowPending) {
      const bt = Math.floor(t.t / this.tf.sec) * this.tf.sec;
      if (bt > last.time) { keep.push(t); continue; }
      const b = bt === last.time ? last : this.bars.findLast((x) => x.time === bt);
      const v = signedUsd({ ...t, oi: t.outcomeIndex }, this.oi, this.market.tokens.length);
      if (b && b.flow && v !== null && Math.abs(v) >= WHALE_DEFAULTS.flowFloor) { b.flow.push(v); changed = true; }
    }
    this.flowPending = keep;
    return changed;
  }

  liveComp(ts) {
    if (this.isTick) return;
    const p = this.compBook.displayed;
    if (p === null || p === this.lastCompDisplayed) return;
    this.lastCompDisplayed = p;
    this.compLive.push({ t: ts, p });
    const last = this.bars[this.bars.length - 1];
    if (last && Math.floor(ts / this.tf.sec) * this.tf.sec === last.time) { last.comp = p; this.emit('tail', { kind: 'update', bars: this.bars }); }
  }

  dispose() {
    this.disposed = true;
    this.abort.abort();
    clearTimeout(this.rebuildTimer);
    this.listeners = {};
    this.samples = this.compSamples = this.liveSamples = this.compLive = this.trades = this.liveTrades = this.allTrades = this.liveAll = this.bars = [];
    this.allKeys.clear();
    this.bookByBar.clear(); this.tradeKeys.clear();
  }
}

// A tick-chart point that is a price, not a trade (used only until a market's first trade).
function priceTick(t, p) { return { time: t, open: p, high: p, low: p, close: p, n: 1, volume: null, pv: null, priceOnly: true }; }
