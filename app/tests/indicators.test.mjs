// node --test app/tests/
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { IndicatorInstance } from '../js/indicators/engine.js';
import { INDICATORS, getIndicator, paramLabel, defaultParams } from '../js/indicators/registry.js';
import { samplesToBars, attachVolume, cleanSamples, applyPrice, tradesToTickBars, attachComplement, dataQuality } from '../js/candles.js';

const fx = (f) => JSON.parse(readFileSync(new URL(`./fixtures/${f}`, import.meta.url)));
const REF = fx('reference.json');
const TRADES = fx('fed_trades.json');

const ctxFor = (bars, tfSec, extra = {}) => ({
  tfSec, barsPerYear: (365 * 86400) / tfSec, endTs: extra.endTs ?? null,
  availability: { volume: { ok: true }, ohlc: { ok: true }, complement: { ok: true }, book: { ok: true }, endDate: { ok: true }, ...(extra.availability || {}) },
});

function run(id, params, bars, ctx) {
  const ind = new IndicatorInstance(id, { params });
  ind.computeAll(bars, ctx || ctxFor(bars, REF.tf));
  return ind;
}

function close(actual, expected, label, tol = 1e-9) {
  assert.equal(actual.length, expected.length, `${label}: length`);
  for (let i = 0; i < expected.length; i++) {
    const a = actual[i], e = expected[i];
    if (e === null) { assert.equal(a, null, `${label}[${i}] should be empty, got ${a}`); continue; }
    assert.ok(a !== null, `${label}[${i}] missing, expected ${e}`);
    assert.ok(Math.abs(a - e) <= tol * Math.max(1, Math.abs(e)), `${label}[${i}] = ${a}, expected ${e}`);
  }
}

// Bars from real Polymarket trades, built by the chart's own aggregation.
function realBars() {
  const samples = TRADES.map((t) => ({ t: t.t, p: t.price }));
  const bars = samplesToBars(samples, REF.tf);
  attachVolume(bars, TRADES, REF.tf, 0);
  return bars;
}

test('aggregation of real Polymarket trades matches the independent Python bars', () => {
  const bars = realBars();
  assert.equal(bars.length, REF.bars.length);
  for (let i = 0; i < bars.length; i++) {
    for (const k of ['time', 'open', 'high', 'low', 'close', 'n']) assert.equal(bars[i][k], REF.bars[i][k], `bar ${i} ${k}`);
    assert.ok(Math.abs(bars[i].volume - REF.bars[i].volume) < 1e-6, `bar ${i} volume`);
  }
});

test('RSI matches the published StockCharts / Wilder example', () => {
  // StockCharts "Relative Strength Index (RSI)" ChartSchool table, 14-period.
  const closes = [44.3389, 44.0902, 44.1497, 43.6124, 44.3278, 44.8264, 45.0955, 45.4245, 45.8433, 46.0826, 45.8931, 46.0328, 45.6140, 46.2820, 46.2820, 46.0028, 46.0328, 46.4116, 46.2222, 45.6439, 46.2122, 46.2521, 45.7137, 46.4515, 45.7835, 45.3548, 44.0288, 44.1783, 44.2181, 44.5672, 43.4205, 42.6628, 43.1314];
  const expected = [70.53, 66.32, 66.55, 69.41, 66.36, 57.97, 62.93, 63.26, 56.06, 62.38, 54.71, 50.42, 39.99, 41.46, 41.87, 45.46, 37.30, 33.08, 37.77];
  const bars = closes.map((c, i) => ({ time: i * 60, open: c, high: c, low: c, close: c, n: 1 }));
  const r = run('rsi', { length: 14 }, bars, ctxFor(bars, 60)).out.rsi;
  for (let i = 0; i < 14; i++) assert.equal(r[i], null);
  expected.forEach((e, j) => assert.ok(Math.abs(r[14 + j] - e) < 0.01, `RSI[${14 + j}] = ${r[14 + j]}, published ${e}`));
});

test('SMA / EMA / WMA on real Polymarket bars', () => {
  const bars = realBars();
  close(run('sma', { length: 10 }, bars).out.ma, REF.ind.sma_10, 'SMA10');
  close(run('ema', { length: 10 }, bars).out.ma, REF.ind.ema_10, 'EMA10');
  close(run('wma', { length: 10 }, bars).out.ma, REF.ind.wma_10, 'WMA10');
});

test('Bollinger Bands and width', () => {
  const bars = realBars(), bb = run('bb', { length: 20, mult: 2 }, bars).out;
  for (const k of ['basis', 'upper', 'lower']) close(bb[k], REF.ind.bb_20_2[k], `BB ${k}`);
  close(run('bbw', { length: 20, mult: 2 }, bars).out.bbw, REF.ind.bbw_20_2, 'BBW');
});

test('RSI and MACD on real Polymarket bars', () => {
  const bars = realBars();
  close(run('rsi', { length: 14 }, bars).out.rsi, REF.ind.rsi_14, 'RSI14');
  const m = run('macd', { fast: 12, slow: 26, signal: 9 }, bars).out;
  for (const k of ['macd', 'sig', 'hist']) close(m[k], REF.ind.macd_12_26_9[k], `MACD ${k}`);
});

test('Stochastic, ATR, ROC, HV, OBV, VWAP', () => {
  const bars = realBars();
  const st = run('stoch', { k: 14, smoothK: 1, d: 3 }, bars).out;
  close(st.k, REF.ind.stoch_14_1_3.k, 'Stoch %K'); close(st.d, REF.ind.stoch_14_1_3.d, 'Stoch %D');
  close(run('atr', { length: 14 }, bars).out.atr, REF.ind.atr_14, 'ATR14');
  close(run('roc', { length: 9 }, bars).out.roc, REF.ind.roc_9, 'ROC9');
  close(run('hv', { length: 10 }, bars).out.hv, REF.ind.hv_10, 'HV10');
  close(run('obv', {}, bars).out.obv, REF.ind.obv, 'OBV');
  close(run('vwap', { anchor: 'session' }, bars).out.vwap, REF.ind.vwap_session, 'VWAP');
});

test('incremental updates equal a full recompute for every indicator', () => {
  const base = realBars();
  const extra = { endTs: base.at(-1).time + 86400 };
  for (const def of INDICATORS) {
    const params = { ...defaultParams(def) };
    for (const i of def.inputs) if (i.type === 'int' && i.key !== 'maLength') params[i.key] = Math.min(params[i.key], 5);
    const ctx = ctxFor(base, REF.tf, extra);
    const inc = new IndicatorInstance(def.id, { params });
    const bars = base.slice(0, 20).map((b) => ({ ...b }));
    inc.computeAll(bars, ctx);
    for (let i = 20; i < base.length; i++) {
      // forming bar: first appears with its open, then ticks to its final values
      const b = base[i];
      bars.push({ ...b, high: b.open, low: b.open, close: b.open });
      inc.updateTail(bars, ctx);
      bars[bars.length - 1] = { ...b };
      inc.updateTail(bars, ctx);
    }
    const full = new IndicatorInstance(def.id, { params });
    full.computeAll(bars, ctx);
    for (const p of def.plots) close(inc.out[p.key], full.out[p.key], `${def.id}.${p.key} incremental`, 1e-9);
  }
});

test('insufficient history gives a clear warning and no values', () => {
  const bars = realBars().slice(0, 20);
  const m = run('macd', { fast: 12, slow: 26, signal: 9 }, bars);
  assert.equal(m.status.ok, false);
  assert.match(m.status.message, /needs 34 bars/);
  assert.ok(m.out.macd.every((v) => v === null));
  const e = run('ema', { length: 10 }, bars);
  assert.equal(e.status.ok, true);
  assert.match(e.status.message, /settle/);
});

test('volume indicators refuse to draw without real volume', () => {
  const bars = realBars().map((b) => ({ ...b, volume: null, pv: null }));
  const ctx = ctxFor(bars, REF.tf, { availability: { volume: { ok: false, reason: 'no trades' } } });
  for (const id of ['volume', 'volma', 'rvol', 'obv', 'vwap']) {
    const ind = run(id, defaultParams(getIndicator(id)), bars, ctx);
    assert.equal(ind.status.ok, false, id);
    assert.equal(Object.keys(ind.out).length, 0, `${id} must not output anything`);
  }
});

test('volume is unknown (null) before trade coverage and 0 only inside it', () => {
  const samples = [{ t: 0, p: 0.5 }, { t: 60, p: 0.5 }, { t: 120, p: 0.6 }, { t: 180, p: 0.6 }];
  const bars = attachVolume(samplesToBars(samples, 60), [{ t: 130, price: 0.6, size: 10 }], 60, 120);
  assert.deepEqual(bars.map((b) => b.volume), [null, null, 10, 0]);
});

test('empty intervals produce no bar and are never filled', () => {
  const bars = samplesToBars(cleanSamples([{ t: 0, p: 0.4 }, { t: 30, p: 0.45 }, { t: 600, p: 0.5 }, { t: 600, p: 0.52 }, { t: 61, p: 2 }]), 300);
  assert.deepEqual(bars.map((b) => [b.time, b.open, b.high, b.low, b.close, b.n]), [[0, 0.4, 0.45, 0.4, 0.45, 2], [600, 0.52, 0.52, 0.52, 0.52, 1]]);
  assert.equal(dataQuality(bars, [], 300).missingIntervals, 1);
});

test('an EMA(5) on 5-minute bars uses five 5-minute bars, not five samples', () => {
  const samples = [];
  for (let i = 0; i < 60; i++) samples.push({ t: i * 60, p: 0.5 + i / 1000 }); // 1-minute samples
  const b5 = samplesToBars(samples, 300);
  assert.equal(b5.length, 12);
  const e = run('ema', { length: 5 }, b5, ctxFor(b5, 300)).out.ma;
  assert.equal(e.filter((v) => v !== null).length, 8);
  const firstSma = b5.slice(0, 5).reduce((a, b) => a + b.close, 0) / 5;
  assert.ok(Math.abs(e[4] - firstSma) < 1e-12);
});

test('live ticks update the forming bar, open a new one, and ignore stale ticks', () => {
  const bars = samplesToBars([{ t: 0, p: 0.5 }], 60);
  bars[0].volume = 0;
  assert.equal(applyPrice(bars, 60, 30, 0.55), 'update');
  assert.equal(applyPrice(bars, 60, 20, 0.40), 'stale');
  assert.equal(applyPrice(bars, 60, 61, 0.52), 'append');
  assert.deepEqual([bars[0].high, bars[0].close, bars[1].open, bars[1].volume], [0.55, 0.55, 0.52, 0]);
});

test('tick bars keep every trade, in order', () => {
  const t = tradesToTickBars(TRADES);
  assert.equal(t.length, TRADES.length);
  for (let i = 1; i < t.length; i++) assert.ok(t[i].time >= t[i - 1].time);
});

test('YES/NO comparison only pairs bars from the same interval', () => {
  const a = samplesToBars([{ t: 0, p: 0.6 }, { t: 120, p: 0.62 }], 60);
  attachComplement(a, samplesToBars([{ t: 0, p: 0.41 }], 60));
  const o = run('yesno', {}, a, ctxFor(a, 60)).out;
  assert.deepEqual(o.b, [0.41, null]);
  assert.ok(Math.abs(o.sum[0] - 1.01) < 1e-12);
});

test('probability indicators use real elapsed time', () => {
  const bars = [{ time: 0, close: 0.5 }, { time: 3600, close: 0.6 }, { time: 3 * 3600, close: 0.7 }].map((b) => ({ ...b, open: b.close, high: b.close, low: b.close, n: 1 }));
  const o = run('proc', { length: 1 }, bars, ctxFor(bars, 3600)).out.pr;
  assert.deepEqual(o.map((v) => v && +v.toFixed(9)), [null, 10, 5]); // +10pp in 1 h, then +10pp in 2 h
  const ttr = run('ttr', { unit: 'hours' }, bars, ctxFor(bars, 3600, { endTs: 10 * 3600 })).out.t;
  assert.deepEqual(ttr, [10, 9, 7]);
});

test('legend labels look like TradingView', () => {
  assert.equal(paramLabel(getIndicator('rsi'), defaultParams(getIndicator('rsi'))), '(14)');
  assert.equal(paramLabel(getIndicator('macd'), defaultParams(getIndicator('macd'))), '(12, 26, 9)');
  assert.equal(new IndicatorInstance('ema').label, 'EMA (50)');
});
