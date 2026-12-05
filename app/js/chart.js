// The chart: ONE lightweight-charts instance with several panes. Pane 0 is the
// Polymarket price; overlay indicators draw on it; every separate-panel indicator
// gets its own pane below. Because they are panes of one chart (not separate charts),
// the time axis, zoom, pan and crosshair are shared by construction.

import { createChart, CandlestickSeries, LineSeries, HistogramSeries, LineStyle, CrosshairMode, createSeriesMarkers } from '../vendor/lightweight-charts.standalone.production.mjs';

export const STYLE_MAP = { solid: LineStyle.Solid, dotted: LineStyle.Dotted, dashed: LineStyle.Dashed };
const COLLAPSED_H = 30;

// Header and list prices: no trailing zero, so half a cent reads 0.5¢ (not 0.50¢) beside 99.5¢.
export const fmtQuote = (p) => (p === null || p === undefined || !Number.isFinite(p) ? '—' : `${String(+(p * 100).toFixed(Math.abs(p) < 0.1 ? 2 : 1))}¢`);
export const fmtCents = (p) => (p === null || p === undefined || !Number.isFinite(p) ? '—' : `${(p * 100).toFixed(Math.abs(p) < 0.1 ? 2 : 1)}¢`);
function compact(v) {
  const a = Math.abs(v);
  return a >= 1e9 ? (v / 1e9).toFixed(2) + 'B' : a >= 1e6 ? (v / 1e6).toFixed(2) + 'M' : a >= 1e3 ? (v / 1e3).toFixed(2) + 'K' : v.toFixed(a < 10 ? 2 : 0);
}
export function formatValue(v, kind) {
  if (v === null || v === undefined || !Number.isFinite(v)) return '—';
  switch (kind) {
    case 'price': return fmtCents(v);
    case 'percent': return v.toFixed(2) + '%';
    case 'volume': return compact(v);
    case 'pp': return (v >= 0 ? '+' : '') + v.toFixed(2) + ' pp';
    case 'pph': return (v >= 0 ? '+' : '') + v.toFixed(2) + ' pp/h';
    case 'cents': return v.toFixed(2) + '¢';
    default: return Math.abs(v) >= 1000 ? compact(v) : v.toFixed(Math.abs(v) < 1 ? 4 : 2);
  }
}

export class ChartView {
  constructor(el, { onCrosshair, onClickPrice } = {}) {
    this.el = el;
    this.css = getComputedStyle(document.documentElement);
    const c = (n) => this.css.getPropertyValue(n).trim();
    this.chart = createChart(el, {
      autoSize: true,
      layout: { background: { color: c('--chart-bg') }, textColor: c('--muted'), fontSize: 11, fontFamily: c('--font'), attributionLogo: false,
        panes: { separatorColor: c('--grid'), separatorHoverColor: 'rgba(120,123,134,0.35)', enableResize: true } },
      grid: { vertLines: { color: c('--grid2') }, horzLines: { color: c('--grid2') } },
      crosshair: { mode: CrosshairMode.Normal },
      rightPriceScale: { borderColor: c('--grid'), minimumWidth: 72 },
      timeScale: { borderColor: c('--grid'), timeVisible: true, secondsVisible: false, rightOffset: 6 },
    });
    this.views = new Map(); // uid -> {inst, series:{key: api}, lines:[], pane}
    this.bars = []; this.isTick = false; this.chartType = 'candles';
    this.targetLines = new Map();
    this.makeMain();
    this.chart.subscribeCrosshairMove((p) => onCrosshair?.(p.logical ?? null, p));
    this.ro = new ResizeObserver(() => this.relayout());
    this.ro.observe(el);
    this.chart.subscribeClick((p) => { if (p.point && onClickPrice) onClickPrice(this.main.coordinateToPrice(p.point.y), p); });
  }

  makeMain() {
    if (this.main) this.chart.removeSeries(this.main);
    const c = (n) => this.css.getPropertyValue(n).trim();
    const pf = { type: 'custom', formatter: fmtCents, minMove: 0.0001 };
    this.main = this.chartType === 'line' || this.isTick
      ? this.chart.addSeries(LineSeries, { color: c('--accent'), lineWidth: 2, priceFormat: pf, lastValueVisible: true }, 0)
      : this.chart.addSeries(CandlestickSeries, { upColor: c('--up'), downColor: c('--down'), wickUpColor: c('--up'), wickDownColor: c('--down'), borderVisible: false, priceFormat: pf }, 0);
    this.markers = createSeriesMarkers(this.main, []);
    if (this.bars.length) this.drawMarkers();
    for (const [id, t] of this.targetLines) { this.targetLines.delete(id); this.setTarget(t.target); }
  }

  setMode(isTick, chartType) {
    if (isTick === this.isTick && chartType === this.chartType) return;
    this.isTick = isTick; this.chartType = chartType;
    // Tick bars are placed one per trade; the axis still shows each trade's real time.
    const real = (i) => this.bars[Math.round(i) - 1]?.time;
    const fmt = (s, withSec) => { if (!s) return ''; const d = new Date(s * 1000); return d.toISOString().slice(withSec ? 5 : 11, 19).replace('T', ' '); };
    this.chart.applyOptions(isTick
      ? { timeScale: { tickMarkFormatter: (t) => fmt(real(t), false).slice(0, 5), secondsVisible: true }, localization: { timeFormatter: (t) => fmt(real(t), true) + ' UTC' } }
      : { timeScale: { tickMarkFormatter: undefined, secondsVisible: false }, localization: { timeFormatter: undefined } });
    this.makeMain();
  }

  t(i) { return this.isTick ? i + 1 : this.bars[i].time; }
  point(i) {
    const b = this.bars[i];
    return this.chartType === 'line' || this.isTick ? { time: this.t(i), value: b.close } : { time: this.t(i), open: b.open, high: b.high, low: b.low, close: b.close };
  }

  // Full redraw of the price and every indicator, keeping the user's view on the same times.
  setBars(bars, { keepView = true } = {}) {
    const old = this.bars, ts = this.chart.timeScale();
    const vr = keepView && old.length ? ts.getVisibleLogicalRange() : null;
    const atRightEdge = vr && vr.to >= old.length - 2;
    const firstOld = old.length ? old[0].time : null;
    this.bars = bars;
    this.main.setData(bars.map((_, i) => this.point(i)));
    if (this.markerSets) this.drawMarkers();
    for (const v of this.views.values()) this.renderIndicator(v.inst);
    if (!bars.length) return;
    if (!vr) { ts.setVisibleLogicalRange({ from: Math.max(0, bars.length - 160), to: bars.length + 6 }); return; }
    // Older history arrived in front: shift the logical range by the number of bars added before.
    let shift = 0;
    if (firstOld !== null && !this.isTick) { let k = 0; while (k < bars.length && bars[k].time < firstOld) k++; shift = k; }
    const extra = atRightEdge ? bars.length - old.length - shift : 0;
    ts.setVisibleLogicalRange({ from: vr.from + shift + extra, to: vr.to + shift + extra });
  }

  // Only the last bar changed, or one was appended.
  updateTail(appended) {
    const n = this.bars.length;
    if (!n) return;
    if (appended && n >= 2) this.main.update(this.point(n - 2));
    this.main.update(this.point(n - 1));
    for (const v of this.views.values()) {
      if (!v.inst.visible || v.inst.collapsed) continue;
      if (appended && n >= 2) this.updateIndicatorPoint(v, n - 2);
      this.updateIndicatorPoint(v, n - 1);
    }
  }

  // ---------- indicators ----------
  seriesOptions(inst, plot) {
    const st = inst.styles[plot.key];
    const base = { title: '', lastValueVisible: true, priceLineVisible: false, visible: inst.visible && st.visible && !inst.collapsed && (!plot.when || plot.when(inst.params)),
      priceFormat: { type: 'custom', formatter: (v) => formatValue(v, inst.def.format), minMove: 0.0001 } };
    if (inst.def.range) base.autoscaleInfoProvider = () => ({ priceRange: { minValue: inst.def.range[0], maxValue: inst.def.range[1] } });
    if (plot.type === 'histogram') return { ...base, color: st.color, base: 0 };
    return { ...base, color: st.color, lineWidth: st.width, lineStyle: STYLE_MAP[st.style] ?? LineStyle.Solid, crosshairMarkerVisible: true, crosshairMarkerRadius: 3 };
  }

  addIndicator(inst) {
    if (this.views.has(inst.uid)) return;
    const v = { inst, series: {}, lines: [], pane: null };
    let paneIndex = 0;
    if (inst.def.placement === 'pane') paneIndex = this.chart.panes().length;
    for (const plot of inst.def.plots) {
      const Def = plot.type === 'histogram' ? HistogramSeries : LineSeries;
      v.series[plot.key] = this.chart.addSeries(Def, this.seriesOptions(inst, plot), paneIndex);
    }
    v.pane = Object.values(v.series)[0].getPane();
    this.views.set(inst.uid, v);
    if (inst.def.placement === 'pane') this.applyPaneHeight(v);
    this.makeLevels(v);
    this.renderIndicator(inst);
  }

  // Pane sizes are stretch factors, set here to the wanted pixel heights so they come out exact:
  // each indicator panel keeps its saved (or collapsed) height and the price pane takes the rest.
  relayout() {
    const total = this.el.clientHeight;
    if (!total) return;
    const panes = this.chart.panes();
    const want = new Map();
    for (const v of this.views.values()) {
      if (v.inst.def.placement !== 'pane') continue;
      want.set(v.pane.paneIndex(), v.inst.collapsed ? COLLAPSED_H : Math.max(50, v.inst.paneHeight || 120));
    }
    const sum = [...want.values()].reduce((a, b) => a + b, 0);
    const mainH = Math.max(160, total - 30 - sum - panes.length);
    panes.forEach((p, i) => p.setStretchFactor(i === 0 ? mainH : want.get(i) ?? 120));
  }
  applyPaneHeight() { this.relayout(); }

  makeLevels(v) {
    const first = Object.values(v.series)[0];
    for (const l of v.lines) first.removePriceLine(l);
    v.lines = [];
    for (const lv of v.inst.def.levels || []) {
      const st = v.inst.styles['level:' + lv.key];
      if (!st.visible) continue;
      const price = lv.input ? v.inst.params[lv.input] : lv.value;
      v.lines.push(first.createPriceLine({ price, color: st.color, lineWidth: st.width, lineStyle: STYLE_MAP[st.style], axisLabelVisible: false, title: '' }));
    }
  }

  restyle(inst) {
    const v = this.views.get(inst.uid);
    if (!v) return;
    for (const plot of inst.def.plots) v.series[plot.key].applyOptions(this.seriesOptions(inst, plot));
    this.makeLevels(v);
    if (inst.def.placement === 'pane') this.applyPaneHeight(v);
    this.renderIndicator(inst);
  }

  removeIndicator(uid) {
    const v = this.views.get(uid);
    if (!v) return;
    const pane = v.pane;
    for (const s of Object.values(v.series)) this.chart.removeSeries(s);
    try { const i = pane.paneIndex(); if (i > 0 && i < this.chart.panes().length && !pane.getSeries().length) this.chart.removePane(i); } catch {}
    this.views.delete(uid);
    this.relayout();
  }

  removeAll() { for (const uid of [...this.views.keys()]) this.removeIndicator(uid); }

  dataPoint(inst, plot, i) {
    const val = inst.valueAt(plot.key, i), time = this.t(i);
    if (val === null) return { time };
    if (plot.type !== 'histogram') return { time, value: val };
    const st = inst.styles[plot.key];
    let down = val < 0;
    if (inst.id === 'volume') { const b = this.bars[i]; down = b.close < b.open; }
    return { time, value: val, color: down && st.colorDown ? st.colorDown : st.color };
  }

  renderIndicator(inst) {
    const v = this.views.get(inst.uid);
    if (!v) return;
    for (const plot of inst.def.plots) {
      const s = v.series[plot.key];
      if (!inst.out[plot.key]) { s.setData([]); continue; }
      const data = new Array(this.bars.length);
      for (let i = 0; i < this.bars.length; i++) data[i] = this.dataPoint(inst, plot, i);
      s.setData(data);
    }
  }

  updateIndicatorPoint(v, i) {
    for (const plot of v.inst.def.plots) if (v.inst.out[plot.key]) v.series[plot.key].update(this.dataPoint(v.inst, plot, i));
  }

  // Pane geometry for the DOM legends: top offset and height of each pane, in pixels.
  paneRects() {
    const out = []; let y = 0;
    for (const p of this.chart.panes()) { const h = p.getHeight(); out.push({ index: p.paneIndex(), top: y, height: h }); y += h + 1; }
    return out;
  }
  paneOf(uid) { const v = this.views.get(uid); return v ? v.pane.paneIndex() : 0; }
  savePaneHeights() { for (const v of this.views.values()) if (v.inst.def.placement === 'pane' && !v.inst.collapsed) v.inst.paneHeight = v.pane.getHeight(); }

  // ---------- targets ----------
  setTarget(t) {
    const old = this.targetLines.get(t.id);
    if (old) this.main.removePriceLine(old.line);
    const line = this.main.createPriceLine({ price: t.price, color: t.fired ? '#9e9e9e' : t.color, lineWidth: 2, lineStyle: t.fired ? LineStyle.Dotted : LineStyle.Dashed, axisLabelVisible: true, title: t.fired ? 'Target hit' : 'Target' });
    this.targetLines.set(t.id, { line, target: t });
  }
  removeTarget(id) { const o = this.targetLines.get(id); if (o) { this.main.removePriceLine(o.line); this.targetLines.delete(id); } }
  clearTargets() { for (const id of [...this.targetLines.keys()]) this.removeTarget(id); }

  // Markers on the price pane come from several owners (target hits, whales); each replaces only its own.
  setHitMarkers(list) { this.setMarkerSet('hits', list.map((h) => ({ ts: h.ts, position: 'aboveBar', color: '#f0b90b', shape: 'arrowDown', text: h.text || '' }))); }
  setWhaleMarkers(list) { this.setMarkerSet('whales', list); }

  // list: [{ts (sec), position, color, shape, text}] -> a marker on the bar holding that time
  setMarkerSet(kind, list) {
    (this.markerSets ||= {})[kind] = list;
    this.drawMarkers();
  }
  drawMarkers() {
    const ms = [];
    for (const list of Object.values(this.markerSets || {})) for (const m of list) {
      if (!this.bars.length) break;
      let i = this.bars.length - 1;
      while (i > 0 && this.bars[i].time > m.ts) i--;
      if (this.bars[i].time > m.ts) continue; // before the first bar
      ms.push({ time: this.t(i), position: m.position, color: m.color, shape: m.shape, text: m.text || '' });
    }
    ms.sort((a, b) => a.time - b.time);
    this.markers.setMarkers(ms);
  }

  destroy() { this.ro.disconnect(); this.chart.remove(); this.views.clear(); }
}
