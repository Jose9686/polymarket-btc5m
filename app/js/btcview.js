// The window view (btc.html): the owner's TradingView indicator "BTC 5m Window Strike" on the data the
// window actually settles on. Chainlink BTC/USD from Polymarket's live-data socket draws the price;
// Polymarket's own book gives the odds; Coinbase gives the 1-minute volatility and the S1 move,
// exactly as the paper trader reads them (paper/poly5m_papertrade.py).
//
// Data, all public, no keys, no orders:
//   Chainlink ticks        wss://ws-live-data.polymarket.com  (js/rtds.js)
//   Polymarket Up/Down     wss://ws-subscriptions-clob.polymarket.com (js/ws.js) + /api/clob/book
//   window + strike        /api/gamma/markets, /api/web/api/crypto/crypto-price (js/api.js)
//   Coinbase               /api/coinbase/products/BTC-USD/candles (sigma) + wss://ws-feed.exchange.coinbase.com (S1)

import { createChart, LineSeries, CandlestickSeries, HistogramSeries, LineStyle, CrosshairMode, createSeriesMarkers } from '../vendor/lightweight-charts.standalone.production.mjs';
import { PolymarketAPI } from './api.js';
import { LiveFeed } from './ws.js';
import { OrderBook } from './orderbook.js';
import { ChainlinkFeed } from './rtds.js';
import { declutter } from './declutter.js';
import { emaSeries, rsiSeries, macdSeries, bollSeries, vwapSeries, cvdSeries, volumeProfile, openingRange, bigTrades } from './ta.js';
import { speedSeries, speedEvents, speedText, speedProjection, projectionScore } from './speed.js';
import { guideCall } from './guidemodel.js';
import { TIMEFRAMES, tfLabel, bucket, addTick, buildCandles, trimTicks } from './tfcandles.js';
import { StrikeTracker, STRIKE_RANK, strikeFromTicks } from './strike.js';
import { windowStart, slugFor, coinName, COINS } from './recurring.js';
import { mgNew, mgSanitize, mgNext, mgAutoNext, mgPlace, mgSettle, mgSold, mgReset, mgAdopt, mgFromWindow, feeFor, ifWins, SURE_EDGE } from './martingale.js';
import { advisorTick, advisorPoll } from './advisorpanel.js';
import { decide } from './advisor.js';
import { recoveryView, windowBook } from './recovery.js';
import { WhaleMeter, meterText, walletText } from './whalemeter.js';
import { MODEL_DEFAULTS, MODEL_VERSION, model, appModel, appBasis, cone, oddsGap, twap, SignalEngine, sigma5mBps, coinbaseCloses, bps, priceAt, rangeOf, session } from './window_model.js';

const IV = new URLSearchParams(location.search).get('iv') === '15m' ? '15m' : '5m'; // the owner, 2026-11-19: "do for the 15 min window as well"
const SEC = IV === '15m' ? 900 : 300;
const KAL = '#2962ff'; // Kalshi's colour on the chart
export const BUILD = '2026-12-12-e'; // shown in the Key, so we can tell which version a phone has
const whales = new WhaleMeter(); // info only: Auto never reads it (research/btc5m_whales_2026-12-01.md found no edge)
let walletSt = null; // GET /api/wallets every 5 s (the trader-rating bot; info only)
setInterval(async () => { try { const r = await fetch('/api/wallets', { cache: 'no-store' }); walletSt = r.ok ? await r.json() : null; } catch { walletSt = null; } }, 5000);
let mgPlacedAt = 0; // the last time this page added a real fill or sell to the martingale group
const $ = (id) => document.getElementById(id);
const qs = new URLSearchParams(location.search);
const coin = COINS[qs.get('coin')] ? qs.get('coin') : 'btc';
const api = new PolymarketAPI({ proxy: qs.get('proxy') !== '0' && location.protocol.startsWith('http') });
// The phone's clock can be seconds off, which moves the countdown and every "second N of the window"
// rule. CLOCK.offset (ms) corrects it: first from the server's NTP clock (/api/time, best of 5 by
// round trip), then checked against Chainlink's own tick timestamps.
const CLOCK = { offset: 0, src: 'phone', rtt: null };
const now = () => Date.now() + CLOCK.offset;
async function syncClock() {
  let best = null;
  for (let i = 0; i < 5; i++) {
    try {
      const t0 = Date.now(), r = await fetch('/api/time', { cache: 'no-store' }), t1 = Date.now();
      if (!r.ok) break;
      const { ms } = await r.json();
      if (Number.isFinite(ms) && (!best || t1 - t0 < best.rtt)) best = { rtt: t1 - t0, offset: ms + (t1 - t0) / 2 - t1 };
    } catch { break; }
  }
  if (best && best.rtt < 2000) { CLOCK.offset = Math.abs(best.offset) < 30 ? 0 : best.offset; /* was 250 ms: up to a quarter second off on every countdown */ CLOCK.src = 'server'; CLOCK.rtt = best.rtt; }
}
const CB_WS = 'wss://ws-feed.exchange.coinbase.com';
const LOG_KEY = 'polychart.gaplog.v1';

const cfg = (() => {
  try {
    const saved = JSON.parse(localStorage.getItem('polychart.btcview') || '{}');
    if (saved.modelV !== MODEL_VERSION) delete saved.carry; // the carry-over default changed 0.2 -> 0 (research/btc5m_pup)
    return { ...MODEL_DEFAULTS, sound: true, ...saved, modelV: MODEL_VERSION };
  } catch { return { ...MODEL_DEFAULTS, sound: true, modelV: MODEL_VERSION }; }
})();
const saveCfg = () => { try { localStorage.setItem('polychart.btcview', JSON.stringify(cfg)); } catch {} };

// ---------------- formatting ----------------
const fin = (v) => v !== null && v !== undefined && Number.isFinite(v);
const usd = (v, d = 0) => (fin(v) ? `$${v.toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d })}` : '—');
const sgn = (v, d = 1, u = '') => (fin(v) ? `${v > 0 ? '+' : v < 0 ? '−' : ''}${Math.abs(v).toFixed(d)}${u}` : '—');
const pc = (p, d = 0) => (fin(p) ? `${(p * 100).toFixed(d)}%` : '—');
const cents = (p) => (fin(p) ? `${(p * 100).toFixed(p < 0.1 || p > 0.9 ? 1 : 0)}¢` : '—');
const hhmm = (ms) => new Date(ms).toISOString().slice(11, 16);
const mmss = (s) => { s = Math.max(0, Math.ceil(s)); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`; };
const cls = (v) => (v > 0 ? 'pos' : v < 0 ? 'neg' : '');

// ---------------- chart ----------------
const css = getComputedStyle(document.documentElement), col = (n) => css.getPropertyValue(n).trim();
// TradingView's default dark theme (their mobile app colors): #131722 background, faint grid, teal/red candles.
const TV = { bg: '#131722', grid: 'rgba(42,46,57,0.6)', text: '#b2b5be', border: '#2a2e39', up: '#089981', down: '#f23645', cross: '#758696', crossLbl: '#363a45' };
const C = { strike: '#f7a600', cone: '#b388ff', twap: '#00bcd4', prev: '#5d606b', round: 'rgba(247,166,0,0.35)', poly: '#2962ff', model: '#f7a600' };
// Seconds per candle, the owner's pick on the timeframe bar (tick, 1s, 5s, 15s, 30s, 1m, 5m; 0 = tick by tick). Kept per view.
const TF_KEY = `polychart.btcview.tf.v1${IV === '5m' ? '' : `.${IV}`}`;
let TF = (() => { try { const v = +localStorage.getItem(TF_KEY); return TIMEFRAMES.some((x) => x.tf === v) && localStorage.getItem(TF_KEY) !== null ? v : 5; } catch { return 5; } })();
const cSec = () => TF || 1; // marker snapping and the result marker's offset
const chart = createChart($('chart'), {
  autoSize: true,
  layout: { background: { color: TV.bg }, textColor: TV.text, fontSize: 12, fontFamily: '-apple-system, BlinkMacSystemFont, "Trebuchet MS", Roboto, Ubuntu, sans-serif', attributionLogo: false,
    panes: { separatorColor: TV.border, separatorHoverColor: 'rgba(41,98,255,0.3)', enableResize: true } },
  grid: { vertLines: { color: TV.grid }, horzLines: { color: TV.grid } },
  crosshair: { mode: CrosshairMode.Normal, vertLine: { color: TV.cross, labelBackgroundColor: TV.crossLbl, style: LineStyle.LargeDashed }, horzLine: { color: TV.cross, labelBackgroundColor: TV.crossLbl, style: LineStyle.LargeDashed } },
  rightPriceScale: { borderColor: TV.border, minimumWidth: 64, scaleMargins: { top: 0.12, bottom: 0.08 } },
  timeScale: { borderColor: TV.border, timeVisible: true, secondsVisible: false, rightOffset: 2, shiftVisibleRangeOnNewBar: false },
  handleScale: { axisPressedMouseMove: { time: true, price: true }, pinch: true, mouseWheel: true }, // pinch and drag on either axis zoom (the owner, 2026-11-19)
});
const priceFmt = { type: 'price', precision: coin === 'btc' ? 0 : 2, minMove: coin === 'btc' ? 1 : 0.01 };
const axis = chart.addSeries(LineSeries, { visible: false, lastValueVisible: false, priceLineVisible: false, priceFormat: priceFmt }, 0); // whitespace to the window end
const line = (opt, pane = 0) => chart.addSeries(LineSeries, { lineWidth: 1, lastValueVisible: false, priceLineVisible: false, crosshairMarkerVisible: false, priceFormat: priceFmt, ...opt }, pane);
const sPrice = chart.addSeries(CandlestickSeries, { upColor: TV.up, downColor: TV.down, borderVisible: false, wickUpColor: TV.up, wickDownColor: TV.down, priceFormat: priceFmt,
  lastValueVisible: true, priceLineVisible: true, priceLineStyle: LineStyle.Dotted }, 0);
const sTwap = line({ color: C.twap });
// the owner, 2026-11-19: "make sure the price chart is up to date as fast as we can". Chainlink reaches the phone about
// 1.5 s late and once a second; Coinbase trades arrive in ~40 ms, many a second. The LIVE line runs from the last
// Chainlink tick to now on Coinbase trades moved onto Chainlink's level (the gap measured on every Chainlink tick),
// so the chart's right edge moves on every trade. The candles, strike and result stay Chainlink's.
const sLive = line({ color: '#ffffff', lineWidth: 2, lastValueVisible: false, priceLineVisible: true, priceLineColor: 'rgba(255,255,255,0.55)', priceLineStyle: LineStyle.Dotted, title: 'live' }); // no axis label (the owner, 2026-12-12: "can we get rid of this"): the green candle tag already shows the price
const LIVE = { basis: null, n: 0, pts: [], cb: [], clSec: 0, at: 0 };
// Each window's strike drawn only across that window, so past windows keep theirs (the owner: "it keeps going").
const sStrike = line({ color: C.strike, lineWidth: 2 });
const strikeSegs = new Map(); // start -> strike
const sMid = line({ color: C.cone, lineWidth: 2, lineStyle: LineStyle.Dashed });
const sU1 = line({ color: 'rgba(179,136,255,0.45)' }), sD1 = line({ color: 'rgba(179,136,255,0.45)' });
const sU2 = line({ color: 'rgba(179,136,255,0.22)', lineStyle: LineStyle.Dotted }), sD2 = line({ color: 'rgba(179,136,255,0.22)', lineStyle: LineStyle.Dotted });
// The whole-window forecast (the owner, 2026-11-20: "your prediction for the whole window like the beginning of the window til
// the end"): the cone as it stood at the open, kept on the chart until the close, so the real path can be read against it.
const sOpenMid = line({ color: 'rgba(255,255,255,0.45)', lineStyle: LineStyle.LargeDashed });
const sOpenU1 = line({ color: 'rgba(255,255,255,0.22)', lineStyle: LineStyle.LargeDashed }), sOpenD1 = line({ color: 'rgba(255,255,255,0.22)', lineStyle: LineStyle.LargeDashed });
const pctFmt = { type: 'custom', formatter: (v) => `${v.toFixed(0)}%`, minMove: 0.1 };
const fixed100 = () => ({ priceRange: { minValue: 0, maxValue: 100 } });
const pane1 = (opt) => chart.addSeries(LineSeries, { priceFormat: pctFmt, lastValueVisible: true, priceLineVisible: false, crosshairMarkerVisible: false, autoscaleInfoProvider: fixed100, ...opt }, 1);
const sPoly = pane1({ color: TV.up, lineWidth: 2, title: 'Up' });
const sModel = pane1({ color: TV.up, lineWidth: 1, lineStyle: LineStyle.Dashed, title: 'Up fair' });
const sPolyDn = pane1({ color: TV.down, lineWidth: 2, title: 'Down' });
const sModelDn = pane1({ color: TV.down, lineWidth: 1, lineStyle: LineStyle.Dashed, title: 'Down fair' });
const sKal = pane1({ color: KAL, lineWidth: 2, title: 'Kalshi Up', visible: IV === '15m' });

// The Odds tab: its own full-size chart of Up and Down price and fair chance, fed the same points.
const oChart = createChart($('odds-chart'), {
  autoSize: true, layout: { background: { color: TV.bg }, textColor: TV.text, fontSize: 12, attributionLogo: false },
  grid: { vertLines: { color: TV.grid }, horzLines: { color: TV.grid } },
  crosshair: { mode: CrosshairMode.Normal, vertLine: { color: TV.cross, labelBackgroundColor: TV.crossLbl }, horzLine: { color: TV.cross, labelBackgroundColor: TV.crossLbl } },
  rightPriceScale: { borderColor: TV.border }, timeScale: { borderColor: TV.border, timeVisible: true, secondsVisible: false, rightOffset: 4 },
});
const oLine = (opt) => oChart.addSeries(LineSeries, { priceFormat: pctFmt, priceLineVisible: false, crosshairMarkerVisible: false, autoscaleInfoProvider: fixed100, ...opt });
const oUp = oLine({ color: TV.up, lineWidth: 3, title: 'Up' }), oUpF = oLine({ color: TV.up, lineWidth: 1, lineStyle: LineStyle.Dashed, title: 'Up fair' });
const oDn = oLine({ color: TV.down, lineWidth: 3, title: 'Down' }), oDnF = oLine({ color: TV.down, lineWidth: 1, lineStyle: LineStyle.Dashed, title: 'Down fair' });
const oKal = oLine({ color: KAL, lineWidth: 2, title: 'Kalshi Up', visible: IV === '15m' });
oUp.createPriceLine({ price: 50, color: TV.border, lineWidth: 1, lineStyle: LineStyle.Dotted, axisLabelVisible: false });
sPoly.createPriceLine({ price: 50, color: TV.border, lineWidth: 1, lineStyle: LineStyle.Dotted, axisLabelVisible: false });
const markers = createSeriesMarkers(sPrice, []);
// The model's call for the close, at the end of the cone (the owner, 2026-12-07: "more of your prediction of where you're thinking it's
// going to go, especially in the chart"). A guide: the model's fair chance, not a proven edge.
const coneMarks = createSeriesMarkers(sMid, []);
// Where the model expects the window to end (the owner, 2026-12-07: "a horizontal line on where it's going to end"): the cone's
// centre at the close, as a dashed line across the chart with its price on the axis. Updated every second. A guide.
let endLine = null;
const gapMarkers = createSeriesMarkers(sPoly, []);
try { chart.panes()[1]?.setHeight(Math.round(($('chart').clientHeight || 400) * 0.28)); } catch {}
// Acceleration ON the candles (the owner, 2026-12-07: "an indicator on the actual candles on where its going to switch or where you
// are predicting it may go not a whole seperate chart"; replaces the 2026-12-04 speed panel). On the candles: arrows where the
// smoothed speed turned and dots where a move started to slow (what happened). Ahead of the last candle: a dotted path where the
// current speed and its change would take the price over the next bars, a "may turn" arrow where it would stop, and a
// "may cross" mark where it would reach the strike. A GUIDE, not a signal: tested on past windows, speed did not predict turns
// (edge study 12-04, momentum test 12-05), so the legend scores the guide live and shows its hit rate.
const sProj = line({ color: 'rgba(247,166,0,0.9)', lineWidth: 2, lineStyle: LineStyle.Dotted, title: '' });
const projMarks = createSeriesMarkers(sProj, []);
const projScore = projectionScore();
let speedPts = [], speedCandleMarks = [];
// The candle series carries both the trade/event markers (allMarkers) and the speed markers.
function setPriceMarkers() {
  const t0 = perSec.price.length ? perSec.price[0].time : Infinity;
  // declutter (the owner's 2026-12-07 screenshot): newest 2 patterns, one labelled start/close/PEAK, labels never piled together
  let gap = 20; try { const r = chart.timeScale().getVisibleRange(); if (r) gap = Math.max(5, (r.to - r.from) / 12); } catch {}
  markers.setMarkers(declutter([...allMarkers.filter((x) => x.time >= t0), ...speedCandleMarks.filter((x) => x.time >= t0), ...TA.marks.filter((x) => x.time >= t0)], { gap }));
}
function paintSpeed() {
  const c = perSec.price.slice(-1500), lastC = c[c.length - 1];
  speedPts = speedSeries(c, { len: TF === 0 ? 8 : 3, ema: TF === 0 ? 8 : 3 });
  speedCandleMarks = speedEvents(speedPts).slice(-40).map((e) => {
    const time = TF ? Math.floor(e.time / TF) * TF : e.time;
    return e.kind === 'turn'
      ? { time, position: e.dir === 'up' ? 'belowBar' : 'aboveBar', shape: e.dir === 'up' ? 'arrowUp' : 'arrowDown', color: e.dir === 'up' ? TV.up : TV.down, text: 'turned' }
      : { time, position: e.dir === 'up' ? 'aboveBar' : 'belowBar', shape: 'circle', color: '#f7a600', size: 0.6, text: 'slowing' };
  });
  setPriceMarkers();
  const nowSec = Math.floor(now() / 1000), px = LIVE.pts.length ? LIVE.pts[LIVE.pts.length - 1].value : lastC?.close;
  if (Number.isFinite(px)) projScore.settle(nowSec, px);
  const strike = W.tracker?.strike, inWin = W.end && nowSec < W.end;
  const pr = lastC && Number.isFinite(px) && inWin ? speedProjection(speedPts, { price: px, nowSec: Math.max(nowSec, lastC.time + 1), horizon: Math.min(60, Math.max(20, (TF || 1) * 6)), strike: Number.isFinite(strike) ? strike : null, endSec: W.end }) : null;
  // The tested call (research/guide_lab, 2026-12-07): the owner's indicators + the speed, right 52.9% at 30 s on the holdout where
  // the speed path alone was 51.7%. It sets the colour and the end label; the dotted path keeps the speed's shape.
  let call = null; try { call = inWin && TA.trades.length ? guideCall(TA.trades, nowSec, TF) : null; } catch { call = null; }
  if (call && W.end) call.horizon = Math.min(call.horizon, Math.max(1, W.end - nowSec));
  const callUp = call ? call.dir === 'up' : null, callPc = call ? Math.round(Math.max(call.p, 1 - call.p) * 100) : null;
  const colorOf = (up) => (up ? 'rgba(8,153,129,0.9)' : 'rgba(242,54,69,0.9)');
  if (pr && pr.dir !== 'flat') {
    projScore.add(pr, px, nowSec);
    sProj.applyOptions({ color: colorOf(call ? callUp : pr.dir === 'up') });
    sProj.setData(pr.path.map((p) => ({ time: Math.round(p.time), value: p.value })).filter((p, i, a) => !i || p.time > a[i - 1].time));
    const pm = [];
    if (pr.turn) pm.push({ time: pr.turn.time, position: pr.dir === 'up' ? 'aboveBar' : 'belowBar', shape: pr.dir === 'up' ? 'arrowDown' : 'arrowUp', color: '#f7a600', text: 'may turn?' });
    if (pr.cross) pm.push({ time: pr.cross.time, position: 'inBar', shape: 'circle', color: '#f7a600', size: 1.2, text: 'may cross strike' });
    const end = pr.path[pr.path.length - 1], up = call ? callUp : pr.target >= px;
    if (!pr.turn || pr.turn.time < end.time) pm.push({ time: Math.round(end.time), position: up ? 'aboveBar' : 'belowBar', shape: up ? 'arrowUp' : 'arrowDown', color: up ? TV.up : TV.down, text: call ? `${call.horizon} s: ${up ? 'up' : 'down'} ${callPc}%` : 'guide' });
    projMarks.setMarkers(pm.sort((a, b) => a.time - b.time).filter((m, i, a) => !i || m.time > a[i - 1].time || m.text !== a[i - 1].text));
  } else if (call && Number.isFinite(px)) {
    // the speed is flat (no path) but the tested call still has a view: a short level line to the horizon with its label
    const t1 = nowSec + Math.max(1, Math.round(call.horizon));
    sProj.applyOptions({ color: colorOf(callUp) });
    sProj.setData([{ time: nowSec, value: px }, { time: t1, value: px }]);
    projMarks.setMarkers([{ time: t1, position: callUp ? 'aboveBar' : 'belowBar', shape: callUp ? 'arrowUp' : 'arrowDown', color: callUp ? TV.up : TV.down, text: `${call.horizon} s: ${callUp ? 'up' : 'down'} ${callPc}%` }]);
  } else { sProj.setData([]); projMarks.setMarkers([]); }
  const lg = document.getElementById('lg-speed');
  if (lg) {
    const st = projScore.stats();
    const where = call ? ` · next ${call.horizon} s: ${callUp ? '▲ up' : '▼ down'} ${callPc}% (backtest: right ${(call.tested * 100).toFixed(1)}%, speed alone ${(call.old * 100).toFixed(1)}%)` : pr && pr.dir !== 'flat' ? ` · guide: ${pr.dir === 'up' ? '▲ up' : '▼ down'}` : '';
    lg.textContent = `${speedText(speedPts)}${where}${pr?.turn ? ' · "may turn" tested = coin flip' : ''} · guide right ${st.n ? `${st.pct.toFixed(0)}% of last ${st.n}` : '— (scoring)'}, coin flip = 50%`;
  }
}
setInterval(() => { if (!document.hidden) paintSpeed(); }, 1000);

// ---------------- short-timeframe indicators (the owner, 2026-12-07: his pasted guide for 5m down to tick charts) ----------------
// Each sits behind a chip in the indicator bar (kept in localStorage); a few are on by default so the chart stays readable.
// Price overlays: 9/21 EMA, VWAP of the last hour with ±1/±2 sd bands, VWAP anchored at the window's start, Bollinger (20, 2)
// with squeeze dots, the window's opening-range high/low (first 60 s), big Coinbase trades, volume at price on the right edge.
// Panes below: RSI (7), MACD (3-10-16), cumulative volume delta for the window. Volume and buy/sell side come from Coinbase's
// public ticker (taker side), moved onto Chainlink's level like the live line. All of it is a GUIDE: none is a tested edge on
// these windows.
const IND_KEY = 'polychart.btcview.ind.v1';
const IND_DEF = { odds: true, ema: true, avwap: true, orng: true, rsi: true, vwap: false, boll: false, macd: false, cvd: false, vp: false, big: false };
const IND = (() => { try { return { ...IND_DEF, ...JSON.parse(localStorage.getItem(IND_KEY) || '{}') }; } catch { return { ...IND_DEF }; } })();
const TA = { trades: [], marks: [], panes: {}, orLines: [], orKey: '' };
const ov = (opt) => line({ lineWidth: 1, ...opt });
const sEma9 = ov({ color: '#2962ff', title: '' }), sEma21 = ov({ color: '#ff9800', title: '' });
const sVwap = ov({ color: '#e040fb', lineWidth: 2 }), sVwU1 = ov({ color: 'rgba(224,64,251,0.4)', lineStyle: LineStyle.Dotted }), sVwD1 = ov({ color: 'rgba(224,64,251,0.4)', lineStyle: LineStyle.Dotted });
const sVwU2 = ov({ color: 'rgba(224,64,251,0.22)', lineStyle: LineStyle.Dotted }), sVwD2 = ov({ color: 'rgba(224,64,251,0.22)', lineStyle: LineStyle.Dotted });
const sAvwap = ov({ color: '#ffeb3b', lineWidth: 2 });
const sBbM = ov({ color: 'rgba(120,123,134,0.8)' }), sBbU = ov({ color: 'rgba(41,98,255,0.55)' }), sBbL = ov({ color: 'rgba(41,98,255,0.55)' });
const OVER = { ema: [sEma9, sEma21], vwap: [sVwap, sVwU1, sVwD1, sVwU2, sVwD2], avwap: [sAvwap], boll: [sBbM, sBbU, sBbL] };
const PANE_DEF = {
  rsi: () => { const r = chart.addSeries(LineSeries, { color: '#b388ff', lineWidth: 1, priceLineVisible: false, title: 'RSI 7', autoscaleInfoProvider: fixed100 }, chart.panes().length);
    r.createPriceLine({ price: 70, color: TV.border, lineStyle: LineStyle.Dotted, axisLabelVisible: false }); r.createPriceLine({ price: 30, color: TV.border, lineStyle: LineStyle.Dotted, axisLabelVisible: false }); return [r]; },
  macd: () => { const i = chart.panes().length;
    return [chart.addSeries(HistogramSeries, { priceLineVisible: false, lastValueVisible: false, title: '' }, i), chart.addSeries(LineSeries, { color: '#2962ff', lineWidth: 1, priceLineVisible: false, title: 'MACD 3-10-16' }, i), chart.addSeries(LineSeries, { color: '#ff9800', lineWidth: 1, priceLineVisible: false, lastValueVisible: false, title: '' }, i)]; },
  cvd: () => [chart.addSeries(LineSeries, { color: '#26c6da', lineWidth: 2, priceLineVisible: false, title: 'CVD BTC', priceFormat: { type: 'custom', formatter: (v) => `${v >= 0 ? '+' : '−'}${Math.abs(v).toFixed(2)}`, minMove: 0.01 } }, chart.panes().length)],
};
function syncPanes() {
  for (const k of Object.keys(PANE_DEF)) {
    if (IND[k] && !TA.panes[k]) { TA.panes[k] = PANE_DEF[k](); try { chart.panes()[TA.panes[k][0].getPane().paneIndex()]?.setHeight(Math.round(($('chart').clientHeight || 400) * 0.14)); } catch {} }
    else if (!IND[k] && TA.panes[k]) { for (const x of TA.panes[k]) chart.removeSeries(x); delete TA.panes[k]; }
  }
  try { for (let i = chart.panes().length - 1; i > 0; i--) if (!chart.panes()[i].getSeries().length) chart.removePane(i); } catch {}
  for (const [k, ss] of Object.entries(OVER)) for (const x of ss) x.applyOptions({ visible: !!IND[k] });
}
const tfBucket = () => (TF || 1);
function paintTA() {
  const c = perSec.price.slice(-1500), shift = fin(LIVE.basis) ? LIVE.basis : 0, nowMs = now(), ws = W.start * 1000;
  const set = (x, d) => x.setData(d.filter((p, i, a) => !i || p.time > a[i - 1].time));
  if (IND.ema) { set(sEma9, emaSeries(c, 9)); set(sEma21, emaSeries(c, 21)); }
  if (IND.vwap) { const v = vwapSeries(TA.trades, nowMs - 3600000, tfBucket(), shift); set(sVwap, v.vwap); set(sVwU1, v.u1); set(sVwD1, v.d1); set(sVwU2, v.u2); set(sVwD2, v.d2); }
  if (IND.avwap) set(sAvwap, W.start ? vwapSeries(TA.trades, ws, tfBucket(), shift).vwap : []);
  TA.marks = [];
  if (IND.boll) { const b = bollSeries(c, 20, 2); set(sBbM, b.mid); set(sBbU, b.up); set(sBbL, b.lo); TA.marks.push(...b.squeeze.slice(-6).map((q) => ({ time: q.time, position: 'inBar', shape: 'square', color: '#2962ff', size: 0.5, text: 'sqz' }))); }
  if (IND.big) TA.marks.push(...bigTrades(TA.trades, ws - 120000, 1).slice(-30).map((t) => { const sec = Math.floor(t.ts / 1000); return { time: TF ? Math.floor(sec / TF) * TF : sec, position: t.side === 'buy' ? 'belowBar' : 'aboveBar', shape: 'circle', color: t.side === 'buy' ? TV.up : TV.down, size: Math.min(2, 0.5 + t.size / 4), text: '' }; }));
  const P = TA.panes;
  if (P.rsi) set(P.rsi[0], rsiSeries(c, 7));
  if (P.macd) { const m = macdSeries(c, 3, 10, 16); set(P.macd[0], m.hist.map((p) => ({ ...p, color: p.value >= 0 ? 'rgba(8,153,129,0.6)' : 'rgba(242,54,69,0.6)' }))); set(P.macd[1], m.macd); set(P.macd[2], m.signal); }
  if (P.cvd) set(P.cvd[0], W.start ? cvdSeries(TA.trades, ws, tfBucket()) : []);
  // opening range: the window's first 60 s, drawn once known
  const or = IND.orng && W.start ? openingRange(c, W.start, 60, Math.floor(nowMs / 1000)) : null, key = or ? `${W.start}:${or.hi}:${or.lo}` : '';
  if (key !== TA.orKey) {
    for (const l of TA.orLines) sPrice.removePriceLine(l);
    TA.orLines = or ? [sPrice.createPriceLine({ price: or.hi, color: 'rgba(0,188,212,0.7)', lineWidth: 1, lineStyle: LineStyle.SparseDotted, axisLabelVisible: false, title: 'OR high' }),
      sPrice.createPriceLine({ price: or.lo, color: 'rgba(0,188,212,0.7)', lineWidth: 1, lineStyle: LineStyle.SparseDotted, axisLabelVisible: false, title: 'OR low' })] : [];
    TA.orKey = key;
  }
  paintProfile(shift, ws);
  const lg = document.getElementById('lg-ind');
  if (lg) {
    const on = [['ema', '<span style="color:#2962ff">━ 9</span>/<span style="color:#ff9800">21 EMA</span>'], ['vwap', '<span style="color:#e040fb">━ VWAP 1h ±σ</span>'], ['avwap', '<span style="color:#ffeb3b">━ VWAP from window start</span>'],
      ['boll', '<span style="color:#2962ff">━ BB 20,2 ▪ squeeze</span>'], ['orng', '<span style="color:#00bcd4">┅ opening range</span>'], ['big', '● big trades ≥1 BTC'], ['vp', '▮ volume at price']].filter(([k]) => IND[k]).map(([, h]) => h);
    lg.innerHTML = on.length ? `${on.join(' ')} <span style="color:#787b86">· guide</span>` : '';
  }
}
// Volume at price for the window, drawn on a canvas over the right edge of the price pane (a TradingView-style profile):
// green = taker buys, red = taker sells, the busiest row (POC) brighter. Falls back to the last 5 minutes early in a window.
function paintProfile(shift, ws) {
  const cv = $('vp-canvas'); if (!cv) return;
  const ctx = cv.getContext('2d'), wrap = $('chart'), dpr = window.devicePixelRatio || 1;
  const W0 = wrap.clientWidth, H0 = (() => { try { return chart.panes()[0].getHeight(); } catch { return wrap.clientHeight; } })();
  if (cv.width !== Math.round(W0 * dpr) || cv.height !== Math.round(H0 * dpr)) { cv.width = Math.round(W0 * dpr); cv.height = Math.round(H0 * dpr); cv.style.width = `${W0}px`; cv.style.height = `${H0}px`; }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0); ctx.clearRect(0, 0, W0, H0);
  if (!IND.vp) return;
  let from = ws; if (TA.trades.filter((t) => t.ts >= from).length < 30) from = now() - 300000;
  const lo0 = Math.min(...TA.trades.filter((t) => t.ts >= from).map((t) => t.price)), hi0 = Math.max(...TA.trades.filter((t) => t.ts >= from).map((t) => t.price));
  if (!(hi0 >= lo0)) return;
  const raw = Math.max(1, (hi0 - lo0) / 30), mag = 10 ** Math.floor(Math.log10(raw)), step = [1, 2, 5, 10].map((k) => k * mag).find((x) => x >= raw);
  const vp = volumeProfile(TA.trades, from, step, shift); if (!vp.rows.length) return;
  let axisW = 60; try { axisW = chart.priceScale('right').width(); } catch {}
  const right = W0 - axisW - 2, maxW = Math.min(110, W0 * 0.22), top = Math.max(...vp.rows.map((r) => r.vol));
  for (const r of vp.rows) {
    const y1 = sPrice.priceToCoordinate(r.price + step), y0 = sPrice.priceToCoordinate(r.price);
    if (y1 == null || y0 == null) continue;
    const h = Math.max(1, Math.abs(y0 - y1) - 1), y = Math.min(y0, y1), w = (r.vol / top) * maxW, wb = r.vol ? (r.buy / r.vol) * w : 0, poc = r.price + step / 2 === vp.poc;
    ctx.fillStyle = poc ? 'rgba(8,153,129,0.55)' : 'rgba(8,153,129,0.28)'; ctx.fillRect(right - w, y, wb, h);
    ctx.fillStyle = poc ? 'rgba(242,54,69,0.55)' : 'rgba(242,54,69,0.28)'; ctx.fillRect(right - w + wb, y, w - wb, h);
  }
  const yp = sPrice.priceToCoordinate(vp.poc);
  if (yp != null) { ctx.fillStyle = 'rgba(255,255,255,0.7)'; ctx.font = '10px -apple-system, sans-serif'; ctx.textAlign = 'right'; ctx.fillText('POC', right - maxW - 4, yp + 3); }
}
function paintIndBar() { for (const b of document.querySelectorAll('#indbar .zb')) b.classList.toggle('on', !!IND[b.dataset.ind]); }
document.getElementById('indbar')?.addEventListener('click', (e) => {
  const b = e.target.closest('.zb[data-ind]'); if (!b) return;
  IND[b.dataset.ind] = !IND[b.dataset.ind]; try { localStorage.setItem(IND_KEY, JSON.stringify(IND)); } catch {}
  paintIndBar(); applyOdds(); paintTA(); setPriceMarkers();
});
// The odds chart under the price can be closed (the owner, 2026-12-07: "can i have the option to close the odds chart"). Closed, its
// series move into the price pane hidden (they keep receiving points, so reopening shows the whole window) and the pane goes.
const ODDS_SERIES = [sPoly, sModel, sPolyDn, sModelDn, sKal];
function applyOdds() {
  const inPrice = sPoly.getPane().paneIndex() === 0;
  if (!IND.odds && !inPrice) { for (const x of ODDS_SERIES) { x.applyOptions({ visible: false }); x.moveToPane(0); } }
  else if (IND.odds && inPrice) {
    for (const k of Object.keys(TA.panes)) { for (const x of TA.panes[k]) chart.removeSeries(x); delete TA.panes[k]; } // the odds pane goes back right under the price
    try { for (let i = chart.panes().length - 1; i > 0; i--) chart.removePane(i); } catch {}
    for (const x of ODDS_SERIES) { x.moveToPane(1); x.applyOptions({ visible: x === sKal ? IV === '15m' : true }); }
    try { chart.panes()[1]?.setHeight(Math.round(($('chart').clientHeight || 400) * 0.28)); } catch {}
  }
  document.body.classList.toggle('noodds', !IND.odds);
  syncPanes();
}
applyOdds(); paintIndBar();
setInterval(() => { if (!document.hidden) try { paintTA(); } catch (e) { console.warn('indicators', e); } }, 1000);


// ---------------- state ----------------
const W = { start: 0, end: 0, market: null, tracker: null, engine: null, books: { Up: new OrderBook(), Down: new OrderBook() }, tokens: {}, cbOpen: null, ptbTimer: null,
  lines: [], prev: null, flagOn: false };
let sig5 = null, sigAt = 0, sigErr = null, cbCandles = [], cbLast = null, cbState = 'closed', clState = 'closed', polyState = 'closed';
const perSec = { price: [], poly: [], model: [], polyDn: [], modelDn: [], kal: [] }; // price: 5-second candles; poly/model: one point per second
const allMarkers = [], allGapMarkers = [];
let gapLog = (() => { try { return JSON.parse(localStorage.getItem(LOG_KEY) || '[]'); } catch { return []; } })();

// ---------------- feeds ----------------
const cl = new ChainlinkFeed({ now, onTick: (t) => onChainlink(t), onStatus: (s) => { clState = s.state; queue(); } });
const poly = new LiveFeed({ onEvents: (evs) => onPoly(evs), onStatus: (s) => { polyState = s.state; if (s.state === 'open' && s.reconnect) seedBooks(); queue(); } });

let cbWs = null, cbAttempt = 0;
function openCoinbase() {
  try { cbWs = new WebSocket(CB_WS); } catch { return setTimeout(openCoinbase, 5000); }
  cbState = 'connecting';
  cbWs.onopen = () => { cbAttempt = 0; cbState = 'open'; cbWs.send(JSON.stringify({ type: 'subscribe', product_ids: [`${coin.toUpperCase()}-USD`], channels: ['ticker', 'heartbeat'] })); };
  cbWs.onmessage = (ev) => {
    let m; try { m = JSON.parse(ev.data); } catch { return; }
    if (m.type !== 'ticker' || !m.price) return;
    const ts = Date.parse(m.time) || now(), price = +m.price;
    cbLast = { ts, price, recv: now() };
    if (+m.last_size > 0) { TA.trades.push({ ts, price, size: +m.last_size, side: m.side }); if (TA.trades.length > 250000 || (TA.trades.length % 1000 === 0 && TA.trades[0].ts < ts - 3700000)) TA.trades = TA.trades.filter((x) => x.ts >= ts - 3600000); }
    if (!(REF.src && now() - REF.at < 5000)) cl.fallback(ts, price); // Coinbase draws only while neither Chainlink nor the server's PolyBolt price arrives
    onLiveTrade(ts, price);
    if (!W.cbOpen && ts >= W.start * 1000 && ts < W.start * 1000 + 5000) W.cbOpen = { price, ts, src: 'first Coinbase trade' };
    step(); queue();
  };
  cbWs.onclose = () => { cbState = 'reconnecting'; setTimeout(openCoinbase, Math.min(30000, 1000 * 2 ** cbAttempt++)); };
  cbWs.openedAt = now();
  cbWs.onerror = () => { try { cbWs.close(); } catch {} };
}

// The server's PolyBolt relay (pbstream.py, /api/refprice): Chainlink once the owner's Chainlink key is saved, else Pyth. Chainlink
// ticks go in as the feed's own (so the strike, TWAP and settlement work exactly as before 2026-11-30); Pyth goes in as a
// fallback, ahead of Coinbase. 204 = the relay is off, and the page keeps drawing Coinbase.
const REF = { src: null, at: 0, last: 0, off: false };
async function pollRef() {
  if (document.hidden) return;
  try {
    const r = await fetch(`/api/refprice?since=${REF.last}`, { cache: 'no-store' });
    if (r.status !== 200) { REF.src = null; return; }
    const j = await r.json(), sym = `${coin}/usd`;
    for (const [ts, price] of j.ticks || []) {
      if (ts <= REF.last) continue;
      REF.last = ts;
      if (j.source === 'chainlink') { if (!cl.symbol) continue; cl.ingest([{ symbol: sym, ts, price }]); } else cl.fallback(ts, price, j.source || 'polybolt');
    }
    REF.src = j.source || null; REF.at = now();
  } catch { REF.src = null; }
}
if (coin === 'btc') setInterval(pollRef, 1000);

// the owner's screen 2026-11-20 08:04Z: Coinbase and Polymarket both "227 s old" with their sockets still open. A BTC ticker
// that says nothing for 8 s is a dead socket: close it (onclose reconnects). Same for the Polymarket book after 20 s.
setInterval(() => {
  const t = now();
  if (cbWs && cbState === 'open' && t - Math.max(cbWs.openedAt || 0, cbLast?.recv || 0) > 8000) { cbState = 'stalled'; try { cbWs.close(); } catch {} }
  if (poly.ws && polyState === 'open' && W.market && t - Math.max((poly.openedAt || 0) + CLOCK.offset, W.polyRecv || 0) > 20000) poly.reconnectNow();
}, 2000);
document.addEventListener('visibilitychange', () => { if (!document.hidden) { seedBooks(); queue(); tradeSettings(); } }); // back from the background: fresh books at once

async function refreshSigma() {
  try {
    const rows = await api.json('coinbase', `/products/${coin.toUpperCase()}-USD/candles?granularity=60`, { ttl: 20 });
    cbCandles = Array.isArray(rows) ? rows : [];
    sig5 = sigma5mBps(coinbaseCloses(cbCandles, Math.floor(now() / 60000) * 60));
    sigAt = now(); sigErr = sig5 == null ? 'fewer than 30 one-minute Coinbase returns' : null;
    const open = cbCandles.find((r) => r[0] === W.start);
    if (open && !W.cbOpen) W.cbOpen = { price: +open[3], ts: W.start * 1000, src: 'Coinbase 1-minute candle open' };
    if (!W.prev) { const p = cbCandles.filter((r) => r[0] >= W.start - SEC && r[0] < W.start); if (p.length) W.prev = { hi: Math.max(...p.map((r) => +r[2])), lo: Math.min(...p.map((r) => +r[1])), src: 'Coinbase' }; drawLevels(); }
  } catch (e) { sigErr = `Coinbase candles failed: ${e.message}`; }
  queue();
}

// ---------------- window ----------------
async function openWindow(start) {
  const wasLive = view.follow; // read before the axis changes (that fires the range handler with the new window)
  clearInterval(W.ptbTimer);
  if (W.tracker?.strike) { const old = { start: W.start, end: W.end, strike: W.tracker.strike, us: W.us }; setTimeout(() => settle(old), 4000); } // the closing tick lands ~1 s late
  const pre = W.next && W.next.market.slug === slugFor(coin, IV, start) ? W.next : null; // listed and subscribed ahead of time
  Object.assign(W, { start, end: start + SEC, market: null, cbOpen: null, prev: null, flagOn: false, next: null, openFc: null });
  W.books = pre ? pre.books : { Up: new OrderBook(), Down: new OrderBook() }; W.tokens = {};
  whales.reset(start);
  // the odds lines break at the window change instead of drawing a line from the old window to the new
  for (const [arr, ser] of [[perSec.poly, sPoly], [perSec.model, sModel], [perSec.polyDn, sPolyDn], [perSec.modelDn, sModelDn], [perSec.kal, sKal]]) gap(arr, start, ser);
  W.tracker = new StrikeTracker({ start, end: start + SEC, bandBps: 5, lookbackSec: 60 });
  W.engine = new SignalEngine({ startMs: start * 1000, endMs: (start + SEC) * 1000, stopBid: cfg.s1StopBid });
  const held = cl.ticks(`${coin}/usd`);
  for (const t of held) W.tracker.push(t.ts, t.price);
  pickStrike();
  const r = rangeOf(held, (start - SEC) * 1000, start * 1000);
  if (r && held[0]?.ts <= (start - SEC) * 1000 + 2000) W.prev = { ...r, src: 'Chainlink' };
  // whitespace from 2 minutes before the open to the close, so the axis always shows the whole window
  view.axisFrom = Math.max(start - 3600, Math.min(view.axisFrom ?? Infinity, start - SEC - 120)); // never shrinks on the left, so a scrolled view keeps its times
  const ws = []; for (let t = view.axisFrom; t <= start + SEC + 5; t++) ws.push({ time: t });
  const keepView = !wasLive && chart.timeScale().getVisibleRange();
  axis.setData(ws);
  if (keepView) try { chart.timeScale().setVisibleRange(keepView); } catch {} // the whitespace moved, so put his scrolled view back
  // one continuous chart: the last ~2.5 minutes of the old window stay on screen, scroll left for more
  if (wasLive) liveView(start); // only when he is watching live: never yank him out of history he scrolled to
  for (let i = allMarkers.length - 1; i >= 0; i--) if (allMarkers[i].shape === 'arrowDown' && allMarkers[i].time === start) allMarkers.splice(i, 1); // restored from before a reload
  W.openMk = { time: start, position: 'aboveBar', color: TV.cross, shape: 'arrowDown', size: 0.6, text: `${hhmm(start * 1000)} start` };
  addMarker(W.openMk, true);
  $('win').textContent = `${hhmm(start * 1000)}–${hhmm((start + SEC) * 1000)} UTC`;
  drawLevels();
  refreshSigma();
  W.ptbTimer = setInterval(fetchPtb, 3000); fetchPtb();
  W.us = W.usNext?.start === start ? W.usNext : null; W.usNext = null; fetchUs(start); // prefetched a minute ahead: the app's market is on screen the second the window opens
  W.kal = null;
  if (pre) setMarket(pre.market);
  // the Polymarket market for this window (listing can lag the clock by a few seconds)
  for (let i = 0; i < 20 && W.start === start && !W.market; i++) {
    try {
      const list = await api.upDownWindows([{ coin, iv: IV }]);
      const m = list.find((x) => x.slug === slugFor(coin, IV, start));
      if (m) { setMarket(m); break; }
    } catch (e) { $('feeds').dataset.err = `Gamma: ${e.message}`; }
    await new Promise((res) => setTimeout(res, 3000));
  }
  queue();
}

const sideMap = (m) => Object.fromEntries(m.outcomes.map((o, i) => [String(m.tokens[i]), /up/i.test(o) ? 'Up' : 'Down']));
function setMarket(m) {
  W.market = m;
  W.tokens = sideMap(m);
  if (m.priceToBeat) W.tracker.setStrike(m.priceToBeat, 'polymarket');
  poly.subscribe(m.tokens.map(String));
  seedBooks();
  setTimeout(() => { prefetchNext(W.start); prefetchUsNext(W.start); }, Math.max(0, (W.end - 60) * 1000 - now()));
  $('full').href = `index.html?market=${slugFor(coin, IV)}&tf=tick`;
}

// A minute before the close: find the next window and subscribe to its book too, so its odds are
// on screen the second it opens (the owner saw the odds line arrive ~40 s into a window).
async function prefetchNext(start) {
  for (let i = 0; i < 10 && W.start === start && !W.next; i++) {
    try {
      const list = await api.upDownWindows([{ coin, iv: IV }], { now: start + SEC - 1 });
      const m = list.find((x) => x.slug === slugFor(coin, IV, start + SEC));
      if (m && W.start === start) {
        W.next = { market: m, tokens: sideMap(m), books: { Up: new OrderBook(), Down: new OrderBook() } };
        poly.subscribe([...W.market.tokens, ...m.tokens].map(String));
        return;
      }
    } catch {}
    await new Promise((res) => setTimeout(res, 5000));
  }
}

async function seedBooks() {
  const m = W.market; if (!m) return;
  await Promise.all(m.tokens.map(async (tk) => {
    try { const b = await api.book(tk); const side = W.tokens[String(tk)]; if (side && W.market === m) { W.books[side].snapshot(b.bids, b.asks, now()); W.polyRecv = now(); } } catch {}
  }));
  step(); queue();
}

// Polymarket US, the market in the owner's phone app: its own target and window end, and its Up price.
async function fetchUs(start) {
  // the new window's target is the old window's closing average, published a moment after the close: ask every
  // second for the first 20 s (was every 3 s), then every 3 s
  for (let i = 0; i < 60 && W.start === start && !(W.us?.target); i++) {
    try { const u = await api.usMarket(coin, start, undefined, IV); if (u && W.start === start) { W.us = { ...W.us, ...u }; drawLevels(); queue(); } } catch {}
    if (!(W.us?.target)) await new Promise((res) => setTimeout(res, i < 20 ? 1000 : 3000));
  }
}
// A minute before the close: the app's NEXT market (its slug, window and first quotes), so the roll-over shows it at once.
async function prefetchUsNext(start) {
  for (let i = 0; i < 6 && W.start === start && !W.usNext; i++) {
    try { const u = await api.usMarket(coin, start + SEC, undefined, IV); if (u && W.start === start) { W.usNext = { ...u, bid: null, ask: null, bookAt: null }; return; /* its quotes are a minute old by the roll: the live poll fills them */ } } catch {}
    await new Promise((res) => setTimeout(res, 5000));
  }
}
// the owner, 2026-11-20: "better and faster updated". The US REST book is behind a 30 s Cloudflare cache, so first ask
// serve.py's socket relay (/api/us/live) every 300 ms; when it has nothing fresh (204) or fails, fall back to the
// REST poll every second and try the relay again after 5 s. One request in flight at a time.
let usBusy = false, usLiveRetry = 0, usRestAt = 0;
// the owner's screen 2026-11-20 19:08Z: "web ask (app unavailable)" on both sides and no Buy. One request that never answers
// used to hold usBusy forever and stop every later poll; now each US request is cut after 4 s (real time).
const usTimeout = () => (typeof AbortSignal.timeout === 'function' ? AbortSignal.timeout(4000) : undefined); // a hung request is cut at 4 s
setInterval(async () => { if (usBusy) return; usBusy = true; try { await tickUs(); } catch {} finally { usBusy = false; } }, 300);
async function tickUs() {
  const u = W.us; if (!u?.slug || document.hidden) return;
  const t = Date.now();
  if (t >= usLiveRetry) {
    const l = await api.usLive(u.slug, usTimeout()).catch(() => null);
    if (W.us !== u) return;
    if (l && (fin(l.bid) || fin(l.ask))) { u.bid = l.bid; u.ask = l.ask; u.bookAt = now(); queue(); return; }
    usLiveRetry = t + 5000;
  }
  if (t - usRestAt >= 1000) { usRestAt = t; await pollUs(); }
}
async function pollUs() {
  const u = W.us; if (!u?.slug || document.hidden) return;
  // /book goes through our proxy, which adds a unique query so Cloudflare's 30 s cache never answers (measured 2026-11-20).
  // 2026-11-19 ~13:50Z the US /book endpoint began answering 404 for live 5m windows while /market/slug still works:
  // then read the best bid/ask off the market itself, and stop asking /book for that window.
  // 2026-11-20 07:13Z: the US /book snapshot froze for 16-25 s while /market/slug kept moving, so the button
  // prices come from /market/slug every 2 s (the server still checks both feeds when it sets an order's limit);
  // /book only when the market carries no quotes.
  try { const m = await api.usMarket(coin, u.start ?? W.start, usTimeout(), IV); if (m && W.us === u && (fin(m.bid) || fin(m.ask))) { u.bid = m.bid; u.ask = m.ask; u.bookAt = now(); queue(); return; } } catch {}
  if (u.bookDead) return;
  try { const b = await api.usBook(u.slug, usTimeout()); if (b && W.us === u) { u.bid = b.bid; u.ask = b.ask; u.bookAt = now(); queue(); } } catch (e) { if (e.status === 404) u.bookDead = true; }
}
// Kalshi's 15-minute market (15m view only): its strike (= your app's target) and its Up (Yes) price, every 2 s.
setInterval(async () => {
  if (IV !== '15m' || document.hidden || !W.start) return;
  const start = W.start;
  try { const k = await api.kalshi15(coin, start); if (k && W.start === start) { const had = W.kal?.strike; W.kal = k; if (had !== k.strike) drawLevels(); queue(); } } catch {}
}, 2000);
const winEnd = () => (W.us?.end > 0 && Math.abs(W.us.end - W.end) <= 30 ? W.us.end : W.end); // the exchange's end, else ours

async function fetchPtb() {
  const tr = W.tracker;
  if (!tr || STRIKE_RANK[tr.strikeSource] >= STRIKE_RANK.polymarket || now() < tr.startMs) { if (tr?.strikeSource === 'polymarket') clearInterval(W.ptbTimer); return; }
  try { const v = await api.priceToBeat(slugFor(coin, IV, W.start)); if (v && W.tracker === tr) { tr.setStrike(v, 'polymarket'); drawLevels(); queue(); } } catch {}
}

function pickStrike() {
  const tr = W.tracker;
  // polymarket.com settles on Chainlink's 60-second TWAP, and a window's price to beat is that average at
  // its start; with a full minute of ticks before the start we can compute it exactly
  if ((STRIKE_RANK[tr.strikeSource] || 0) < STRIKE_RANK.twap60 && now() >= W.start * 1000 + 1500) {
    const tk = cl.ticks(`${coin}/usd`).filter((x) => x.ts >= (W.start - 60) * 1000 && x.ts <= W.start * 1000);
    if (tk.length >= 45 && tk[0].ts <= (W.start - 57) * 1000) {
      const v = twap(cl.ticks(`${coin}/usd`), (W.start - 60) * 1000, W.start * 1000);
      if (fin(v)) { tr.setStrike(v, 'twap60'); drawLevels(); return; }
    }
  }
  if (STRIKE_RANK[tr.strikeSource] >= STRIKE_RANK['open-tick']) return;
  const s = strikeFromTicks(tr.ticks, W.start);
  if (s && STRIKE_RANK[s.source] > (STRIKE_RANK[tr.strikeSource] || 0)) { tr.setStrike(s.price, s.source); drawLevels(); }
}

// ---------------- events ----------------
function onLiveTrade(ts, price) {
  LIVE.cb.push({ ts, price }); while (LIVE.cb.length && LIVE.cb[0].ts < ts - 120000) LIVE.cb.shift();
  if (LIVE.basis == null) return;
  const sec = Math.floor(ts / 1000), v = price + LIVE.basis;
  if (sec < LIVE.clSec) return; // Chainlink already covers that second
  const last = LIVE.pts[LIVE.pts.length - 1];
  if (last && last.time === sec) last.value = v; else if (!last || sec > last.time) LIVE.pts.push({ time: sec, value: v }); else return;
  try { sLive.update({ time: sec, value: v }); } catch {}
  // the owner 2026-11-20: "keep the chart the most up to date you can". Chainlink ticks once a second and lands ~1-2 s late,
  // so the forming candle also follows Coinbase (moved onto Chainlink by the measured gap) the moment a trade prints;
  // the next Chainlink tick for a newer moment takes over the close again.
  pushCandle(v, ts);
  LIVE.at = now();
}
function onLiveChainlink(t) {
  // the gap between Chainlink and Coinbase at the same moment, smoothed (it drifts by a few dollars a minute)
  const c = priceAt(LIVE.cb, t.ts);
  if (c && t.ts - c.ts < 2000) { const g = t.price - c.price; LIVE.basis = LIVE.basis == null ? g : LIVE.basis + 0.15 * (g - LIVE.basis); LIVE.n++; }
  const sec = Math.floor(t.ts / 1000);
  if (sec < LIVE.clSec) return;
  LIVE.clSec = sec;
  LIVE.pts = [{ time: sec, value: t.price }, ...LIVE.pts.filter((x) => x.time > sec)];
  try { sLive.setData(LIVE.pts.map((x) => ({ ...x }))); } catch {}
}
function onChainlink(t) {
  // No server clock: a Chainlink tick can't arrive before it was stamped, nor normally > 5 s after,
  // so a lag outside [-1 s, 5 s] means the phone clock is off; correct it by the measured lag.
  // One slow tick must not move the clock (a 10 s stale tick once made the countdown 10 s long), so
  // use the SMALLEST lag of 15 ticks: that is the clock error plus the feed's fastest delivery.
  if (CLOCK.src === 'phone' && t.late !== true && !t.src) {
    CLOCK.lags = (CLOCK.lags || []).concat(t.recv - t.ts).slice(-15);
    const minLag = Math.min(...CLOCK.lags);
    if (CLOCK.lags.length >= 15 && (minLag < -1000 || minLag > 4000)) { CLOCK.offset -= minLag - 300; CLOCK.src = 'chainlink'; CLOCK.lags = []; }
  }
  const sec = Math.floor(t.ts / 1000);
  if (sec >= W.end) { /* a tick past the close belongs to the next window; the clock rolls it */ }
  W.tracker?.push(t.ts, t.price); if (W.tracker && (STRIKE_RANK[W.tracker.strikeSource] || 0) < STRIKE_RANK.twap60) pickStrike();
  pushCandle(t.price, t.ts);
  onLiveChainlink(t);
  step(); queue();
}

function onPoly(evs) {
  W.polyRecv = now();
  for (const e of evs) {
    const nx = W.next?.tokens[e.asset], side = W.tokens[e.asset] || nx; if (!side) continue;
    const b = W.tokens[e.asset] ? W.books[side] : W.next.books[side];
    if (e.type === 'book') b.snapshot(e.bids, e.asks, e.tsMs);
    else if (e.type === 'change') b.set(e.side, e.price, e.size);
    else if (e.type === 'trade') { b.lastTrade = e.price; if (W.tokens[e.asset]) whales.add({ side, taker: e.side, price: e.price, size: e.size, tsMs: e.tsMs || now() }); }
  }
  step(); queue();
}

// Feed the signal engine with everything it reads, at this moment.
function step() {
  const tr = W.tracker, eng = W.engine;
  if (IV !== '5m') return; // S1/S2 are the 5-minute paper trader's rules; no rule for 15-minute windows
  if (!tr || !eng || !tr.strike || !tr.last) return;
  const t = now(), clNow = tr.last.price;
  const p30 = priceAt(cl.ticks(), t - 30000);
  const U = W.books.Up, D = W.books.Down;
  const evs = eng.step({
    nowMs: t, sig5Bps: sig5,
    cbMoveBps: cbLast && W.cbOpen ? bps(cbLast.price, W.cbOpen.price) : null,
    clMoveBps: bps(clNow, tr.strike), leadBps: strikeOk() ? bps(clNow, tr.strike) : null, // S2 needs the real strike
    back30Bps: p30 && p30.ts <= t - 25000 ? bps(clNow, p30.price) : null,
    ...(webFresh() ? { upAsk: U.bestAsk, downAsk: D.bestAsk, upBid: U.bestBid, downBid: D.bestBid } : { upAsk: null, downAsk: null, upBid: null, downBid: null }), // never trade a stale book
  });
  for (const e of evs) {
    const sec = Math.floor(e.ts / 1000);
    if (e.type === 'BUY') addMarker({ time: sec, position: e.side === 'Up' ? 'belowBar' : 'aboveBar', color: e.side === 'Up' ? col('--up') : col('--down'), shape: e.side === 'Up' ? 'arrowUp' : 'arrowDown', text: `BUY ${e.side.toUpperCase()} ${e.kind}` });
    else addMarker({ time: sec, position: 'aboveBar', color: col('--warn'), shape: 'circle', text: 'SELL' });
    alertUser(`${e.type === 'BUY' ? `BUY ${e.side.toUpperCase()} (${e.kind})` : 'SELL (stop)'}: ${e.why}. Paper-trader rule, unproven.`, e.type === 'BUY' ? 880 : 520);
  }
}

// ---------------- drawing ----------------
function gap(arr, sec, series) { const last = arr[arr.length - 1]; if (last && sec > last.time) { arr.push({ time: sec }); series.update({ time: sec }); for (const x of mirrors(series)) x.update({ time: sec }); } }
const mirrorMap = new Map([[sPoly, [oUp]], [sModel, [oUpF]], [sPolyDn, [oDn]], [sModelDn, [oDnF]], [sKal, [oKal]]]); // series -> the Odds tab's copy
const mirrors = (s) => mirrorMap.get(s) || [];
function pushPoint(arr, sec, value, series) {
  const last = arr[arr.length - 1];
  if (last && last.time === sec) last.value = value;
  else if (!last || sec > last.time) { arr.push({ time: sec, value }); while (arr.length > 3600) arr.shift(); }
  else return;
  series.update({ time: sec, value });
  for (const x of mirrors(series)) x.update({ time: sec, value });
}

// Every price the chart draws (Chainlink ticks, and Coinbase trades at Chainlink's level), kept for an hour so the candles
// can be rebuilt at any timeframe. candleSt.closeMs = the newest moment the last candle's close came from.
const RAW = [];
let candleSt = { closeMs: 0 };
const MAX_BARS = () => (TF === 0 ? 20000 : TF === 1 ? 7200 : 2400);
function pushCandle(p, atMs) {
  const lastRaw = RAW[RAW.length - 1];
  if (!lastRaw || atMs >= lastRaw.ms) { RAW.push({ ms: atMs, p }); if (RAW.length % 500 === 0) trimTicks(RAW); }
  const arr = perSec.price, c = addTick(arr, atMs, p, TF, candleSt);
  if (!c) return;
  if (arr.length > MAX_BARS() + 200) { arr.splice(0, arr.length - MAX_BARS()); sPrice.setData(arr.map((x) => ({ ...x }))); return; }
  try { sPrice.update({ ...c }); } catch { sPrice.setData(arr.map((x) => ({ ...x }))); }
}
// Rebuild the candles at the chosen timeframe from the kept ticks (and Coinbase minutes before them for 1m / 5m).
function setTimeframe(tf) {
  TF = tf; try { localStorage.setItem(TF_KEY, String(tf)); } catch {}
  const { candles, state } = buildCandles(RAW, TF, TF >= 60 ? cbCandles : []);
  const keep = candles.slice(-MAX_BARS());
  perSec.price.length = 0; perSec.price.push(...keep); candleSt = state;
  sPrice.setData(keep.map((x) => ({ ...x })));
  chart.applyOptions({ timeScale: { secondsVisible: TF < 60 } });
  for (const m of allMarkers) { m.t0 ??= m.time; m.time = TF ? Math.floor(m.t0 / TF) * TF : m.t0; }
  allMarkers.sort((a, b) => a.time - b.time);
  refreshMarkers();
  paintTf(); paintSpeed(); try { paintTA(); } catch {}
}
function paintTf() {
  for (const b of document.querySelectorAll('#tfbar .zb')) b.classList.toggle('on', +b.dataset.tf === TF);
  const lg = document.getElementById('lg-candle'); if (lg) lg.textContent = `▮ price ${TF ? `${tfLabel(TF)} candles` : 'tick by tick'}`;
}

function addMarker(m, quiet) {
  m.t0 ??= m.time; if (TF) m.time = Math.floor(m.t0 / TF) * TF; // markers sit on a candle
  allMarkers.push(m);
  allMarkers.sort((a, b) => a.time - b.time);
  while (allMarkers.length > 200) allMarkers.shift();
  setPriceMarkers();
}

function drawStrikeSegs() {
  const keys = [...strikeSegs.keys()].sort((a, b) => a - b);
  while (keys.length > 24) strikeSegs.delete(keys.shift());
  const d = [];
  for (const st of keys) d.push({ time: st, value: strikeSegs.get(st) }, { time: st + SEC - 1, value: strikeSegs.get(st) }); // ends where the next begins
  sStrike.setData(d.filter((x, i, a) => !i || x.time > a[i - 1].time));
}
function drawLevels() {
  paintOpenMarker();
  for (const l of W.lines) sPrice.removePriceLine(l);
  W.lines = [];
  const add = (price, color, title, style = LineStyle.Solid, width = 1) => price > 0 && W.lines.push(sPrice.createPriceLine({ price, color, lineWidth: width, lineStyle: style, axisLabelVisible: true, title }));
  const K = W.tracker?.strike;
  if (K) {
    W.lines.push(sPrice.createPriceLine({ price: K, color: C.strike, lineWidth: 1, lineVisible: false, axisLabelVisible: false /* the owner 2026-12-12: "and target thing"; the orange strike line stays */, title: W.us?.target ? `Strike · app ${usd(W.us.target, 2)}` : 'Strike' }));
    if (strikeSegs.get(W.start) !== K) { strikeSegs.set(W.start, K); drawStrikeSegs(); }
  }
  const kK = W.kal?.strike;
  if (IV === '15m' && kK > 0) W.lines.push(sPrice.createPriceLine({ price: kK, color: KAL, lineWidth: 1, lineStyle: LineStyle.Dotted, axisLabelVisible: true, title: 'Kalshi strike' }));
  const simple = document.body.classList.contains('simple');
  if (W.prev && !simple) { add(W.prev.hi, C.prev, 'Prev H', LineStyle.Dashed); add(W.prev.lo, C.prev, 'Prev L', LineStyle.Dashed); }
  const ref = W.tracker?.last?.price || K;
  if (ref && cfg.roundStep > 0 && !simple) { add(Math.ceil(ref / cfg.roundStep) * cfg.roundStep, C.round, '', LineStyle.Dotted); add(Math.floor(ref / cfg.roundStep) * cfg.roundStep, C.round, '', LineStyle.Dotted); }
  W.expLines = K ? [sPrice.createPriceLine({ price: K, color: 'rgba(247,166,0,0.3)', lineWidth: 1, lineStyle: LineStyle.Dashed, axisLabelVisible: false, title: '+1σ' }), sPrice.createPriceLine({ price: K, color: 'rgba(247,166,0,0.3)', lineWidth: 1, lineStyle: LineStyle.Dashed, axisLabelVisible: false, title: '−1σ' })] : [];
  W.lines.push(...W.expLines);
}

let queued = false;
function queue() { if (queued) return; queued = true; requestAnimationFrame(() => { queued = false; paint(); }); }

// The fair chance in the app's terms (Polymarket US, the owner's app): its own target, Coinbase moved onto BRTI.
// Needs no Chainlink and no polymarket.com strike, so it keeps working when either goes quiet.
function appFair(t) {
  const u = W.us; if (!fin(u?.target) || sig5 == null) return null;
  if (W.basis?.start !== W.start && t >= W.start * 1000 + 1000) {
    const b = appBasis(LIVE.cb, W.start * 1000, u.target);
    W.basis = { start: W.start, v: b ?? 0, measured: b != null }; // opened mid-window: Coinbase as is (BRTI is usually within a few dollars)
  }
  const bs = W.basis?.start === W.start ? W.basis : { v: 0, measured: false };
  const m = appModel({ cbTicks: LIVE.cb, target: u.target, basis: bs.v, sig5Bps: sig5, nowMs: t, endMs: winEnd() * 1000, driftSec: cfg.driftSec, carry: cfg.carry });
  return m ? { ...m, basis: bs.v, measured: bs.measured } : null;
}
function current() {
  const c = currentWeb(), mApp = appFair(c.t);
  // c.m is the fair chance everything shows: the app's when we have it, else polymarket.com's (only once its strike is verified)
  c.mWeb = c.m; c.m = mApp || (strikeOk() ? c.mWeb : null); c.src = mApp ? 'app' : c.m ? 'web' : null;
  return c;
}
function currentWeb() {
  const tr = W.tracker, t = now();
  if (!tr || !tr.last) return { t };
  const price = tr.last.price, left = (W.end * 1000 - t) / 1000;
  const p60 = priceAt(cl.ticks(), t - cfg.driftSec * 1000);
  const drift = p60 && t - p60.ts >= cfg.driftSec * 500 ? (price - p60.price) / ((t - p60.ts) / 1000) : 0;
  const k = Math.max(0, Math.min(MODEL_DEFAULTS.avgSec, MODEL_DEFAULTS.avgSec - left)); // seconds of the final average already seen
  const soFar = k >= 1 ? { sum: twap(tr.ticks, (W.end - MODEL_DEFAULTS.avgSec) * 1000, t) * k, n: k } : null;
  const m = model({ price, strike: tr.strike, sig5Bps: sig5, secsLeft: left, driftPerSec: drift, carry: cfg.carry, avgSec: MODEL_DEFAULTS.avgSec, soFar });
  const polyUp = W.books.Up.displayed ?? (W.books.Down.displayed != null ? 1 - W.books.Down.displayed : null);
  return { t, price, left, drift, m, polyUp, gap: m ? oddsGap(polyUp, m.pUp, cfg.gapPts) : null, tw: twap(tr.ticks, W.start * 1000, Math.min(t, W.end * 1000)) };
}

let lastConeSec = 0;
function paint() {
  const c = current(), t = c.t, tr = W.tracker;
  const left = (winEnd() * 1000 - t) / 1000;
  $('cd').textContent = mmss(left);
  $('bn-cd').textContent = mmss(left);
  $('utc').textContent = `UTC ${new Date(t).toISOString().slice(11, 19)}`; $('bn-cd').className = `bn-cd ${left <= 90 ? 'late' : ''}`;
  $('cd').className = `cd ${left <= 90 ? 'late' : ''}`;
  if (!tr) return;
  const m = c.m, sec = Math.floor(t / 1000);
  // odds strip
  $('pup').textContent = m ? pc(m.pUp) : '—';
  $('pup').className = `big ${m ? cls(m.pUp - 0.5) : ''}`;
  $('pup-sub').textContent = m ? `est. ${usd(m.projEnd)} ± ${usd(m.expMove)}` : !tr.strike ? 'waiting for the strike' : sig5 == null ? (sigErr || 'loading volatility') : '';
  $('poly').textContent = fin(c.polyUp) ? cents(c.polyUp) : '—';
  const U = W.books.Up, D = W.books.Down;
  $('poly-sub').textContent = U.bestBid != null || U.bestAsk != null ? `Up ${cents(U.bestBid)} / ${cents(U.bestAsk)} · Down ${cents(D.bestBid)} / ${cents(D.bestAsk)}` : W.market ? 'waiting for the book' : 'finding the window on Polymarket';
  const g = c.gap;
  $('gap').textContent = g ? `${sgn(g.gap, 0)} pts` : '—';
  $('gapbox').className = `cell gap ${g?.flag ? 'flag' : ''}`;
  $('gap-sub').textContent = g ? (g.flag ? `⚑ Polymarket prices ${g.cheaper} ${Math.abs(g.gap).toFixed(0)} pts below the model` : `under ${cfg.gapPts} pts`) : '';
  if (g?.flag && !W.flagOn && left > 0 && strikeOk()) {
    W.flagOn = true;
    allGapMarkers.push({ time: sec, position: 'inBar', color: col('--warn'), shape: 'circle', size: 0.6, text: `${sgn(g.gap, 0)}` });
    gapMarkers.setMarkers(allGapMarkers.filter((x) => perSec.poly.length && x.time >= perSec.poly[0].time));
    recordFlag(g, c);
    alertUser(`Gap ${sgn(g.gap, 0)} pts: Polymarket Up ${cents(c.polyUp)} vs model ${pc(c.mWeb.pUp)}. ${g.cheaper} is cheaper than the model.`, 660);
  } else if (g && !g.flag && Math.abs(g.gap) < cfg.gapPts - 1) W.flagOn = false; // 1 pt of hysteresis
  // signal
  const st = W.engine.state(), last = W.engine.events[W.engine.events.length - 1];
  $('sig').textContent = st.text;
  $('sig').className = `sig ${st.side === 'Up' ? 'up' : st.side === 'Down' ? 'down' : st.sold ? 'sold' : ''}`;
  $('sig-why').textContent = last ? `${hhmm(last.ts)}:${new Date(last.ts).toISOString().slice(17, 19)} ${last.why}` : sigHint(t);
  paintBanner(c, t);
  paintSides(c);
  paintTrade();
  paintAdvisor(t);
  paintLatency(t);
  paintBigPrice(c, t);
  if (document.body.classList.contains('odds')) paintOddsCards(c);
  // chart: model and odds per second, cone, TWAP, ±1σ at the strike
  if (m && t <= W.end * 1000) { pushPoint(perSec.model, sec, m.pUp * 100, sModel); pushPoint(perSec.modelDn, sec, (1 - m.pUp) * 100, sModelDn); }
  if (fin(c.polyUp) && t <= W.end * 1000) pushPoint(perSec.poly, sec, c.polyUp * 100, sPoly);
  const dnPx = W.books.Down.displayed ?? (fin(c.polyUp) ? 1 - c.polyUp : null);
  if (fin(dnPx) && t <= W.end * 1000) pushPoint(perSec.polyDn, sec, dnPx * 100, sPolyDn);
  const kMid = W.kal && fin(W.kal.bid) && fin(W.kal.ask) && W.kal.ask >= W.kal.bid ? (W.kal.bid + W.kal.ask) / 2 : null;
  if (fin(kMid) && t <= W.end * 1000) pushPoint(perSec.kal, sec, kMid * 100, sKal);
  const twT = Math.max(sec, W.start);
  if (fin(c.tw) && twT >= (W.twapT || 0)) { W.twapT = twT; sTwap.update({ time: twT, value: c.tw }); } // a clock fix can step time back
  if (m && W.expLines?.length) { W.expLines[0].applyOptions({ price: tr.strike + m.expMove }); W.expLines[1].applyOptions({ price: tr.strike - m.expMove }); }
  if (sec !== lastConeSec) {
    lastConeSec = sec;
    const pts = m && cfg.cone !== false ? cone({ price: c.price, nowSec: sec, endSec: W.end, sigSec: m.sigSec, drift: m.drift }) : [];
    const ser = (k) => pts.map((p) => ({ time: Math.round(p.t), value: p[k] })).filter((p, i, a) => !i || p.time > a[i - 1].time);
    sMid.setData(ser('mid')); sU1.setData(ser('u1')); sD1.setData(ser('d1')); sU2.setData(ser('u2')); sD2.setData(ser('d2'));
    const midS = ser('mid'), endPt = midS[Math.floor((midS.length - 1) * 0.75)]; // a little before the end so the label isn't cut off at the edge
    if (endPt && m && fin(m.pUp)) {
      const up = m.pUp >= 0.5, pc = Math.round(Math.max(m.pUp, 1 - m.pUp) * 100);
      coneMarks.setMarkers([{ time: endPt.time, position: up ? 'aboveBar' : 'belowBar', shape: up ? 'arrowUp' : 'arrowDown', color: up ? TV.up : TV.down, text: `close: ${up ? 'UP' : 'DOWN'} ${pc}% (guide)${fin(c.polyUp) ? ` · market ${Math.round((up ? c.polyUp : 1 - c.polyUp) * 100)}%` : ''}` }]);
    } else coneMarks.setMarkers([]);
    const fin0 = midS.at(-1);
    if (fin0 && fin(fin0.value)) {
      const o = { price: fin0.value, color: 'rgba(255,255,255,0.75)', lineWidth: 1, lineStyle: LineStyle.Dashed, axisLabelVisible: false, title: 'end guide' }; // line only, no axis box (the owner, 2026-12-12)
      if (endLine) endLine.applyOptions(o); else endLine = sPrice.createPriceLine(o);
    } else if (endLine) { sPrice.removePriceLine(endLine); endLine = null; }
    paintOpenCone(c, m, sec);
  }
  // table
  const row = (id, v, k = '') => { const e = $(id); e.textContent = v; e.className = k; };
  row('t-strike', tr.strike ? usd(tr.strike, 2) : '—');
  $('t-strike-src').textContent = tr.strike ? { twap60: 'Chainlink 60 s average before the start (polymarket.com rule)', polymarket: "Polymarket's price to beat", 'open-tick': 'Chainlink at the open', 'first-tick': 'first Chainlink tick (approx.)', manual: 'typed in' }[tr.strikeSource] : '';
  row('t-dist', m ? `${sgn(m.dist, 0)} / ${usd(m.expMove)}` : '—', m ? cls(m.dist) : '');
  row('t-bps', m ? sgn(m.distBps, 1, ' bp') : '—', m ? cls(m.dist) : '');
  row('t-twap', fin(c.tw) && c.price ? sgn(c.price - c.tw, 0) : '—', fin(c.tw) ? cls(c.price - c.tw) : '');
  row('t-vol', sig5 != null ? `${sig5.toFixed(1)} bp / 5 min` : '—');
  $('t-vol-sub').textContent = sig5 != null ? `≈ ${(sig5 / Math.sqrt(5) * Math.sqrt(525600) / 100).toFixed(0)}% a year · Coinbase 1-min, last hour` : sigErr || '';
  row('t-mom', fin(c.drift) && c.drift ? `${sgn(c.drift * 60, 1)} $/min` : '—', cls(c.drift));
  row('t-cb', cbLast && c.price ? sgn(bps(cbLast.price, c.price), 1, ' bp') : '—');
  const mt = tr.metrics(t);
  row('t-cross', tr.strike ? `${mt.crossings ?? 0}` : '—');
  row('t-prev', W.prev ? `${usd(W.prev.hi)} / ${usd(W.prev.lo)}` : '—');
  $('t-prev-src').textContent = W.prev?.src || '';
  row('t-sess', session(new Date(t).getUTCHours()));
  paintLog();
  const age = cl.lastRecv ? (t - cl.lastRecv) / 1000 : null;
  $('feeds').innerHTML = [
    REF.src === 'chainlink' && now() - REF.at < 5000 && !cl.usingFallback
      ? feedDot('Chainlink', true, `via the server (PolyBolt), ${age !== null ? `${age.toFixed(1)} s ago` : ''}`)
      : cl.usingFallback || cl.retired
      ? feedDot('Chainlink', false, `${cl.retired ? 'retired by Polymarket (moved to PolyBolt)' : clState}, price drawn from ${REF.src && now() - REF.at < 5000 ? `${REF.src} (PolyBolt)` : 'Coinbase'}`)
      : feedDot('Chainlink', clState === 'open' && age !== null && age < 5, age !== null ? `${age.toFixed(1)} s ago, lag ${Math.round(cl.lagMs)} ms` : clState),
    feedDot('Polymarket', polyState === 'open', polyState),
    feedDot('Coinbase', cbState === 'open', cbState),
  ].join('') + ($('feeds').dataset.err ? ` <span class="neg">${$('feeds').dataset.err}</span>` : '');
}
const feedDot = (name, ok, txt) => `<span class="fd ${ok ? 'ok' : ''}"><i></i>${name} <span class="muted">${txt}</span></span>`;

// Simple mode: one line that says what to do. A BUY shows for 20 s after it fires, then HOLD; a SELL
// shows until the window ends. 'fair' is the model's chance for that side.
// UP / DOWN boxes: what a share of each side costs (the ask), the model's fair chance, and the edge
// (fair - ask, in points). A side with an edge of gapPts or more lights up.
// The strike is verified only when it is Polymarket's own price to beat (or typed in). Until then a
// guessed strike can flip the fair side (the owner, 2026-11-18 08:18: ours $64,525.40 vs Polymarket
// $64,512.13 made a false 17-point edge), so edges, gap flags and S2 stay off.
const strikeOk = () => ['polymarket', 'twap60', 'manual'].includes(W.tracker?.strikeSource);
// Polymarket US (the owner's app) settles on BRTI, a few dollars off Chainlink. Its target minus our verified
// Chainlink strike is that gap at the start; adding it shows our fast price in the app's terms.
const usBasis = () => { const tg = W.us?.target, K = W.tracker?.strike; return strikeOk() && fin(tg) && fin(K) && Math.abs(tg - K) < 150 ? tg - K : null; };
// The app's (Polymarket US) best bid/ask for one side, when fresh (under 10 s). Its book is Up only: Down = 1 - Up.
function appQuote(side) {
  const u = W.us; if (!u || u.bookAt == null || now() - u.bookAt > 10000) return null;
  const bid = side === 'Up' ? u.bid : fin(u.ask) ? 1 - u.ask : null, ask = side === 'Up' ? u.ask : fin(u.bid) ? 1 - u.bid : null;
  return fin(bid) || fin(ask) ? { bid, ask } : null;
}
// polymarket.com's book counts only while its feed is live (a change in the last 10 s).
const webFresh = () => polyState === 'open' && W.polyRecv != null && now() - W.polyRecv < 10000;
// The price the owner would pay is the app's ask. While the app's quote is live, only the app counts: a side the app shows
// no ask for is "—", never polymarket.com's (2026-11-20 08:04Z the app showed Down "–" and the page lit a false +40
// edge off a polymarket.com ask 227 s old). polymarket.com's ask is used only when the app is unavailable and its own
// feed is live. A stale price is shown greyed and never makes an edge.
function sideEdges(c) {
  const m = c.m, out = {}, appLive = !!(appQuote('Up') || appQuote('Down')), wf = webFresh();
  for (const [side, fair] of [['Up', m ? m.pUp : null], ['Down', m ? 1 - m.pUp : null]]) {
    const q = appQuote(side), web = W.books[side].bestAsk;
    const src = appLive ? 'app' : wf ? 'web' : 'stale';
    const ask = src === 'app' ? (fin(q?.ask) ? q.ask : null) : src === 'web' ? web : null;
    out[side] = { ask, web: wf ? web : null, staleWeb: !wf && fin(web) ? web : null, src, fair, edge: fin(ask) && fin(fair) ? (fair - ask) * 100 : null };
  }
  return out;
}
// Delay: CL = when the newest Chainlink tick reached this page minus its own timestamp (stale when no
// tick for a while: then the age counts); PM = seconds since the last Polymarket book change.
// The big live price: Chainlink (what polymarket.com settles on) and Coinbase (usually first), each with its delay.
let lastBig = null;
// ---------------- whole-window and next-window forecasts (predlog.py records and scores both) ----------------
// At the open: a random walk from the price at the open, so the middle line is flat and the band is ±1σ by the close.
// Its chance is the server's, made in the window's first 30 s (or the page's own first one when the server has none).
function paintOpenCone(c, m, sec) {
  if (!m || cfg.cone === false || sec < W.start || sec > W.end) return;
  if (!W.openFc) {
    const at = priceAt(cl.ticks(), W.start * 1000 + 1000), p0 = at && at.ts >= W.start * 1000 - 3000 ? at.price : W.tracker?.strike;
    if (!fin(p0)) return;
    const pts = cone({ price: p0, nowSec: W.start, endSec: W.end, sigSec: m.sigSec, drift: 0 });
    W.openFc = { p: sec - W.start <= 40 ? m.pUp : null, lo: pts[pts.length - 1].d1, hi: pts[pts.length - 1].u1 };
    const ser = (k) => pts.map((q) => ({ time: Math.round(q.t), value: q[k] })).filter((q, i, a) => !i || q.time > a[i - 1].time);
    sOpenMid.setData(ser('mid')); sOpenU1.setData(ser('u1')); sOpenD1.setData(ser('d1'));
  }
}
const sidePct = (p) => { const up = p >= 0.5; return `${up ? 'UP' : 'DOWN'} ${Math.min(99, Math.round((up ? p : 1 - p) * 100))}%`; };
function paintForecast(pu) {
  const el = $('px-fc'); if (!el) return;
  const o = PAT.open?.pUp ?? W.openFc?.p, bs = usBasis() ?? 0, rec = PAT.forecasts || {};
  const scored = (r) => (r && r.called ? ` · record ${r.hit}% of ${r.called}` : ' · not scored yet');
  const a = [];
  a.push(`Whole window: at open ${fin(o) ? sidePct(o) : '—'} → now ${fin(pu) ? sidePct(pu) : '—'}` +
    (W.openFc ? ` · close 68% range ${usd(W.openFc.lo + bs)}–${usd(W.openFc.hi + bs)} (white dashes)` : '') + scored(rec.open));
  const n = PAT.next;
  if (n && n.start) {
    const why = n.same == null ? (IV === '15m' ? 'no measured lean on 15-minute windows' : 'waiting for this window')
      : `coin flip: the same result ${n.k > 1 ? `after ${n.k} in a row ` : ''}came up ${(n.same * 100).toFixed(1)}% of ${n.n.toLocaleString()} windows`;
    a.push(`Next window ${hhmm(n.start * 1000)}: ${n.pUp === 0.5 ? '50/50' : `${n.pUp > 0.5 ? 'UP' : 'DOWN'} ${(Math.max(n.pUp, 1 - n.pUp) * 100).toFixed(1)}%`} · ${why}${scored(rec.pre)}`);
  }
  el.innerHTML = a.map((x) => `<div>${x}</div>`).join('');
  el.hidden = false;
}
// ---------------- chart patterns (server-detected, patterns.py; scored in the Record tab) ----------------
const PAT = { list: [], weights: {}, n: {}, minN: 100, seen: new Set(), next: null, open: null, forecasts: null };
async function fetchPatterns() {
  if (document.hidden) return;
  try {
    const r = await fetch(`/api/patterns?iv=${IV}`, { cache: 'no-store' }); if (!r.ok) return;
    const j = await r.json();
    Object.assign(PAT, { list: j.patterns || [], weights: j.weights || {}, n: j.n || {}, minN: j.min_n || 100, next: j.next || null, open: j.open || null, forecasts: j.forecasts || null });
    for (const x of PAT.list) {
      const k = `${x.t}:${x.name}`; if (PAT.seen.has(k)) continue; PAT.seen.add(k);
      const up = x.dir === 'Up';
      addMarker({ time: x.t, position: up ? 'belowBar' : 'aboveBar', color: up ? '#4dd0a7' : '#ff7a85', shape: up ? 'arrowUp' : 'arrowDown', size: 0.8, text: `${x.label} ${up ? '↑' : '↓'}` });
    }
    queue();
  } catch {}
}
setInterval(fetchPatterns, 5000); setTimeout(fetchPatterns, 1500);
// The patterns that completed inside this window; a pattern moves the odds only once its record earned a weight.
function patternNow() {
  const here = PAT.list.filter((x) => x.t >= W.start && x.t < W.end);
  let adj = null; const m = current().m;
  if (m && fin(m.pUp)) {
    let x = Math.log(Math.min(Math.max(m.pUp, 1e-4), 1 - 1e-4) / (1 - Math.min(Math.max(m.pUp, 1e-4), 1 - 1e-4))), moved = false;
    for (const p of here) { const w = PAT.weights[p.name]; if (fin(w)) { x += p.dir === 'Up' ? w : -w; moved = true; } }
    if (moved) adj = 1 / (1 + Math.exp(-x));
  }
  return { here, adj };
}
function paintPattern(pat, base) {
  const el = $('px-pat'); if (!el) return;
  if (!pat.here.length) { el.hidden = true; return; }
  el.hidden = false;
  const last = pat.here[pat.here.length - 1], up = last.dir === 'Up';
  const w = PAT.weights[last.name], n = PAT.n[last.name] || 0;
  const t = new Date(last.t * 1000).toISOString().slice(11, 16);
  el.className = `px-pat ${up ? 'up' : 'down'}`;
  el.textContent = `Pattern: ${last.label} ${up ? '↑' : '↓'} at ${t}${pat.here.length > 1 ? ` (+${pat.here.length - 1} more)` : ''} · ` +
    (fin(w) && fin(pat.adj) && fin(base) ? `counted in Likely: ${pat.adj >= base ? '+' : '−'}${Math.abs((pat.adj - base) * 100).toFixed(0)} pts` : `not counted yet: unproven (${n} of ${PAT.minN} scored)`);
}
function paintKalshi() {
  const el = $('px-kal'); el.hidden = IV !== '15m'; if (el.hidden) return;
  const k = W.kal, K = W.tracker?.strike, app = W.us?.target;
  if (!k?.strike) { el.textContent = 'Kalshi: waiting for the market'; return; }
  const parts = [`Kalshi strike ${usd(k.strike, 2)}`];
  if (fin(app)) parts.push(Math.abs(app - k.strike) < 0.005 ? 'same as your app' : `app ${usd(app, 2)}`);
  if (fin(K) && strikeOk()) parts.push(`polymarket.com ${usd(K, 2)} (${K >= k.strike ? '+' : '−'}$${Math.abs(K - k.strike).toFixed(2)})`);
  if (fin(k.bid) && fin(k.ask)) parts.push(`Up ${cents(k.bid)}/${cents(k.ask)}`);
  el.textContent = parts.join(' · ');
}
// the owner's screen 2026-11-20 18:49:40Z: our price $58,272 (spot), the app's "Current price" $58,152, both on target $58,648.40,
// 20 s left. The app settles on the AVERAGE of the last 60 s, and in the final minute that number trails a fast move.
// So in the last 60 s we show the running average too (Coinbase moved onto BRTI), and draw it on the chart as a line.
function settleAvg(t, basis) {
  const endMs = winEnd() * 1000, from = endMs - MODEL_DEFAULTS.avgSec * 1000;
  if (t <= from + 1000 || t > endMs + 2000) return null;
  const v = twap(LIVE.cb, from, Math.min(t, endMs));
  return fin(v) ? v + basis : null;
}
function paintSettleAvg(t, basis, tg) {
  const a = settleAvg(t, basis);
  if (fin(a)) {
    $('px-dist').textContent += ` · settles on the 60 s average: ${usd(a, 2)} so far (${a >= tg ? 'above' : 'below'} target)`;
    const y = Math.round((a - basis + (LIVE.basis ?? 0)) * 100) / 100; // the chart is at Chainlink level
    if (!W.avgLine) W.avgLine = sPrice.createPriceLine({ price: y, color: '#c08cff', lineWidth: 1, lineStyle: LineStyle.Dashed, axisLabelVisible: true, title: '60 s avg' });
    else if (W.avgLine.options().price !== y) W.avgLine.applyOptions({ price: y }); // redraw only when it moves a cent
  } else if (W.avgLine) { try { sPrice.removePriceLine(W.avgLine); } catch {} W.avgLine = null; }
}
function paintBigPrice(c, t) {
  paintKalshi();
  // the big price follows the live line (Coinbase at Chainlink level, ~0.1 s old) and falls back to Chainlink (~1.5 s old)
  const lp = LIVE.pts[LIVE.pts.length - 1], live = lp && LIVE.at && t - LIVE.at < 3000 ? lp.value : null;
  const p = live ?? c.price, K = W.tracker?.strike;
  if (c.src === 'app') {
    // in the app's terms: Coinbase moved onto BRTI, against the app's own target (what his phone shows)
    const tg = W.us.target, d = c.m.dist;
    $('px-big').textContent = usd(tg + d, 2);
    $('px-big').className = d >= 0 ? 'up' : 'down';
    $('px-dist').textContent = `${d >= 0 ? '▲ +' : '▼ −'}$${Math.abs(d).toFixed(2)} vs app target ${usd(tg, 2)}${c.m.measured ? '' : ' (Coinbase, gap not measured)'}`;
    paintSettleAvg(t, c.m.basis || 0, tg);
  } else if (fin(p)) {
    const bs = usBasis() ?? 0;
    $('px-big').textContent = usd(p + bs, 2);
    $('px-big').className = fin(K) ? (p >= K ? 'up' : 'down') : '';
    $('px-dist').textContent = fin(K) ? `${p >= K ? '▲ +' : '▼ −'}$${Math.abs(p - K).toFixed(2)} vs ${bs ? `app target ${usd(K + bs, 2)}` : `strike ${usd(K, 2)}`}${strikeOk() ? '' : ' (estimate)'}` : 'strike —';
  }
  // the owner: "tell me which one you think is more probably to win" - the model's fair chance, edge or not
  const pat = patternNow(), pu = pat.adj ?? c.m?.pUp;
  W.fairUp = fin(pu) ? pu : null; // the Buy button's fair chance (c.m is null until a strike is trusted)
  paintPattern(pat, c.m?.pUp);
  paintForecast(fin(pu) ? pu : null);
  if (!c.m) { $('px-win').textContent = !W.us?.target ? 'waiting for the app target' : sig5 == null ? 'loading volatility' : 'waiting for Coinbase'; $('px-win').className = ''; }
  else if (fin(pu)) {
    const up = pu >= 0.5, pct = Math.round((up ? pu : 1 - pu) * 100);
    $('px-win').textContent = `Likely ${up ? 'UP' : 'DOWN'} ${Math.min(pct, 99)}%`;
    $('px-win').className = pct < 55 ? '' : up ? 'up' : 'down';
  } else { $('px-win').textContent = 'Likely —'; $('px-win').className = ''; }
  if (cbLast) {
    const d = fin(p) ? cbLast.price - p : null, lag = (cbLast.recv - cbLast.ts) / 1000, age = (t - cbLast.recv) / 1000;
    $('px-cb').textContent = `Coinbase ${usd(cbLast.price, 2)}`;
    $('px-lag').textContent = `${fin(d) ? `${d >= 0 ? '+' : '−'}$${Math.abs(d).toFixed(0)} vs CL · ` : ''}${age > 5 ? `${age.toFixed(0)} s old` : `${Math.max(0, lag).toFixed(1)} s delay`}`;
  }
}

function paintLatency(t) {
  const lvl = (s, open) => (!open || s == null ? 'bad' : s > 10 ? 'bad' : s > 3 ? 'warn' : 'ok');
  const clAge = cl.lastRecv ? (t - cl.lastRecv) / 1000 : null;
  const clLag = cl.lagMs != null ? cl.lagMs / 1000 : null;
  const clS = clAge == null ? null : Math.max(clAge, clLag ?? 0);
  const pmS = W.polyRecv ? (t - W.polyRecv) / 1000 : null;
  const f = (v) => (v == null ? '—' : v < 10 ? `${v.toFixed(1)} s` : `${v.toFixed(0)} s`);
  const clk = Math.abs(CLOCK.offset) >= 1000 ? ` · phone clock ${CLOCK.offset > 0 ? 'slow' : 'fast'} ${Math.abs(CLOCK.offset / 1000).toFixed(0)} s, fixed` : '';
  $('lat').innerHTML = cl.usingFallback ? `<i class="warn"></i>${REF.src && now() - REF.at < 5000 ? REF.src : 'CB'} price (Chainlink off)<i class="${lvl(pmS != null && pmS > 3 ? (pmS > 30 ? 11 : 4) : pmS, polyState === 'open')}"></i>PM ${f(pmS)}${clk}` : `<i class="${lvl(clS, clState === 'open')}"></i>CL ${f(clLag != null && clAge < 3 ? clLag : clS)}<i class="${lvl(pmS != null && pmS > 3 ? (pmS > 30 ? 11 : 4) : pmS, polyState === 'open')}"></i>PM ${f(pmS)}${clk}`;
}

function paintOddsCards(c) {
  const e = sideEdges(c);
  for (const [side, k] of [['Up', 'up'], ['Down', 'down']]) {
    const b = W.books[side], x = e[side], cheap = fin(x.edge) && x.edge >= cfg.gapPts;
    const px = b.displayed ?? (side === 'Down' && fin(c.polyUp) ? 1 - c.polyUp : null);
    $(`oc-${k}-px`).textContent = fin(px) ? cents(px) : '—';
    $(`oc-${k}-ba`).textContent = `bid ${cents(b.bestBid)} · ask ${cents(b.bestAsk)}`;
    $(`oc-${k}-fair`).textContent = `fair ${fin(x.fair) ? pc(x.fair) : '—'}`;
    $(`oc-${k}-edge`).textContent = fin(x.edge) ? `${sgn(x.edge, 0)} pts edge${cheap ? ' · looks cheap' : ''}` : '';
    $(`oc-${k}`).className = `ocard ${k}${cheap ? ' cheap' : ''}`;
  }
}

function paintSides(c) {
  const e = sideEdges(c);
  for (const [side, k] of [['Up', 'up'], ['Down', 'dn']]) {
    const x = e[side], cheap = fin(x.edge) && x.edge >= cfg.gapPts;
    $(`${k}-ask`).textContent = fin(x.ask) ? cents(x.ask) : x.src === 'stale' && fin(x.staleWeb) ? cents(x.staleWeb) : '—';
    // the big number is the app's ask (what the owner pays); polymarket.com's sits beside it as "web"
    const lbl = x.src === 'app' ? (fin(x.ask) ? 'app ask' : 'app: no ask') : x.src === 'web' ? 'web ask (app unavailable)' : 'no live price';
    $(`${k}-fair`).textContent = `${lbl} · fair ${fin(x.fair) ? pc(x.fair) : '—'}${x.src === 'app' && fin(x.web) ? ` · web ${cents(x.web)}` : ''}`;
    $(`${k}-edge`).textContent = fin(x.edge) ? `${sgn(x.edge, 0)} edge` : '';
    $(`side-${side === 'Up' ? 'up' : 'down'}`).className = `side ${side === 'Up' ? 'up' : 'down'}${cheap ? ' cheap' : ''}${fin(x.ask) ? '' : ' stale'}`;
  }
  const wm = $('whale-meter'); if (wm) { const r = whales.read(now()); const wt = walletText(walletSt, W.start); wm.textContent = meterText(r) + (wt ? `\n${wt}` : ''); wm.className = `whale-meter${r.lean ? ` lean-${r.lean.toLowerCase()}` : ''}`; }
}

// ---------------- "I'm in": the owner's own position, typed in ----------------
// the owner, 2026-11-18: "tell me when to sell or buy". His app (Polymarket US) has no public account feed,
// so he taps the side he bought and his price; the banner then tracks that position until the close.
// The sell price is the app's own bid when we have it, else polymarket.com's.
let mine = null, mineSide = null;
function sellBid(side) {
  const u = W.us;
  if (u?.bookAt != null && now() - u.bookAt < 10000) { const b = side === 'Up' ? u.bid : fin(u.ask) ? 1 - u.ask : null; if (fin(b)) return { bid: b, src: 'app' }; }
  const b = W.books[side].bestBid; return fin(b) ? { bid: b, src: 'poly' } : null;
}
// HOLD / SELL for a position: sell when the bid pays 5+ points over fair (take the gift), or when fair
// falls to 30% or less (the paper trader's stop level); otherwise hold.
export function mineAdvice({ side, entry }, fairP, bid) {
  if (!fin(fairP)) return { k: `hold-${side.toLowerCase()}`, txt: `HOLD ${side.toUpperCase()}`, why: 'waiting for the model' };
  const fairS = side === 'Up' ? fairP : 1 - fairP;
  if (fin(bid) && (bid - fairS) * 100 >= cfg.gapPts) return { k: 'sell', txt: `SELL ${side.toUpperCase()}`, why: `bid ${cents(bid)} is ${((bid - fairS) * 100).toFixed(0)} pts over fair ${pc(fairS)}: take the profit` };
  if (fairS <= 0.30) return { k: 'sell', txt: `SELL ${side.toUpperCase()}`, why: `fair fell to ${pc(fairS)}: stop` };
  return { k: `hold-${side.toLowerCase()}`, txt: `HOLD ${side.toUpperCase()}`, why: `fair ${pc(fairS)}${fin(bid) ? ` · bid ${cents(bid)}` : ''}` };
}
function setMine(side) {
  const px = parseFloat($('mine-px').value);
  if (side) mineSide = side;
  for (const [id, sd] of [['mine-up', 'Up'], ['mine-dn', 'Down']]) $(id).classList.toggle('on', mineSide === sd);
  if (mineSide && px > 0 && px < 100) { mine = { side: mineSide, entry: px / 100, start: W.start, manual: true }; $('mine-form').hidden = true; $('mine-btn').textContent = 'Out'; queue(); }
}
$('mine-btn').addEventListener('click', () => {
  if (mine) { mine = null; mineSide = null; $('mine-btn').textContent = "I'm in"; $('mine-info').textContent = ''; queue(); return; }
  $('mine-form').hidden = !$('mine-form').hidden; if (!$('mine-form').hidden) $('mine-px').focus();
});
$('mine-up').addEventListener('click', () => setMine('Up'));
$('mine-dn').addEventListener('click', () => setMine('Down'));
$('mine-px').addEventListener('change', () => setMine());
$('mine-px').addEventListener('keydown', (e) => { if (e.key === 'Enter') setMine(); });
$('mine-cancel').addEventListener('click', () => { $('mine-form').hidden = true; });
// ---------------- the owner's Polymarket US account (read-only, the key stays on the server) ----------------
const acct = { configured: false, positions: null, balance: null, err: null, at: 0 };
const deskPost = (method, body) => fetch('/api/me/key', { method, headers: { 'Content-Type': 'application/json', 'X-Desk': '1' }, body: body ? JSON.stringify(body) : undefined });
async function acctStatus() {
  try { acct.configured = !!(await (await fetch('/api/me/status', { cache: 'no-store' })).json()).configured; } catch { acct.configured = false; }
  $('acctbtn').classList.toggle('on', acct.configured);
  $('acct-state').textContent = acct.configured ? 'Connected. Your positions show on the page and the banner advises on them.' : 'Not connected.';
  $('acct-forget').hidden = !acct.configured;
  // once a key is saved, hide the key form so its Save button can't be mistaken for the settings' one
  $('acct-form').hidden = acct.configured && !acct.replacing;
  $('acct-replace').hidden = !acct.configured || !!acct.replacing;
}
$('acct-replace').addEventListener('click', () => { acct.replacing = true; acctStatus(); });
async function acctPoll() {
  if (!acct.configured || document.hidden) return;
  try {
    const r = await fetch('/api/me/positions', { cache: 'no-store' });
    if (r.ok) { acct.positions = (await r.json()).positions || {}; acct.err = null; acct.at = now(); } else acct.err = `positions ${r.status}`;
  } catch (e) { acct.err = 'positions unreachable'; }
  queue();
}
// One position, in Up/Down terms. netPosition > 0 = holding Yes (Up), < 0 = holding No (Down).
export function usPosition(positions, slug) {
  const p = positions?.[slug]; if (!p) return null;
  const num = (x) => { const v = parseFloat(x?.value ?? x); return Number.isFinite(v) ? v : null; };
  const net = num(p.netPositionDecimal) ?? num(p.netPosition), cost = num(p.cost);
  if (!fin(net) || Math.abs(net) < 1e-9) return null;
  return { side: net > 0 ? 'Up' : 'Down', qty: Math.abs(net), entry: fin(cost) && cost !== 0 ? Math.abs(cost) / Math.abs(net) : null };
}
$('acctbtn').addEventListener('click', () => { $('acct').hidden = false; acctStatus(); });
$('acct-close').addEventListener('click', () => { $('acct').hidden = true; });
$('acct-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const keyId = $('acct-id').value.trim(), secret = $('acct-secret').value.trim();
  $('acct-msg').className = ''; $('acct-msg').textContent = 'Saving…';
  try {
    const r = await deskPost('POST', { keyId, secret }), j = await r.json();
    $('acct-secret').value = ''; $('acct-id').value = '';
    if (!r.ok) { $('acct-msg').className = 'bad'; $('acct-msg').textContent = `Not saved: ${j.error || `error ${r.status}`}`; return; }
    $('acct-msg').className = j.check === 200 ? 'ok' : 'bad';
    $('acct-msg').textContent = j.check === 200 ? 'Saved and working.' : `Saved, but Polymarket answered ${j.check}. Check the key, or remove it and paste again.`;
    if (r.ok) acct.replacing = false;
    await acctStatus(); acctPoll();
  } catch { $('acct-msg').className = 'bad'; $('acct-msg').textContent = 'Could not reach the server.'; }
});
$('acct-forget').addEventListener('click', async () => { await deskPost('DELETE'); acct.positions = null; await acctStatus(); queue(); });
acctStatus().then(acctPoll);
// the owner's Chainlink Data Streams username for the server's PolyBolt relay (pbstream.py). Goes to the server once, never back.
async function clKeyStatus() {
  try {
    const j = await (await fetch('/api/refprice?status', { cache: 'no-store' })).json();
    $('cl-state').textContent = j.chainlink_key ? (j.source === 'chainlink' ? 'Saved. The price line is Chainlink.' : `Saved. Server feed: ${j.state}${j.source ? `, drawing ${j.source}` : ''}.`)
      : `No key saved. ${j.login ? `Server feed: ${j.state}${j.source ? `, drawing ${j.source}` : ''}.` : 'The price line is drawn from Coinbase.'}`;
  } catch { $('cl-state').textContent = 'Could not reach the server.'; }
}
$('acctbtn').addEventListener('click', clKeyStatus);
$('cl-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const key = $('cl-key').value.trim();
  $('cl-msg').className = ''; $('cl-msg').textContent = 'Saving…';
  try {
    const r = await fetch('/api/me/chainlink', { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Desk': '1' }, body: JSON.stringify({ key }) }), j = await r.json();
    $('cl-key').value = '';
    $('cl-msg').className = r.ok ? 'ok' : 'bad';
    $('cl-msg').textContent = r.ok ? 'Saved. The server reconnects with it now.' : `Not saved: ${j.error || `error ${r.status}`}`;
    setTimeout(clKeyStatus, 3000);
  } catch { $('cl-msg').className = 'bad'; $('cl-msg').textContent = 'Could not reach the server.'; }
});
setInterval(acctPoll, 3000);

// ---------------- Buy / Sell buttons (trade.py on the server) ----------------
// the owner, 2026-11-19: "a button where when i press it gets the best price ... then a sell button where i can
// push to sell a portion or all of it". Every tap asks the server for a QUOTE (it reads the book fresh from
// Polymarket US and walks it), shows it, and only Confirm sends an order. The server checks every gate again.
const trs = { settings: null, quote: null, quoteAt: 0, busy: false, bal: null };
// the trade journal and the daily loss limit (journal.py on the server): today's realized P&L per book, and the lock
const jt = { today: null, at: 0 };
async function jtPoll() {
  try { const r = await fetch('/api/journal/today', { cache: 'no-store' }); if (r.ok) { jt.today = await r.json(); jt.at = now(); } } catch {}
  paintLock(); paintMg();
}
function paintLock() {
  const t = jt.today, el = $('tr-lock'); if (!el) return;
  const paperMg = mg.on && !mg.real, book = paperMg ? 'paper' : 'real', b = t?.[book];
  $('budget-reset').hidden = !t || !b || !(t.limit > 0);
  if (!t || !b) { el.hidden = true; return; }
  const lim = t.limit > 0 ? ` of your ${usd(t.limit, 0)} limit` : '';
  const pnl = `${b.pnl >= 0 ? '+' : '−'}${usd(Math.abs(b.pnl), 2)}`;
  el.hidden = false;
  if (b.locked) {
    const at = new Date(t.resets_at * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
    el.className = 'tr-lock on';
    el.textContent = book === 'real' ? `🔒 Daily loss limit hit: real bets ${pnl} today${lim}. The bots are locked until midnight Chicago (${at} here); your own taps still trade.` : `🔒 Daily loss limit hit: ${book} bets ${pnl} today${lim}. Buy is locked until midnight Chicago (${at} here). Sell still works.`;
  } else {
    el.className = 'tr-lock';
    el.textContent = `Today (${book}): ${pnl}${t.limit > 0 ? ` · locks at −${usd(t.limit, 0)}` : ' · no daily loss limit (🔑 to set one)'}`;
  }
  if (t.budget_reset_at && fin(b.day_pnl) && Math.abs(b.day_pnl - b.pnl) > 0.005) {
    const at = new Date(t.budget_reset_at * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
    el.textContent += ` · since reset at ${at} (whole day ${b.day_pnl >= 0 ? '+' : '−'}${usd(Math.abs(b.day_pnl), 2)})`;
  }
}
// Reset budget (the owner, 2026-11-24: "i need a budget reset button"): two taps, so a stray tap cannot reset it.
let budgetArm = 0;
$('budget-reset').addEventListener('click', async () => {
  const btn = $('budget-reset');
  if (now() - budgetArm > 4000) { budgetArm = now(); btn.textContent = 'Tap again to reset'; setTimeout(() => { if (now() - budgetArm >= 4000) btn.textContent = 'Reset budget'; }, 4100); return; }
  budgetArm = 0; btn.textContent = 'Reset budget';
  try { jt.today = await deskJson('/api/journal/budget-reset', {}); jt.at = now(); paintLock(); paintMg(); say('ok', 'Daily loss budget reset: it counts from $0 again, starting now.'); }
  catch (e) { say('bad', `Budget not reset: ${e.message}`); }
});
setInterval(() => { if (!document.hidden) jtPoll(); }, 15000);
// martingale state (see the Martingale section below); declared here because paintTrade reads it
const MG_KEY = `polychart.mg.v1.${coin}.${IV}`;
let mg = mgNew();
try { mg = mgSanitize(JSON.parse(localStorage.getItem(MG_KEY) || 'null')); } catch {}
const fol = { on: false, spent: 0, sold: 0, got: 0, n: 0 }; // the hold-to-follow loop (FOLLOW, below); paintTrade reads it
const mgOurs = new Map(); // window start -> our Chainlink winner, the fallback result
// the owner, 2026-11-20: "keep note on what I do ... in order to improve and automate this". Every order carries a snapshot of
// what the page showed at the tap; the server journals it beside the fill (journal.py CTX_KEYS).
function tapCtx(side) {
  const ctx = {};
  try {
    const c = current(), t = c.t || now(), up = (x) => (fin(x) ? +x.toFixed(4) : null);
    const ago = (arr, sec) => { const last = arr[arr.length - 1]; if (!last) return null; const old = arr.find((p) => p.time >= last.time - sec); return old && old !== last ? +((last.value - old.value)).toFixed(2) : null; };
    const lp = LIVE.pts[LIVE.pts.length - 1];
    ctx.secs_left = +(((winEnd() * 1000) - t) / 1000).toFixed(1);
    ctx.btc = fin(c.price) ? +c.price.toFixed(2) : null;
    ctx.btc_live = lp && fin(lp.value) ? +lp.value.toFixed(2) : null;
    ctx.strike = fin(W.tracker?.strike) ? +W.tracker.strike.toFixed(2) : null;
    ctx.target = fin(W.us?.target) ? +W.us.target.toFixed(2) : null;
    ctx.dist = fin(c.m?.dist) ? +c.m.dist.toFixed(2) : (fin(ctx.btc) && fin(ctx.strike) ? +(ctx.btc - ctx.strike).toFixed(2) : null);
    ctx.model_up = up(c.m?.pUp);
    ctx.poly_up = up(c.polyUp);
    ctx.us_bid = up(W.us?.bid); ctx.us_ask = up(W.us?.ask);
    ctx.mom10 = ago(perSec.poly, 10); ctx.mom30 = ago(perSec.poly, 30); // Up price change in points over the last 10 / 30 s
    ctx.model_mom30 = ago(perSec.model, 30);
    ctx.side = side;
  } catch {}
  return ctx;
}
const deskJson = async (path, body) => {
  if (path === '/api/me/order' && body && !body.ctx) body = { ...body, ctx: tapCtx(body.side) };
  const r = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Desk': '1' }, body: JSON.stringify(body) });
  let j = {}; try { j = await r.json(); } catch {}
  if (!r.ok) throw new Error(j.error || `error ${r.status}`);
  return j;
};
async function tradeSettings() {
  try { trs.settings = await (await fetch('/api/me/trade-settings', { cache: 'no-store' })).json(); } catch { trs.settings = null; }
  const s = trs.settings; if (!s) return;
  mgFromServer(s);
  $('ts-live').checked = !!s.live; $('ts-onetap').checked = oneTap(); $('ts-max').value = s.max_usd; $('ts-edge').value = s.min_edge; $('ts-floor').value = s.sell_floor; $('ts-loss').value = s.daily_loss ?? 0; $('ts-slip').value = s.slip ?? 3;
  queue();
}
async function balancePoll() {
  if (!acct.configured || document.hidden) return;
  try { const r = await fetch('/api/me/balance', { cache: 'no-store' }); if (r.ok) { const b = (await r.json()).balances?.[0]; trs.bal = b ? parseFloat(b.buyingPower ?? b.currentBalance) : null; } } catch {}
}
// the owner, 2026-11-20: "settings dont get saved" - he edited them and tapped Save key (the big button above),
// which never touches them. Now every change saves at once; the button stays as a second way.
async function saveTradeSettings() {
  $('ts-msg').textContent = 'Saving…';
  try {
    trs.settings = await deskJson('/api/me/trade-settings', { live: $('ts-live').checked, max_usd: +$('ts-max').value, min_edge: +$('ts-edge').value, sell_floor: +$('ts-floor').value, daily_loss: +$('ts-loss').value || 0, slip: +$('ts-slip').value || 0 });
    jtPoll();
    $('ts-msg').textContent = `Saved. Live trading is ${trs.settings.live ? 'ON' : 'off'}${oneTap() ? ', one tap (no confirm)' : ''}.`; queue();
  } catch (e) { $('ts-msg').textContent = `Not saved: ${e.message}`; }
}
$('ts-save').addEventListener('click', saveTradeSettings);
// One tap lives on this phone (localStorage): it changes only whether the page asks before sending, and
// every server gate (live switch, max per order, edge cap, daily loss limit) still applies to each order.
const ONE_TAP_KEY = 'polychart.trade.onetap';
// ON unless turned off (the owner, 2026-11-20: "i dont want ... the second pop up")
// the owner, 2026-11-20, three times: "i dont want a second window". No pop-up on any path; the confirm sheet is gone.
function oneTap() { return true; }
// One place for every trade message: the line under the buttons, and the sheet when it is open.
function say(cls, text) {
  $('cf-msg').className = cls; $('cf-msg').textContent = text;
  const el = $('tr-msg'); el.className = `tr-msg ${cls}`; el.textContent = text; el.hidden = !text;
  clearTimeout(say.t); if (text && cls !== '') say.t = setTimeout(() => { el.hidden = true; }, 20000);
}
$('ts-onetap').addEventListener('change', () => { try { localStorage.setItem(ONE_TAP_KEY, $('ts-onetap').checked ? '1' : '0'); } catch {} saveTradeSettings(); });
for (const id of ['ts-live', 'ts-max', 'ts-edge', 'ts-floor', 'ts-loss', 'ts-slip']) $(id).addEventListener('change', saveTradeSettings);
// ---------------- the bet-sizing advisor (js/advisor.js, js/advisorpanel.js) ----------------
// the owner, 2026-11-20: size each bet from the model, the strike, the window's P&L and the $100 day. Advice + a paper book always;
// real orders only with trading LIVE and "Advisor auto" ON (trade.py re-checks every gate).
let advAt = 0, advPollAt = 0;
function paintAdvisor(t) {
  if (!$('adv') || t - advAt < 1000) return;
  advAt = t;
  const u = W.us, slug = u?.slug || null;
  if (t - advPollAt > 5000) { advPollAt = t; advisorPoll(slug); }
  const last = LIVE.cb[LIVE.cb.length - 1], b = W.basis?.start === W.start ? W.basis.v || 0 : 0;
  const fresh = u?.bookAt != null && t - u.bookAt < 10000;
  const nowSec = Math.floor(t / 1000), p60 = priceAt(LIVE.cb, t - 60000);
  const minutes = cbCandles.filter((r) => r[0] >= W.start && r[0] + 60 <= nowSec).sort((x, y) => x[0] - y[0]).map((r) => ({ low: +r[1] + b, high: +r[2] + b, close: +r[4] + b }));
  const advIn = {
    iv: coin === 'btc' ? IV : `${coin}-${IV}`, t: (t - W.start * 1000) / 1000,
    price: last && t - last.ts < 5000 ? last.price + b : null, strike: u?.target, sig5Bps: sig5,
    price60: p60 && t - p60.ts < 70000 ? p60.price + b : null, minutes, closes30: coinbaseCloses(cbCandles, Math.floor(t / 60000) * 60, 31).map((x) => x + b),
    askUp: fresh ? u.ask : null, bidUp: fresh ? u.bid : null, askDown: fresh && fin(u.bid) ? 1 - u.bid : null, bidDown: fresh && fin(u.ask) ? 1 - u.ask : null,
    position: accountPos(), bank: fin(trs.bal) ? trs.bal : 0,
  };
  const advice = advisorTick(advIn, { slug, start: W.start, settings: trs.settings, keyed: acct.configured, deskJson });
  mgAutoTick(advIn, t);
  paintRecovery(advIn, advice, slug, t);
}
// ---------------- same-window recovery (js/recovery.js): advice beside the buttons, nothing is sent ----------------
function paintRecovery(inp, advice, slug, t) {
  if (!$('rcv')) return;
  const pos = acct.configured && slug ? acct.positions?.[slug] ?? null : null;
  const pending = trs.busy && !trs.quote?.paper && trs.quote?.action === 'BUY' ? (trs.quote.plan?.usd ?? trs.quote.usd ?? 0) : 0; // an order in flight counts against the limits
  const v = recoveryView({ pos, askUp: inp.askUp, askDown: inp.askDown, slip: (trs.settings?.slip ?? 3) / 100, advice,
    maxOrder: trs.settings?.max_usd, balance: fin(trs.bal) ? trs.bal : null, pending, secondsLeft: Math.max(0, Math.round(winEnd() - t / 1000)) });
  const money = (x) => (fin(x) ? `${x >= 0 ? '+' : '−'}${usd(Math.abs(x), 2)}` : '—');
  const set = (id, txt, cls = '') => { const e = $(id); if (e) { e.textContent = txt; e.className = `av ${cls}`; } };
  const tone = (x) => (fin(x) ? (x > 0 ? 'up' : x < 0 ? 'down' : '') : '');
  if (!acct.configured) set('rcv-pnl', 'no key: 🔑');
  else if (v.book.side) set('rcv-pnl', `${money(v.realized)} realized · if Up ${money(v.ifUp)} · if Down ${money(v.ifDown)}`, tone(Math.min(v.ifUp, v.ifDown)));
  else set('rcv-pnl', money(v.realized), tone(v.realized));
  set('rcv-loss', usd(v.realizedLoss, 2), v.realizedLoss > 0 ? 'down' : '');
  set('rcv-target', `+${usd(v.target, 2)}`);
  set('rcv-need', v.up.need === v.down.need ? usd(v.up.need, 2) : `Up ${usd(v.up.need, 2)} · Down ${usd(v.down.need, 2)}`);
  set('rcv-pxup', cents(inp.askUp)); set('rcv-pxdn', cents(inp.askDown));
  const stake = (r) => (r.stake === 0 ? 'covered' : fin(r.stake) ? `${usd(r.stake, 2)} at ${cents(r.px)}` : '—');
  set('rcv-up', stake(v.up)); set('rcv-dn', stake(v.down));
  set('rcv-mside', v.model.side ? v.model.side.toUpperCase() : 'WAIT', v.model.side === 'Up' ? 'up' : v.model.side === 'Down' ? 'down' : '');
  set('rcv-mbet', v.model.side ? usd(v.model.stake, 2) : '$0');
  set('rcv-max', fin(v.maxBet) ? usd(v.maxBet, 2) : '—');
  set('rcv-budget', fin(v.budget) ? `${usd(v.budget, 2)} / ${usd(v.dailyBudget, 0)}` : '—');
  set('rcv-left', fin(v.secondsLeft) ? `${v.secondsLeft} s` : '—');
  const st = $('rcv-status'); st.textContent = v.status; st.className = `adv-mode ${v.status === 'AVAILABLE' ? 'on' : ''}`;
  $('rcv-why').textContent = `${v.why}.${v.model.side && fin(v.model.stake) && v.model.side && fin(v[v.model.side === 'Up' ? 'up' : 'down'].stake) && v[v.model.side === 'Up' ? 'up' : 'down'].stake > v.model.stake ? ` The model backs ${usd(v.model.stake, 2)}; the recovery stake is more than the evidence supports.` : ''}`;
}
$('adv-auto')?.addEventListener('change', async (e) => {
  try { trs.settings = await deskJson('/api/me/trade-settings', { advisor_auto: e.target.checked }); } catch (err) { e.target.checked = !!trs.settings?.advisor_auto; say('bad', `Advisor switch not saved: ${err.message}`); }
  queue();
});
function accountPos() { return acct.configured && W.us?.slug ? usPosition(acct.positions, W.us.slug) : null; }
function paintTrade() {
  const s = trs.settings, ok = acct.configured && !!W.us?.slug, live = !!s?.live;
  $('tr-live').textContent = !acct.configured ? 'no key: 🔑' : live ? 'LIVE' : 'trading OFF';
  $('tr-live').className = `tr-live ${live && acct.configured ? 'on' : 'off'}`;
  const f = W.fairUp, u = W.us, fresh = u?.bookAt != null && now() - u.bookAt < 10000;
  const askUp = fresh ? u.ask : null, askDn = fresh && fin(u.bid) ? 1 - u.bid : null;
  const minE = (s?.min_edge ?? 1) / 100;
  for (const [id, side, ask, fair] of [['tr-buy-up', 'Up', askUp, f], ['tr-buy-dn', 'Down', askDn, fin(f) ? 1 - f : null]]) {
    const e = fin(ask) && fin(fair) ? fair - ask : null;
    $(id).textContent = `BUY ${side.toUpperCase()}${fin(ask) ? ` ${cents(ask)}` : ''}${fin(e) ? ` · ${e >= 0 ? '+' : '−'}${Math.abs(e * 100).toFixed(0)}` : ''}`;
    const paperMg = mg.on && !mg.real; // a paper martingale bet needs no key and no model, only a price
    const locked = paperMg ? jt.today?.paper?.locked : false; // real taps are the owner's own: no daily loss lock (trade.is_hand, 2026-12-08)
    $(id).disabled = locked || (paperMg ? !mgAsk(side) : !ok || !fin(fair) || !fin(ask)); // no live app ask: no buy
    $(id).classList.toggle('locked', !!locked);
    $(id).classList.toggle('edge', fin(e) && e >= minE);
  }
  for (const [id, side, ask] of [['tr-mkt-up', 'Up', askUp], ['tr-mkt-dn', 'Down', askDn]]) {
    $(id).textContent = `BUY ${side.toUpperCase()} MKT${fin(ask) ? ` ${cents(ask)}` : ''}`;
    // the owner, 2026-11-20: "i want martingale to be used in market". With Martingale ON the MKT buttons buy the
    // martingale step's stake at market (paper or real, per the Real money tick); the same caps apply.
    const paperMg = mg.on && !mg.real, locked = paperMg ? jt.today?.paper?.locked : false; // real taps: no lock (2026-12-08)
    $(id).disabled = locked || (paperMg ? !mgAsk(side) : !ok);
    $(id).classList.toggle('locked', !!locked);
  }
  const p = accountPos();
  for (const b of document.querySelectorAll('.tr-s')) b.disabled = !ok || !p;
  paintLock();
  if (!acct.configured) { $('tr-pos').textContent = 'Connect your Polymarket US key (🔑) to trade from here.'; return; }
  if (!W.us?.slug) { $('tr-pos').textContent = 'finding this window on Polymarket US…'; return; }
  const bal = fin(trs.bal) ? ` · cash ${usd(trs.bal, 2)}` : '';
  if (!p) { $('tr-pos').textContent = `No position this window${bal}${fin(f) ? '' : ` · Buy waits for the model (${!W.us?.target ? 'app target not loaded' : sig5 == null ? 'volatility loading' : 'Coinbase quiet'})`}`; return; }
  const bid = p.side === 'Up' ? (fresh ? u.bid : null) : (fresh && fin(u.ask) ? 1 - u.ask : null);
  const cost = fin(p.entry) ? p.entry * p.qty : null, worth = fin(bid) ? bid * p.qty : null;
  $('tr-pos').textContent = `You hold ${p.qty.toFixed(2)} ${p.side.toUpperCase()} · cost ${usd(cost, 2)}${fin(p.entry) ? ` (avg ${cents(p.entry)})` : ''}${fin(worth) ? ` · worth ${usd(worth, 2)} at bid ${cents(bid)}` : ''}${bal}`;
}
const row = (k, v) => `<tr><td>${k}</td><td>${v}</td></tr>`;
function showQuote(q) {
  const p = q.plan, buy = q.action === 'BUY', side = q.side.toUpperCase(), live = q.live;
  $('cf-title').textContent = `${buy ? 'Buy' : 'Sell'} ${side}${live ? '' : ' (quote only: trading OFF)'}`;
  let h = '';
  if (!p.qty) h = `<p class="big">Nothing to ${buy ? 'buy' : 'sell'}</p><p>${p.why_none || ''}</p>`;
  else {
    h += `<p class="big">${buy ? 'Buy' : 'Sell'} ${p.qty.toFixed(2)} ${side} for ${usd(p.usd, 2)}</p><table>`;
    h += row('Average price', `${cents(p.avg)} a share`);
    h += row('Best price now', cents(p.best));
    h += row('Slippage (avg vs best)', `${(p.slippage * 100).toFixed(1)}¢`);
    h += row('Limit sent (worst price)', `${cents(p.limit)}${fin(p.limit_walk) && p.limit_walk !== p.limit ? ` (book ${cents(p.limit_walk)} + room)` : ''}${buy ? `, cap ${cents(p.cap)}` : `, floor ${cents(p.floor)}`}`);
    h += row('Exchange fee (estimate)', usd(p.fee_est, 2));
    if (buy) {
      h += row("Model's fair chance", `${pc(p.fair)} · edge ${(p.edge * 100).toFixed(1)} pts`);
      h += row('If it wins, you get', `${usd(p.qty, 2)} (profit ${usd(p.qty - p.usd - p.fee_est, 2)})`);
      const pos = q.position && q.position.side === q.side ? q.position : null;
      const tq = (pos?.qty || 0) + p.qty, tc = (pos?.cost || 0) + p.usd;
      h += row('Your total after', `${tq.toFixed(2)} ${side} · cost ${usd(tc, 2)} (avg ${cents(tc / tq)})`);
    } else {
      h += row('You get (before fee)', usd(p.usd, 2));
      if (p.unsold > 0) h += row('Not sold (no bid in range)', p.unsold.toFixed(2));
      const left = (q.position?.qty || 0) - p.qty; h += row('You keep', `${Math.max(0, left).toFixed(2)} ${side}`);
    }
    if (buy && q.mg) h += mgRows(q.mg, p.usd);
    h += '</table>';
    h += `<p class="muted">${p.levels.map((l) => `${l.qty.toFixed(2)} @ ${cents(l.px)}`).join(' · ')}</p>`;
    if (p.feeds_disagree) h += `<p class="warn">${p.feeds_disagree}.</p>`;
    if (p.depth_unknown) h += `<p class="warn">Polymarket US isn't showing its full book right now, only the best price. The order still can't go past ${cents(p.limit)}, but it may fill only part.</p>`;
    if (buy && p.capped_by_max) h += `<p class="warn">Trimmed to your ${usd(q.settings.max_usd, 0)} per-order maximum.</p>`;
    if (p.warn) h += `<p class="warn">${p.warn}</p>`;
  }
  h += `<p class="muted">Price read from Polymarket US just now. It goes out as a limit, immediate-or-cancel: it fills at that price or better, or not at all.</p>`;
  $('cf-body').innerHTML = h;
  $('cf-go').textContent = !live ? 'Trading is OFF (🔑 to turn on)' : `Confirm ${buy ? 'buy' : 'sell'}`;
  $('cf-go').className = `tbtn cf-go ${buy ? (q.side === 'Up' ? 'up' : 'down') : ''}`;
  $('cf-go').disabled = !live || !p.qty;
  $('conf').hidden = false;
}
let lastAsk = null;
async function askQuote(req) {
  lastAsk = req; $('cf-msg').textContent = ''; $('cf-msg').className = '';
  try {
    const body = { ...req, slug: W.us?.slug };
    if (req.action === 'BUY' && !req.mg) delete body.mg;
    if (req.action === 'BUY') body.fair = req.side === 'Up' ? W.fairUp : fin(W.fairUp) ? 1 - W.fairUp : null;
    const { mg: mgx, ...send } = body;
    trs.quote = await deskJson('/api/me/quote', send); trs.quote.mg = mgx || null; trs.quoteAt = now(); trs.nonce = crypto.getRandomValues(new Uint32Array(3)).join('-');
    const q = trs.quote;
    // One tap (default): no pop-up at all. The quote is fresh, so the order goes straight out and the line under
    // the buttons says what happened. With One tap off, the confirm sheet as before.
    if (oneTap() && !q.paper) {
      const what = `${req.action === 'BUY' ? 'Buy' : 'Sell'} ${req.side.toUpperCase()}`;
      if (!q.live) return say('bad', `${what}: live trading is OFF (🔑).`);
      if (!(q.plan?.qty > 0)) return say('bad', `${what}: nothing to ${req.action === 'BUY' ? 'buy' : 'sell'}. ${q.plan?.why_none || ''}`);
      say('', `${what}: sending ${q.plan.qty.toFixed(2)} at up to ${cents(q.plan.limit)}…`);
      return sendOrder();
    }
    showQuote(q);
  } catch (e) {
    if (oneTap()) return say('bad', `Could not get a price: ${e.message}`);
    $('cf-title').textContent = 'Could not get a price'; $('cf-body').innerHTML = `<p>${e.message}</p>`; $('cf-go').disabled = true; $('conf').hidden = false;
  }
}
// MARKET buttons (the owner, 2026-11-20: "can we do best price or market price buy", "no tabs just buttons beside each
// other"): buy at the best offers now / sell into the best bids, with only the price room as a limit. The per-order
// maximum and the daily loss limit still apply. The plain buttons keep the model cap and the sell floor.
// FOLLOW (the owner, 2026-11-20: "follows the best price while i hold it", then "i meant to hold the actual button"). A tap on
// any Buy or Sell button works as before. HOLDING the same button (over half a second) instead keeps sending market-price
// orders at the best price of that moment, a little over a second apart (the server allows one a second), until the
// button's amount is done (the $ box for a buy; the button's $, 25%, 50% or All for a sell), or he lets go. Each order is
// still one immediate-or-cancel limit, best price + the price room, under the per-order maximum and the daily loss
// limit, so nothing rests on the book after he lets go. Fills are journaled as strategy "follow".
const HOLD_MS = 500;
const pause = (ms) => new Promise((r) => setTimeout(r, ms));
async function followStep(f) {
  const buy = !f.sell, pos = accountPos(), side = buy ? f.side : pos?.side;
  let req;
  if (buy) {
    const left = f.want - fol.spent;
    if (!(left >= 0.5)) return 'done';
    req = { side, action: 'BUY', usd: Math.round(left * 100) / 100, market: true, fair: side === 'Up' ? W.fairUp : fin(W.fairUp) ? 1 - W.fairUp : null };
  } else {
    if (!pos || pos.side !== f.side) return fol.sold > 0 ? 'done' : 'nothing to sell';
    if (f.sell.usd != null) { const left = f.sell.usd - fol.got; if (!(left >= 0.5)) return 'done'; req = { side, action: 'SELL', usd: Math.round(left * 100) / 100, market: true }; }
    else { const left = f.shares - fol.sold; if (!(left > 0.01)) return 'done'; req = { side, action: 'SELL', pct: Math.min(100, (100 * left) / pos.qty), market: true }; }
  }
  const q = await deskJson('/api/me/quote', { ...req, slug: W.us?.slug });
  if (!q.live) return 'live trading is OFF (🔑)';
  if (!(q.plan?.qty > 0)) return null; // no price in range this second: keep following
  const fairSide = fin(W.fairUp) ? (side === 'Up' ? W.fairUp : 1 - W.fairUp) : null;
  const r = await deskJson('/api/me/order', { slug: q.slug, side, action: q.action, qty: q.plan.qty, limit: q.plan.limit, nonce: crypto.getRandomValues(new Uint32Array(3)).join('-'),
    strategy: 'follow', model_p: buy && fin(q.plan.fair) ? q.plan.fair : fairSide, price: q.plan.best ?? null });
  if (r.error) return r.error;
  fol.n += 1;
  if (r.filled > 0) { if (buy) fol.spent += r.usd; else { fol.sold += r.filled; fol.got += r.usd; } }
  say('', `Following ${side.toUpperCase()}: ${buy ? `bought ${usd(fol.spent, 2)} of ${usd(f.want, 2)}` : `sold ${fol.sold.toFixed(2)} shares for ${usd(fol.got, 2)}`}${r.filled > 0 ? `, last at ${cents(r.avg)}` : ', price moved, trying again'} (${fol.n} order${fol.n === 1 ? '' : 's'})…`);
  if (!buy && r.filled > 0) await acctPoll();
  return null;
}
async function followStart(btn, f) {
  if (fol.on || trs.busy) return;
  Object.assign(fol, { on: true, spent: 0, sold: 0, got: 0, n: 0 }); btn.classList.add('held'); trs.busy = true;
  say('', `Following ${f.side.toUpperCase()} ${f.sell ? 'sell' : 'buy'} at the best price: keep holding…`);
  let why = null;
  try {
    while (fol.on && !why) {
      const t0 = now();
      try { why = await followStep(f); } catch (e) { why = e.message; }
      if (!why && fol.on) await pause(Math.max(0, 1150 - (now() - t0)));
    }
  } finally {
    const what = f.sell ? `Sold ${fol.sold.toFixed(2)} shares for ${usd(fol.got, 2)}` : `Bought ${usd(fol.spent, 2)}`;
    const end = why === 'done' ? 'done' : why ? `stopped: ${why}` : 'stopped when you let go';
    say(fol.spent > 0 || fol.sold > 0 ? 'ok' : why && why !== 'done' ? 'bad' : '', `Follow ${end}. ${what} in ${fol.n} order${fol.n === 1 ? '' : 's'}.`);
    fol.on = false; btn.classList.remove('held'); trs.busy = false; acctPoll(); balancePoll(); setTimeout(jtPoll, 1500);
  }
}
const followStop = () => { fol.on = false; };
// plan(): what a hold on this button follows, or null for "a hold is just a tap" (martingale on, no position)
function holdToFollow(btn, plan) {
  let timer = null, fired = false;
  // registered before the button's own click handler, so a hold never also fires the tap
  btn.addEventListener('click', (e) => { if (fired) { fired = false; e.stopImmediatePropagation(); e.preventDefault(); } });
  btn.addEventListener('pointerdown', (e) => {
    if (btn.disabled || e.button > 0) return;
    fired = false; clearTimeout(timer);
    try { btn.setPointerCapture(e.pointerId); } catch {}
    timer = setTimeout(() => { const f = plan(); if (!f) return; fired = true; followStart(btn, f); }, HOLD_MS);
  });
  const up = () => { clearTimeout(timer); followStop(); };
  for (const ev of ['pointerup', 'pointercancel', 'lostpointercapture']) btn.addEventListener(ev, up);
  btn.addEventListener('contextmenu', (e) => e.preventDefault());
}
const buyPlan = (side) => () => (mg.on ? null : { side, want: +$('tr-usd').value });
const sellPlan = (how) => () => { const p = accountPos(); if (!p) return null; const s = how(); return { side: p.side, sell: s, shares: s.pct != null ? (p.qty * s.pct) / 100 : null }; };
holdToFollow($('tr-buy-up'), buyPlan('Up')); holdToFollow($('tr-buy-dn'), buyPlan('Down'));
holdToFollow($('tr-mkt-up'), buyPlan('Up')); holdToFollow($('tr-mkt-dn'), buyPlan('Down'));
for (const b of document.querySelectorAll('.tr-s[data-pct]')) holdToFollow(b, sellPlan(() => ({ pct: +b.dataset.pct })));
holdToFollow($('tr-sell-usd'), sellPlan(() => ({ usd: +$('tr-usd').value })));
holdToFollow($('tr-sell-mkt'), sellPlan(() => ({ pct: 100 })));
// PROFIT (the owner, 2026-11-20: "make profit meaning when the button is pushed it sells at the most profitable"). One tap
// arms it for the position held now; a second tap cancels. It never sells at a loss: it waits until the bid pays more
// than the average paid plus the exchange fee plus 1c (break-even + 1c), then rides the price up and sells everything
// when the bid falls 2c below the best bid seen since (or at 99c, or in the last 15 s while still in profit). Each try is
// one immediate-or-cancel sell whose limit is never under break-even (the server's min_price). If the price never gets
// there, nothing is sold and the position is held to the result. It runs on this page: closing the page stops it.
const PF_TRAIL = 0.02, PF_LAST_SEC = 15, FEE_EST = 0.06; // fee: the same estimate as trade.py (0.06 x p x (1 - p) a share)
const pf = { on: false, side: null, be: null, peak: null, busy: false, msg: '', trail: PF_TRAIL, tp: null, until: null, fade: false };
const pfBreakEven = (entry) => Math.ceil((entry + FEE_EST * entry * (1 - entry) + 0.01) * 100 - 1e-9) / 100;
function pfPaint() {
  const b = $('tr-sell-pf'); if (!b) return;
  const p = accountPos();
  b.disabled = !pf.on && !(p && fin(p.entry));
  b.classList.toggle('armed', pf.on);
  b.textContent = pf.on ? `PROFIT ≥${cents(pf.be)}${fin(pf.peak) ? ` · top ${cents(pf.peak)}` : ''} ✕` : 'PROFIT';
}
function pfStop(text, cls = '') { pf.on = false; pf.peak = null; pf.fade = false; if (text) say(cls, text); pfPaint(); }
$('tr-sell-pf').addEventListener('click', () => {
  if (pf.on) return pfStop('Profit sell cancelled. Nothing was sold.');
  const p = accountPos(); if (!p || !fin(p.entry)) return;
  Object.assign(pf, { on: true, side: p.side, be: pfBreakEven(p.entry), peak: null, trail: PF_TRAIL, tp: null, until: null, fade: false });
  say('', `Profit sell armed: ${p.qty.toFixed(2)} ${p.side.toUpperCase()} bought at ${cents(p.entry)}. It sells only at ${cents(pf.be)} or better (paid + fee + 1c), and lets the price run first.`);
  pfPaint();
});
async function pfTick() {
  pfPaint();
  if (!pf.on || pf.busy || fol.on || trs.busy) return;
  const p = accountPos();
  if (!p && pf.fade && now() - pf.armedAt < 15000) return; // the fade's buy has not reached the positions yet
  if (!p || p.side !== pf.side) return pfStop(p ? 'Profit sell stopped: the position changed.' : '');
  const u = W.us, fresh = u?.bookAt != null && now() - u.bookAt < 10000;
  const bid = !fresh ? null : p.side === 'Up' ? u.bid : fin(u.ask) ? 1 - u.ask : null;
  if (!fin(bid)) return;
  const left = winEnd() - now() / 1000;
  if (bid >= pf.be) pf.peak = Math.max(pf.peak ?? 0, bid);
  // a FADE trade (below) also takes its target and, like the backtest, sells at market at its time limit or 10 s before the end
  const forced = pf.fade && (now() >= pf.until || left <= 10);
  const go = forced || (fin(pf.tp) && bid >= pf.tp) || (bid >= pf.be && (bid >= 0.99 || left <= PF_LAST_SEC || (fin(pf.peak) && bid <= pf.peak - pf.trail + 1e-9)));
  if (!go) {
    if (left <= 0) return pfStop(`Profit sell ended with the window: the bid never paid ${cents(pf.be)}. Held to the result.`);
    say('', bid < pf.be ? `Profit sell waiting: bid ${cents(bid)}, sells at ${cents(pf.be)} or better.` : `Profit sell riding: bid ${cents(bid)}, top ${cents(pf.peak)}; sells if it drops to ${cents(pf.peak - pf.trail)}.`);
    return;
  }
  pf.busy = true;
  try {
    const q = await deskJson('/api/me/quote', { side: p.side, action: 'SELL', pct: 100, market: true, ...(forced ? {} : { min_price: pf.be }), slug: W.us?.slug });
    if (!q.live) return pfStop('Profit sell stopped: live trading is OFF (🔑).', 'bad');
    if (!(q.plan?.qty > 0)) return;
    const r = await deskJson('/api/me/order', { slug: q.slug, side: p.side, action: 'SELL', qty: q.plan.qty, limit: q.plan.limit, nonce: crypto.getRandomValues(new Uint32Array(3)).join('-'),
      strategy: pf.fade ? 'peak' : mg.open && !mg.open.paper && mg.open.slug === q.slug && (mg.open.legs?.[p.side] || 0) > 0 ? 'martingale' : 'manual', model_p: fin(W.fairUp) ? (p.side === 'Up' ? W.fairUp : 1 - W.fairUp) : null, price: q.plan.best ?? null });
    if (r.error) return pfStop(`Profit sell stopped: ${r.error}`, 'bad');
    if (r.filled > 0) {
      if (mg.open && !mg.open.paper && mg.open.slug === q.slug) { mgSold(mg, q.slug, r.filled, r.usd - (r.fee || 0), p.side); mgSave(); mgPlacedAt = now(); }
      const gain = r.usd - (r.fee || 0) - r.filled * p.entry;
      say(gain >= 0 ? 'ok' : 'bad', `${pf.fade ? (forced ? 'Fade: time limit, sold' : 'Fade: sold') : 'Profit sell: sold'} ${r.filled.toFixed(2)} ${p.side.toUpperCase()} at ${cents(r.avg)} = ${usd(r.usd, 2)}, about ${gain >= 0 ? '+' : '−'}${usd(Math.abs(gain), 2)} on what you paid.`);
      await acctPoll(); balancePoll(); setTimeout(jtPoll, 1500);
      if (!accountPos()) pfStop();
    }
  } catch (e) { say('bad', `Profit sell: ${e.message}. Still armed.`); }
  finally { pf.busy = false; pfPaint(); }
}
setInterval(pfTick, 1000);
// PEAK (the owner, 2026-11-20: "how can we tell when we hit a peak i want a button and UI that identifies and scrapes it by
// betting against it and sell for profit"). Read once a second from the app's price, like the backtest
// (research/btc5m_peak/peak_ticks.py): in the last 10 s one side ran up at least 15c from its low and has now fallen at
// least 6c from its high, so the turn is confirmed, not guessed. FADE PEAK then buys the OTHER side at market with the
// $ box and sells it the backtest's way: at +8c, or when it drops 4c from its best while in profit, or at market after
// 120 s or 10 s before the end. Fills are journaled as strategy "peak", so the Journal shows its real record.
// MEASURED (2026-11-19 15:20 to 11-20 13:15 UTC, 247 windows, polymarket.com ticks, pay ask / sell bid, fee, 1 s delay):
// the best of 648 train settings LOST on the unseen 40%: -4.2c per $1 on 161 trades (75% of trades won, but the losses are
// bigger), 95% range -$187..+$59; -5.7c at 0.3 s delay, -9.4c at 2 s. Shown beside the button, every time.
const PK = { look: 10, rise: 0.15, back: 0.06, tp: 0.08, trail: 0.04, hold: 120, live: 10 };
// the owner, 2026-11-20: "by peak i mean peak and inverted peak". On Up's price a peak (ran up, turned down) is faded by buying
// DOWN; an inverted peak, a dip (fell, bounced up), is faded by buying UP. The same rule finds both (a dip in Up is a peak
// in Down). Holdout per kind, same settings, 1 s delay: peaks -4.6c per $1 (99 trades, 77% won), dips -5.9c (103, 71%).
const PK_TEST = { all: { n: 161, perDollar: -0.042, win: 75 }, peak: { n: 99, perDollar: -0.046, win: 77 }, dip: { n: 103, perDollar: -0.059, win: 71 }, days: 'Nov 19-20', delay: '1 s' };
const pkRec = (r) => `${r.perDollar < 0 ? 'lost' : 'made'} ${Math.abs(r.perDollar * 100).toFixed(1)}¢ per $1 (${r.n} trades, ${r.win}% won)`;
const pk = { hist: [], sig: null };
function peakTick() {
  const u = W.us, fresh = u?.bookAt != null && now() - u.bookAt < 10000, el = $('tr-peak'), btn = $('tr-fade');
  if (!el || !btn) return;
  const t = now() / 1000, sec = t - W.start;
  if (pk.slug !== u?.slug) { pk.hist = []; pk.sig = null; pk.marked = null; pk.slug = u?.slug; }
  if (fresh && fin(u.bid) && fin(u.ask)) pk.hist.push({ t, up: (u.bid + u.ask) / 2 });
  pk.hist = pk.hist.filter((h) => h.t >= t - PK.look);
  if (IV === '5m' && sec >= 10 && sec <= 260 && pk.hist.length >= 3) {
    for (const [side, other, get] of [['Up', 'Down', (h) => h.up], ['Down', 'Up', (h) => 1 - h.up]]) {
      const m = pk.hist.map(get), hi = Math.max(...m), k = m.indexOf(hi), lo = Math.min(...m.slice(0, k + 1));
      if (k < m.length - 1 && hi - lo >= PK.rise - 1e-9 && hi - m[m.length - 1] >= PK.back - 1e-9) {
        pk.sig = { side, buy: other, lo, hi, now: m[m.length - 1], at: t, hiT: pk.hist[k].t };
        // the owner, 2026-11-20: "I want peak stated on the chart, like on the chart with the candles": one marker per turn,
        // on the candle where Up topped (PEAK) or bottomed (DIP), saved with the chart's history like the other markers
        if (!(pk.marked >= pk.sig.hiT - PK.look)) {
          pk.marked = pk.sig.hiT; const peak = side === 'Up', upAt = peak ? hi : 1 - hi;
          addMarker({ time: Math.floor(pk.sig.hiT), position: peak ? 'aboveBar' : 'belowBar', color: col('--warn'), shape: peak ? 'arrowDown' : 'arrowUp', text: `${peak ? 'PEAK' : 'DIP'} ${cents(upAt)}` });
        }
        break;
      }
    }
  }
  const live = pk.sig && t - pk.sig.at <= PK.live, sg = pk.sig, tail = `${PK_TEST.days}, ${PK_TEST.delay} delay`;
  // always told on Up's price: a Down peak is an Up dip (inverted peak)
  // short on screen (the owner: "a lot of text"); the rule and the backtest sit behind the ⓘ
  const info = `Peak: UP moves ${Math.round(PK.rise * 100)}¢ in ${PK.look} s, then turns back ${Math.round(PK.back * 100)}¢ (a dip is the same, downward). Backtest on unseen windows: peaks ${pkRec(PK_TEST.peak)}; dips ${pkRec(PK_TEST.dip)} (${tail}). Fading loses on average.`;
  const i = `<span class="pk-i" title="${info}" data-info="${info}">ⓘ</span>`;
  el.innerHTML = !live
    ? `<span class="muted">No peak or dip</span>${i}<span class="pk-full muted"${pk.showInfo ? '' : ' hidden'}> ${info}</span>`
    : sg.side === 'Up'
      ? `<b class="pk-hot">⛰ PEAK ${cents(sg.lo)} → ${cents(sg.hi)} → ${cents(sg.now)}</b> <span class="muted">backtest ${(PK_TEST.peak.perDollar * 100).toFixed(1)}¢/$1</span>${i}<span class="pk-full muted"${pk.showInfo ? '' : ' hidden'}> ${info}</span>`
      : `<b class="pk-hot">⛰ DIP ${cents(1 - sg.lo)} → ${cents(1 - sg.hi)} → ${cents(1 - sg.now)}</b> <span class="muted">backtest ${(PK_TEST.dip.perDollar * 100).toFixed(1)}¢/$1</span>${i}<span class="pk-full muted"${pk.showInfo ? '' : ' hidden'}> ${info}</span>`;
  btn.disabled = !live || !acct.configured || pf.on || fol.on || trs.busy || mg.on;
  btn.textContent = live ? `FADE ${pk.sig.side === 'Up' ? 'PEAK' : 'DIP'}: BUY ${pk.sig.buy.toUpperCase()}` : 'FADE PEAK / DIP';
  btn.className = `tbtn small tr-fade ${live ? (pk.sig.buy === 'Up' ? 'up' : 'down') : ''}`;
}
$('tr-fade').addEventListener('click', async () => {
  const sg = pk.sig; if (!sg || now() / 1000 - sg.at > PK.live || trs.busy || pf.on) return;
  trs.busy = true;
  try {
    const side = sg.buy, fair = fin(W.fairUp) ? (side === 'Up' ? W.fairUp : 1 - W.fairUp) : null;
    const q = await deskJson('/api/me/quote', { side, action: 'BUY', usd: +$('tr-usd').value, market: true, fair, slug: W.us?.slug });
    if (!q.live) return say('bad', 'Fade: live trading is OFF (🔑).');
    if (!(q.plan?.qty > 0)) return say('bad', `Fade: nothing to buy. ${q.plan?.why_none || ''}`);
    const r = await deskJson('/api/me/order', { slug: q.slug, side, action: 'BUY', qty: q.plan.qty, limit: q.plan.limit, nonce: crypto.getRandomValues(new Uint32Array(3)).join('-'),
      strategy: 'peak', model_p: fin(q.plan.fair) ? q.plan.fair : fair, price: q.plan.best ?? null });
    if (r.error) return say('bad', `Fade: ${r.error}`);
    if (!(r.filled > 0)) return say('bad', 'Fade: nothing filled, the price moved. Nothing was spent.');
    Object.assign(pf, { on: true, side, be: pfBreakEven(r.avg), peak: null, trail: PK.trail, tp: Math.round((r.avg + PK.tp) * 100) / 100, until: now() + PK.hold * 1000, fade: true, armedAt: now() });
    say('ok', `Fade: bought ${r.filled.toFixed(2)} ${side.toUpperCase()} at ${cents(r.avg)} = ${usd(r.usd, 2)}. Sells at ${cents(pf.tp)}, or on a ${Math.round(PK.trail * 100)}¢ drop while in profit, or at market in ${PK.hold} s.`);
  } catch (e) { say('bad', `Fade: ${e.message}`); }
  finally { trs.busy = false; acctPoll(); balancePoll(); setTimeout(jtPoll, 1500); pfPaint(); }
});
setInterval(peakTick, 1000);
// one-line summaries (the owner, 2026-11-20: "there's a lot of text I need this UI more simplified"); the full grids are
// under "details". Built from the fields the Recovery and Advisor code already fill, so those stay the one source.
function paintSums() {
  const v = (id) => ($(id)?.textContent || '').trim(), ok = (x) => x && x !== '—';
  const r = [ok(v('rcv-pnl')) && `Window ${v('rcv-pnl')}`, ok(v('rcv-up')) && `recover: UP ${v('rcv-up')}`, ok(v('rcv-dn')) && `DOWN ${v('rcv-dn')}`, ok(v('rcv-left')) && v('rcv-left') + ' left'].filter(Boolean);
  if ($('rcv-sum')) $('rcv-sum').textContent = r.join(' · ') || '—';
  const a = [ok(v('adv-bet')) && `Next bet ${v('adv-bet')}`, ok(v('adv-pwin')) && `win chance ${v('adv-pwin')}`, ok(v('adv-day')) && `today ${v('adv-day')}`, ok(v('rcv-budget')) && `budget ${v('rcv-budget')}`].filter(Boolean);
  if ($('adv-sum')) $('adv-sum').textContent = a.join(' · ') || '—';
}
setInterval(paintSums, 1000);
document.addEventListener('click', (e) => { if (e.target.closest?.('.pk-i')) { pk.showInfo = !pk.showInfo; peakTick(); } });
window.addEventListener('blur', followStop);
document.addEventListener('visibilitychange', () => { if (document.hidden) followStop(); });
$('tr-mkt-up').addEventListener('click', () => (mg.on ? mgBuy('Up', true) : askQuote({ side: 'Up', action: 'BUY', usd: +$('tr-usd').value, market: true })));
$('tr-mkt-dn').addEventListener('click', () => (mg.on ? mgBuy('Down', true) : askQuote({ side: 'Down', action: 'BUY', usd: +$('tr-usd').value, market: true })));
$('tr-sell-mkt').addEventListener('click', () => { const p = accountPos(); if (p) askQuote({ side: p.side, action: 'SELL', pct: 100, market: true }); });
$('tr-buy-up').addEventListener('click', () => (mg.on ? mgBuy('Up') : askQuote({ side: 'Up', action: 'BUY', usd: +$('tr-usd').value })));
$('tr-buy-dn').addEventListener('click', () => (mg.on ? mgBuy('Down') : askQuote({ side: 'Down', action: 'BUY', usd: +$('tr-usd').value })));
for (const b of document.querySelectorAll('.tr-s[data-pct]')) b.addEventListener('click', () => { const p = accountPos(); if (p) askQuote({ side: p.side, action: 'SELL', pct: +b.dataset.pct }); });
$('tr-sell-usd').addEventListener('click', () => { const p = accountPos(); if (p) askQuote({ side: p.side, action: 'SELL', usd: +$('tr-usd').value }); });
// the owner, 2026-11-19: "preset of prices like 5 10 15 20 25 30 50" for buy and sell. A preset fills the amount; the box takes any other.
function setAmount(v) {
  if (fin(v) && v > 0) $('tr-usd').value = v;
  const cur = +$('tr-usd').value;
  for (const p of document.querySelectorAll('.tr-p')) p.classList.toggle('on', +p.dataset.usd === cur);
  $('tr-sell-usd').textContent = `SELL ${fin(cur) && cur > 0 ? usd(cur) : '$'}`;
  try { localStorage.setItem('polychart.trade.usd', String(cur)); } catch {}
}
for (const p of document.querySelectorAll('.tr-p')) p.addEventListener('click', () => setAmount(+p.dataset.usd));
$('tr-usd').addEventListener('input', () => setAmount());
try { setAmount(+localStorage.getItem('polychart.trade.usd') || 5); } catch { setAmount(5); }
$('cf-close').addEventListener('click', () => { $('conf').hidden = true; trs.quote = null; });
$('cf-requote').addEventListener('click', () => lastAsk && askQuote(lastAsk));
$('cf-go').addEventListener('click', () => sendOrder());
async function sendOrder() {
  const q = trs.quote; if (!q || trs.busy) return;
  if (q.paper) return mgPaperGo(q);
  if (now() - trs.quoteAt > 8000) { say('bad', 'That price is over 8 s old. Refreshing…'); return askQuote(lastAsk); }
  trs.busy = true; $('cf-go').disabled = true; if (!oneTap()) say('', 'Sending…');
  try {
    const fairSide = fin(W.fairUp) ? (q.side === 'Up' ? W.fairUp : 1 - W.fairUp) : null;
    const r = await deskJson('/api/me/order', { slug: q.slug, side: q.side, action: q.action, qty: q.plan.qty, limit: q.plan.limit, nonce: trs.nonce,
      strategy: q.mg || (mg.on && mg.real && (q.action === 'BUY' ? (!mg.open || mg.open.start === W.start) : mg.open?.slug === q.slug && (mg.open.legs?.[q.side] || 0) > 0)) ? 'martingale' : 'manual',
      model_p: q.action === 'BUY' && fin(q.plan.fair) ? q.plan.fair : fairSide, price: q.plan.best ?? null });
    trs.quote = null;
    if (r.error) { say('bad', r.error); }
    else if (r.filled > 0) {
      // the owner, 2026-11-20: the martingale is the group of bets in one window, so with Martingale ON (real) every fill in
      // the window joins it, from the Martingale-sized taps and the plain buttons alike.
      const joins = q.mg || (mg.on && mg.real);
      if (joins && q.action === 'BUY') { try { mgPlace(mg, { start: q.mg?.start ?? W.start, slug: q.slug, iv: IV, side: q.side, usd: r.usd, qty: r.filled, avg: r.avg, fee: r.fee || 0, paper: false }); mgSave(); mgPlacedAt = now(); } catch {} }
      else if (q.action === 'SELL' && mg.open && !mg.open.paper && mg.open.slug === q.slug) { mgSold(mg, q.slug, r.filled, r.usd - (r.fee || 0), q.side); mgSave(); mgPlacedAt = now(); }
      say('ok', `${q.action === 'BUY' ? 'Bought' : 'Sold'} ${r.filled.toFixed(2)} ${q.side.toUpperCase()} at ${cents(r.avg)} avg = ${usd(r.usd, 2)}, fee ${usd(r.fee, 2)}${r.filled < q.plan.qty - 1e-6 ? ` (${(q.plan.qty - r.filled).toFixed(2)} did not fill: the price moved)` : ''}.`); }
    else { say('bad', `Nothing filled${r.reject ? ` (${r.reject})` : ''}: the price moved past your limit. Nothing was spent.`); }
  } catch (e) { say('bad', e.message); }
  trs.busy = false; acctPoll(); balancePoll(); setTimeout(jtPoll, 1500);
}
tradeSettings(); balancePoll(); jtPoll();
setInterval(balancePoll, 15000);

// ---------------- Martingale sizing (js/martingale.js) ----------------
// the owner, 2026-11-19: "I want to implement martingale system". When it is on, BUY stakes what the cycle needs
// instead of the amount box. Paper bets until Real money is ticked; a real bet still goes through the same quote,
// confirm screen and server gates (live switch, per-order max). One bet at a time; it settles on the window's
// official result (Polymarket US start/close), or our Chainlink close if that never arrives. State lives on this phone.
function mgSave() { try { localStorage.setItem(MG_KEY, JSON.stringify(mg)); } catch {} paintMg(); }
function mgAsk(side) {
  const u = W.us, fresh = u?.bookAt != null && now() - u.bookAt < 10000;
  const us = side === 'Up' ? (fresh ? u.ask : null) : (fresh && fin(u.bid) ? 1 - u.bid : null);
  if (fin(us)) return { px: us, src: 'Polymarket US' };
  const pm = W.books?.[side]?.bestAsk;
  return fin(pm) ? { px: pm, src: 'polymarket.com' } : null;
}
function mgRows(nx, stake) {
  let h = row('Martingale', `bet ${nx.step} of ${mg.maxSteps} this window${nx.topup ? ` · window now ${nx.ifWinNow >= 0 ? '+' : '−'}${usd(Math.abs(nx.ifWinNow), 2)} if this side wins` : ''}`);
  h += row('Sized to', `make this window net ${usd(mg.target, 2)} if it wins${fin(stake) && stake < nx.want - 0.01 ? ` (needs ${usd(nx.want, 2)}, trimmed)` : ''}`);
  if (nx.why) h += row('Note', nx.why);
  return h;
}
function mgBuy(side, market = false) {
  $('cf-msg').textContent = ''; $('cf-msg').className = '';
  // the owner, 2026-11-20: "i want to be profitable by each window". The stake is sized at the WORST price the order can
  // fill: the best ask for a paper bet, the ask plus the price room (🔑, default 3¢) for a real order, MKT or not. A better fill
  // only adds profit. Losses are booked from the real fills (cost + fee), so a win returns all of them plus the target.
  // A real stake is also held under the server's per-order max: a step that would need more resets instead of
  // sending a trimmed bet that could not recover the cycle.
  const a = mgAsk(side), room = mg.real ? (trs.settings?.slip ?? 3) / 100 : 0; // real orders may fill up to the price room above the ask (trade.py)
  const px = a ? Math.min(0.99, a.px + room) : null, smax = trs.settings?.max_usd;
  const eff = mg.real && fin(smax) && smax > 0 ? { ...mg, maxStake: Math.min(mg.maxStake, smax) } : mg;
  // the owner, 2026-11-25 01:22Z window: a tapped real step bought $213 and still left the window -$0.90 if it won. Real taps
  // now size exactly like the server's Auto (goal after the real fee, else break-even, never past Max stake).
  const nx = !a ? { stake: null, why: 'no price for this side yet' } : mg.real ? mgAutoNext(eff, px, { side, start: W.start, extra: 0 }) : mgNext(eff, px, { side, start: W.start });
  if (!fin(nx.stake)) return say('bad', `Martingale: no bet. ${nx.why}`);
  nx.start = W.start;
  if (mg.real) return askQuote({ side, action: 'BUY', usd: nx.stake, mg: nx, ...(market ? { market: true } : {}) });
  const qty = nx.stake / a.px, fee = feeFor(qty, a.px), S = side.toUpperCase();
  trs.quote = { paper: true, side, slug: W.us?.slug || slugFor(coin, IV, W.start) || String(W.start), start: W.start, usd: nx.stake, qty, avg: a.px, fee, mg: nx };
  $('cf-title').textContent = `Paper bet: buy ${S}${market ? ' at market' : ''}`;
  let h = `<p class="big">Buy ${qty.toFixed(2)} ${S} for ${usd(nx.stake, 2)}</p><table>`;
  h += row('Price', `${cents(a.px)} (best ask, ${a.src})`);
  h += row('Exchange fee (estimate)', usd(fee, 2));
  h += row('If it wins', `+${usd(qty - nx.stake - fee, 2)}`);
  h += row('If it loses', `−${usd(nx.stake + fee, 2)}`);
  h += mgRows(nx, nx.stake);
  h += '</table><p class="muted">Paper only: no order is sent. Tick Real money in the Martingale panel to trade it for real.</p>';
  $('cf-body').innerHTML = h;
  $('cf-go').textContent = 'Place paper bet'; $('cf-go').className = `tbtn cf-go ${side === 'Up' ? 'up' : 'down'}`; $('cf-go').disabled = false;
  if (oneTap()) return mgPaperGo(trs.quote); // straight in, no pop-up
  $('conf').hidden = false;
}
async function mgPaperGo(q) {
  if (trs.busy) return;
  trs.busy = true; $('cf-go').disabled = true;
  let note = '';
  try {
    const fairSide = fin(W.fairUp) ? (q.side === 'Up' ? W.fairUp : 1 - W.fairUp) : null;
    const j = await deskJson('/api/journal/paper', { slug: q.slug, start: q.start, iv: IV, side: q.side, usd: q.usd, qty: q.qty, avg: q.avg, fee: q.fee, model_p: fairSide, price: q.avg });
    if (j.today) jt.today = j.today;
  } catch (e) {
    trs.busy = false;
    if (/daily loss limit/.test(e.message)) { say('bad', e.message); jtPoll(); return; }
    note = ' (not in the journal: the server did not answer)';
  }
  trs.busy = false;
  try { mgPlace(mg, { start: q.start, slug: q.slug, iv: IV, side: q.side, usd: q.usd, qty: q.qty, avg: q.avg, fee: q.fee, paper: true }); }
  catch (e) { say('bad', e.message); return; }
  trs.quote = null; mgSave();
  say('ok', `${q.auto ? 'Auto (advisor) ' : ''}Paper bet placed: ${q.side.toUpperCase()} ${usd(q.usd, 2)} at ${cents(q.avg)}. It settles when this window closes.${note}`);
  $('cf-go').disabled = true;
}
// the owner, 2026-11-20: "the goal is for this to automated"; he picked "Advisor signal + martingale". With Auto on, the
// advisor's entry signal (decide() on a paper bank, no position: which side has an edge right now) places the bet, and the
// in-window martingale sizes it: the first bet of a window at the base stake, later ones only when the advisor points at a
// side the window would not yet net the target on. Paper only: with Real money ticked, Auto places nothing.
let mgAutoAt = 0;
// Real money (the owner, 2026-11-20, decision card "Yes, real Auto with limits"): Auto with Real money ticked sends real orders,
// only while trading is ON, the server's martingale-Auto switch is ON (the red STOP turns it off for every phone) and a daily
// loss limit is set; at most $10 of martingale buys in one window. trade.py re-checks all of it on every order.
// Auto runs inside this page: a locked phone or a page in the background stops it (the owner, 2026-11-21: Auto skipped the
// 10:45 window because the page went quiet at 10:46:16). While Auto is on, ask the phone to keep the screen awake.
let mgWake = null;
async function mgWakeLock() {
  const want = mg.on && mg.auto && !mg.real && !document.hidden; // real Auto runs on the server (mgauto.py)
  try {
    if (want && !mgWake && navigator.wakeLock) { mgWake = await navigator.wakeLock.request('screen'); mgWake.addEventListener('release', () => { mgWake = null; }); }
    else if (!want && mgWake) { const w = mgWake; mgWake = null; await w.release(); }
  } catch { mgWake = null; }
}
document.addEventListener('visibilitychange', mgWakeLock);
setInterval(mgWakeLock, 5000);
function mgAutoBlock() {
  const s = trs.settings;
  if (!acct.configured) return 'no key (🔑)';
  if (!s?.live) return 'trading is OFF (🔑)';
  if (!(s.daily_loss > 0)) return 'set a daily loss limit in 🔑 first';
  if (!s.mg_auto) return 'the Auto switch is off on the server';
  return '';
}
function mgAutoTick(inp, t) {
  if (!mg.on || !mg.auto || IV !== '5m' || trs.busy || trs.quote || mgAutoBusy || t - mgAutoAt < 5000) return;
  if (mg.real) return; // real Auto runs on the server (mgauto.py, the owner 2026-11-21: "I want this live always")
  const d = decide({ ...inp, position: null, bank: 1000, account: { bank: 1000 } });
  if (!d.side || !(d.stake > 0)) return;
  const a = mgAsk(d.side);
  if (!a) return;
  const sure = fin(d.edgeLo) && d.edgeLo >= SURE_EDGE;
  const nx = mgNext(mg, a.px, { side: d.side, start: W.start, sure });
  if (!fin(nx.stake)) return;
  mgAutoAt = t;
  const qty = nx.stake / a.px;
  return mgPaperGo({ paper: true, auto: true, side: d.side, slug: W.us?.slug || slugFor(coin, IV, W.start) || String(W.start), start: W.start, usd: nx.stake, qty, avg: a.px, fee: feeFor(qty, a.px), mg: { ...nx, start: W.start } });
}
// The server's Auto (mgauto.py): what it is doing now, shown in the panel. Polled every 3 s while Martingale is on.
let srvAuto = null, mgAutoBusy = false; // mgAutoBusy: a paper Auto bet in flight
async function srvAutoPoll() {
  if (!mg.on || document.hidden) return;
  try { const r = await fetch('/api/mgauto', { cache: 'no-store' }); if (r.ok) { srvAuto = await r.json(); paintMg(); } } catch {}
}
setInterval(srvAutoPoll, 3000);
// the owner, 2026-11-28: "even when I turn off auto it's still works in the background". The page's Auto box was this phone's
// own memory, so it could read OFF while the server's Auto (mg_auto) was ON, and a failed OFF save was silent. Now the box
// mirrors the server, the red stop button shows whenever the server's Auto is on (Martingale panel open or not), and an
// OFF that did not reach the server says so in red.
async function mgAutoSwitch(on) {
  try { trs.settings = await deskJson('/api/me/trade-settings', { mg_auto: on }); }
  catch (e) { say('bad', `Auto switch NOT saved, Auto is ${on ? 'still off' : 'STILL ON'}: ${e.message}`); }
  if (!on && trs.settings?.mg_auto) say('bad', 'Auto is STILL ON on the server: tap STOP again');
  paintMg();
}
function srvAutoPaint(s) {
  const on = !!s?.mg_auto;
  $('srv-auto-stop').hidden = !on;
  if (mg.real && document.activeElement?.id !== 'mg-auto') { mg.auto = on; $('mg-auto').checked = on; }
}
async function mgResolve() {
  const b = mg.open; if (!b) return;
  const endMs = (b.start + SEC) * 1000, late = now() - endMs;
  if (late < 3000) return;
  let winner = null;
  try { const u = await api.usMarket(coin, b.start, undefined, IV); if (fin(u?.settle) && fin(u?.target)) winner = u.settle >= u.target ? 'Up' : 'Down'; } catch {}
  if (!winner && late > 120000) winner = mgOurs.get(b.start) || null;
  if (!winner || mg.open !== b) return;
  mgSettle(mg, b.start, winner); mgSave();
  if (b.paper) deskJson('/api/journal/paper', { action: 'result', slug: b.slug, start: b.start, iv: IV, winner }).catch(() => {}); // used only if Polymarket US has no result
  setTimeout(jtPoll, 1000);
}
function paintMg() {
  // regular bets made before Martingale was pressed become this window's group, so the next bet recovers them (the owner, 11-21)
  // and every regular bet after that is counted too: the group follows Polymarket US's own book for the window
  // (not until the positions have been read again after our own last fill, so a stale read never undoes it)
  if (mg.on && mg.real && mg.open?.paper && mg.open.start !== W.start) { mgReset(mg); mgSave(); } // an old paper group never shows in real mode
  const srvWin = srvAuto?.window && W.us?.slug && srvAuto.window.slug === W.us.slug && srvAuto.window.n > 0 ? srvAuto.window : null;
  if (mg.on && mg.real && srvWin) { if (mgFromWindow(mg, { start: W.start, slug: W.us.slug, iv: IV, w: srvWin })) mgSave(); } // the server's own fills win over the netted book
  else if (mg.on && mg.real && acct.configured && W.us?.slug && acct.positions && acct.at > mgPlacedAt + 2000 && (!mg.open || mg.open.start === W.start)) {
    const fresh = !mg.open;
    if (mgAdopt(mg, { start: W.start, slug: W.us.slug, iv: IV, book: windowBook(acct.positions[W.us.slug]) })) {
      mgSave(); if (fresh) say('ok', 'Martingale took over the bets already in this window: the next bet recovers them plus your profit goal.');
    }
  }
  $('mg-toggle').textContent = `Martingale: ${mg.on ? 'ON' : 'off'}`; $('mg-toggle').classList.toggle('on', mg.on);
  $('srv-auto-stop').hidden = !trs.settings?.mg_auto;
  $('mg-panel').hidden = !mg.on;
  $('tr-presets').hidden = mg.on; // martingale sizes the stake, so the amount presets step aside
  if (!mg.on) { $('mg-status').textContent = ''; return; }
  const blk = mg.real && (mg.auto || trs.settings?.mg_auto) ? mgAutoBlock() : '';
  const esc = (x) => String(x).replace(/[<>&]/g, '');
  const srv = srvAuto?.running && srvAuto.why ? ` (server: ${esc(srvAuto.why)}${srvAuto.late ? `; favourite: ${esc(srvAuto.late)}` : ''}${srvAuto.recovery ? `; switch: ${esc(srvAuto.recovery)}` : ''}${srvAuto.instant ? `; instant 62¢: ${esc(srvAuto.instant)}` : ''}${srvAuto.tune ? `; ${esc(srvAuto.tune)}` : ''}${Number.isFinite(srvAuto.move) ? `; odds moved ${srvAuto.move.toFixed(0)}¢ in 20 s, ${Number(srvAuto.wait).toFixed(0)} s between bets` : ''})` : '';
  const srvOn = mg.real && trs.settings?.mg_auto; // the server's Auto trades whether or not this phone ticked Auto
  const mode = (mg.real ? '<span class="real">REAL</span>' : 'paper') + (srvOn && !blk ? ` · <span class="real">AUTO ON</span>${srv}` : mg.auto ? (mg.real ? ` · Auto waiting: ${blk}` : ' · AUTO (advisor entry)') : '');
  $('mg-stop').hidden = !((mg.auto && mg.real) || trs.settings?.mg_auto);
  let st;
  const money = (v) => `${v >= 0 ? '+' : '−'}${usd(Math.abs(v), 2)}`;
  // With server Auto on, show exactly what the server would send: its rules, at the ask plus your slippage (mgauto.py step).
  const slip = fin(trs.settings?.slip) ? trs.settings.slip : 3;
  const nxt = (side) => { const a = mgAsk(side); const n = !a ? null : srvOn ? mgAutoNext(mg, Math.min(0.99, a.px + slip / 100), { side, start: W.start, extra: 0 }) : mgNext(mg, a.px, { side, start: W.start });
    return fin(n?.stake) ? `${side} ${usd(n.stake, 2)}` : n?.covered ? `${side} ✓` : /^(recovery needs|no recovery)/.test(n?.why || '') ? `${side} — (${n.why})` : `${side} —`; };
  const g = mg.open;
  if (g && g.start !== W.start) st = `${mode} · last window ${usd(g.usd, 2)} in ${g.n || 1} bets · waiting for the result`;
  else if (g) st = `${mode} · bet ${(g.n || 1)}/${mg.maxSteps} this window, ${usd(g.usd, 2)} in · if Up wins ${money(ifWins(g, 'Up'))} · if Down wins ${money(ifWins(g, 'Down'))} · next ${nxt('Up')} / ${nxt('Down')}`;
  else st = `${mode} · new window · starting bid next ${nxt('Up')} / ${nxt('Down')} · recovery bets aim for +${usd(mg.target, 2)}`;
  $('mg-status').innerHTML = st;
  // The money truth is the server's journal (every real fill, fees, early sells), not this phone's own count: show it first.
  const jb = jt.today?.[mg.real ? 'real' : 'paper']?.by_strategy?.martingale;
  const sgn = (v) => `${v >= 0 ? '+' : '−'}${usd(Math.abs(v), 2)}`;
  // One number, from the server's journal (the owner, 2026-11-20: three totals disagreed). The day's total for every strategy is
  // the "Today (real)" line below; this is the martingale part of it.
  $('mg-totals').textContent = jb ? `Martingale today: ${sgn(jb.pnl)} (${jb.n} bets, ${jb.won} won)` : 'Martingale today: nothing settled yet';
  const lb = jt.today?.real?.by_strategy?.late; // the server's late-favourite bets (2:00-4:30, 95-98c)
  if (mg.real && lb) $('mg-totals').textContent += ` · late favourite: ${sgn(lb.pnl)} (${lb.n} bets, ${lb.won} won)`;
  $('mg-log').innerHTML = mg.log.slice(-12).reverse().map((e) => e.kind === 'bust'
    ? `<div class="l">${hhmm(e.t)} cycle lost −${usd(e.loss, 2)} (${e.why})</div>`
    : `<div class="${e.pnl > 0 ? 'w' : 'l'}">${hhmm(e.t)} ${e.n || 1} bet${(e.n || 1) > 1 ? 's' : ''} ${String(e.side).toUpperCase()} ${usd(e.usd, 2)}${fin(e.avg) ? ` @ ${cents(e.avg)}` : ''} → ${e.winner.toUpperCase()} ${e.pnl >= 0 ? '+' : '−'}${usd(Math.abs(e.pnl), 2)}${e.paper ? '' : ' (real)'}</div>`).join('');
}
// The martingale boxes live on the server (trade settings mg_*), so a value typed on one phone is the value on every
// phone, laptop, coin and 5m/15m page, and a reload never brings back old numbers (the owner, 2026-11-21: "the settings i put
// in get dismmised": each device and each 5m/15m page used to keep its own copy).
const MG_SRV = { startBid: 'mg_start', sureX: 'mg_sure', target: 'mg_goal', maxSteps: 'mg_steps', maxStake: 'mg_max' };
const MG_BOX = ['mg-start', 'mg-sure', 'mg-target', 'mg-steps', 'mg-max'];
function latePaint(s) { // the favourite-from-1:00 switch (server setting mg_late, on unless turned off)
  const on = s?.mg_late !== false, b = $('mg-late');
  b.textContent = `Favourite from 1:00: ${on ? 'ON' : 'OFF'}`; b.classList.toggle('on', on);
}
$('mg-late').addEventListener('click', async () => {
  const on = trs.settings?.mg_late !== false;
  try { trs.settings = await deskJson('/api/me/trade-settings', { mg_late: !on }); say('ok', !on ? 'Favourite from 1:00 is ON: server Auto buys the 95-98c favourite once a window.' : 'Favourite from 1:00 is OFF.'); }
  catch (e) { say('bad', `Not saved: ${e.message}`); }
  latePaint(trs.settings);
});
function s2Paint(s) { // S2 real (server setting s2_live, OFF unless turned on): the paper S2_flat15 rule at $2 a trade
  const on = s?.s2_live === true, b = $('s2-live');
  if (!b) return;
  b.textContent = `S2 real $${Number(s?.s2_stake ?? 2)}: ${on ? 'ON' : 'OFF'}`; b.classList.toggle('on', on);
}
$('s2-live')?.addEventListener('click', async () => {
  const on = trs.settings?.s2_live === true;
  try { trs.settings = await deskJson('/api/me/trade-settings', { s2_live: !on }); say('ok', !on ? `S2 real is ON: $${trs.settings.s2_stake} a trade, stops after $${trs.settings.s2_cap} lost in a day.` : 'S2 real is OFF: no more S2 orders.'); }
  catch (e) { say('bad', `Not saved: ${e.message}`); }
  s2Paint(trs.settings);
});
function caPaint(s) { // other coins Auto (coinauto.py, the Kalshi rule; the owner 2026-12-01): master ca_live + one switch per coin, all OFF by default
  const on = s?.ca_live === true, b = $('ca-live');
  if (!b) return;
  b.textContent = `Other coins $${Number(s?.ca_stake ?? 2)}${s?.ca_paper === true ? ' PAPER' : ''}: ${on ? 'ON' : 'OFF'}`; b.classList.toggle('on', on);
  document.querySelectorAll('.ca-mk').forEach((x) => {
    const c = x.dataset.coin, m = s?.ca_markets?.[c] === true;
    x.hidden = !(s?.ca_markets && c in s.ca_markets);
    x.textContent = `${c.toUpperCase()}: ${m ? 'ON' : 'OFF'}`; x.classList.toggle('on', m && on);
  });
}
$('ca-live')?.addEventListener('click', async () => {
  const on = trs.settings?.ca_live === true;
  try { trs.settings = await deskJson('/api/me/trade-settings', { ca_live: !on }); say('ok', !on ? `Other coins Auto is ON for the coins switched on: $${trs.settings.ca_stake} a bet, stops after $${trs.settings.ca_cap} lost in a day.` : 'Other coins Auto is OFF: no more orders on any other coin.'); }
  catch (e) { say('bad', `Not saved: ${e.message}`); }
  caPaint(trs.settings);
});
document.querySelectorAll('.ca-mk').forEach((x) => x.addEventListener('click', async () => {
  const c = x.dataset.coin, on = trs.settings?.ca_markets?.[c] === true;
  try { trs.settings = await deskJson('/api/me/trade-settings', { ca_markets: { [c]: !on } }); say('ok', `${c.toUpperCase()} is ${!on ? 'ON' : 'OFF'} for other coins Auto${!on && trs.settings.ca_live !== true ? ' (the Other coins switch is still OFF)' : ''}.`); }
  catch (e) { say('bad', `Not saved: ${e.message}`); }
  caPaint(trs.settings);
}));
function toendPaint(s) { // "Trade to end" (server setting mg_toend, on unless turned off; the owner, 2026-11-24: "i need the auto to keep trading until the end")
  const on = s?.mg_toend !== false, b = $('mg-toend');
  b.textContent = `Trade to end: ${on ? 'ON' : 'OFF'}`; b.classList.toggle('on', on);
}
$('mg-toend').addEventListener('click', async () => {
  const on = trs.settings?.mg_toend !== false;
  try { trs.settings = await deskJson('/api/me/trade-settings', { mg_toend: !on }); say('ok', !on ? 'Trade to end is ON: server Auto bets until 5 s before the close.' : 'Trade to end is OFF: Auto stops at 4:00, the favourite at 4:30.'); }
  catch (e) { say('bad', `Not saved: ${e.message}`); }
  toendPaint(trs.settings);
});
// Instant switch 75c (on unless turned off) and Instant bet 62c (off unless turned on): the owner, 2026-11-25 02:33Z
const SRV_SW = { 'mg-fast75': ['mg_fast75', true, 'Instant switch 70¢'], 'mg-inst62': ['mg_inst62', false, 'Instant bet 62¢'], 'mg-chopsell': ['mg_chopsell', false, 'Sell on chop'], 'mg-pct': ['mg_pct', false, 'Size by balance'], 'mg-tune': ['mg_tune', true, 'Auto-tune Wait/Hold'], 'mg-inst62t': ['mg_inst62_trend', true, '62¢ only in a trend'], 'mg-overbuy': ['mg_overbuy', true, 'Buy extra when fast (predicted fill), sell back to goal'], 'mg-chopwin': ['mg_chopsell_win', true, 'Sell out after 3 crossings in the window'], 'mg-cap80': ['mg_cap80', true, 'Switch only up to 80¢'], 'mg-latehalf': ['mg_late_half', true, 'Favourite bet at half the start'], 'mg-spike': ['mg_spike', true, 'Spike switch (2.5¢/s, up to 75¢, not in chop)'], 'mg-befirst': ['mg_be_first', true, 'Switch to break even first, profit once safe'], 'mg-rebal': ['mg_rebal', true, 'Break-even bot (trim / top up)'], 'mg-inst62p': ['mg_inst62_prev', true, '62¢ only after calm windows'], 'mg-wodsize': ['mg_wod_size', true, 'First bet 1% of balance, 0.25% in a WOD window'], 'mg-plock': ['mg_plock', true, 'Profit lock: +$50→$20, +$100→$80, +$120→$100, then +$20 steps'], 'mg-fastadapt': ['mg_fast_adapt', true, 'Instant switch 65-75¢ from the last 5 windows'], 'mg-advtick': ['mg_adv_tick', true, 'Advisor reads every tick'], 'mg-spikesell': ['mg_spike_sell', true, 'Spike past the cap: sell what we hold'], 'mg-latechop': ['mg_late_chop', false, 'Skip the favourite bet after 28+ crossings in 5 windows'], 'mg-skipmid': ['mg_skip_mid', true, 'No first bet at 60-70¢'], 'mg-skip70s': ['mg_skip_70s', false, 'No first bet at 70-79¢'], 'mg-deccap': ['mg_deccap', true, 'First bet limit = decision price + slip'], 'mg-ystop': ['mg_ystop', true, 'Day stop = half of yesterday\'s profit'], 'mg-latewide': ['mg_late_wide', false, 'Favourite bet from 70¢ when it has led'], 'mg-lateany': ['mg_late_any', false, 'Favourite bet after 4:00 at any price (Auto\'s side)'], 's2-any': ['s2_any', false, 'S2 any time, any price (Auto\'s side)'], 'mg-paper': ['mg_paper', false, 'PAPER: Auto and S2 on paper, no real orders'], 'mg-handsoff': ['mg_handsoff', true, 'Bots stay out while I trade'], 's2-pct': ['s2_pct', false, 'S2 auto adjust: bet 5% of balance, day cap 10%'], 'mg-nocross': ['mg_nocross', false, 'Auto and S2 never bet opposite sides in a window'], 'mg-fresh': ['mg_fresh', true, 'No first bet when the price fell 8¢+ since the decision'], 'l99-from95': ['l99_from95', false, 'late99 from 95¢ (instead of 97¢), paper and real'], 'l99-real': ['l99_real', false, 'late99 REAL: the same late favourite at 97-99¢ with real money, small bets'], 'l99-paper': ['l99_paper', false, 'late99 on PAPER: late favourite at 97-99¢, no real orders'] };
function swPaint(s) {
  for (const [id, [k, d, name]] of Object.entries(SRV_SW)) { const on = d ? s?.[k] !== false : s?.[k] === true, b = $(id); b.textContent = `${name}: ${on ? 'ON' : 'OFF'}`; b.classList.toggle('on', on); }
}
for (const [id, [k, d, name]] of Object.entries(SRV_SW)) $(id).addEventListener('click', async () => {
  const on = d ? trs.settings?.[k] !== false : trs.settings?.[k] === true;
  try { trs.settings = await deskJson('/api/me/trade-settings', { [k]: !on }); say('ok', `${name} is ${!on ? 'ON' : 'OFF'}.`); }
  catch (e) { say('bad', `Not saved: ${e.message}`); }
  swPaint(trs.settings);
});
// Extra bet and Wait boxes: server settings only (the owner, 2026-11-25 02:28Z: "add a box to put in the amount of money for the extra bets")
const SRV_BOX = { 'mg-xbet': ['mg_cover_extra', 10, 0, 1000], 'mg-gap': ['mg_gap', 5, 0, 60], 'mg-dwell': ['mg_dwell', 7, 0, 60] };
function srvBoxPaint(s) {
  for (const [id, [k, d]] of Object.entries(SRV_BOX)) if (document.activeElement?.id !== id) $(id).value = s?.[k] != null && Number.isFinite(+s[k]) ? +s[k] : d;
}
for (const [id, [k, , lo, hi]] of Object.entries(SRV_BOX)) $(id).addEventListener('change', async () => {
  const v = +$(id).value;
  if (!Number.isFinite(v) || v < lo || v > hi) { say('bad', `Not saved: ${lo} to ${hi}`); return srvBoxPaint(trs.settings); }
  try { trs.settings = await deskJson('/api/me/trade-settings', { [k]: v }); say('ok', id === 'mg-xbet' ? `Extra bet saved: $${v}` : id === 'mg-dwell' ? `Hold saved: switch after ${v} s above 55c` : `Wait saved: ${v} s between bets`); }
  catch (e) { say('bad', `Not saved: ${e.message}`); }
  srvBoxPaint(trs.settings);
});
// Size by balance (the owner, 2026-11-25 09:47Z: "how can we make this based on how much total money we have")
const PCT_BOX = { 'mg-startp': ['mg_start_pct', 'mg_start', 'start'], 'mg-goalp': ['mg_goal_pct', 'mg_goal', 'goal'], 'mg-maxp': ['mg_max_pct', 'mg_max', 'max'], 'mg-xbetp': ['mg_xbet_pct', 'mg_cover_extra', 'extra'] };
function pctPaint(s) {
  const bal = Number.isFinite(trs.bal) ? trs.bal : null, parts = [];
  for (const [id, [k, dk, name]] of Object.entries(PCT_BOX)) {
    const now = s?.[dk] != null && Number.isFinite(+s[dk]) ? +s[dk] : null;
    if (document.activeElement?.id !== id) $(id).value = s?.[k] != null ? +s[k] : '';
    $(id).placeholder = bal && now != null ? (now / bal * 100).toFixed(1) : '';  // today's dollars as a percent
    if (bal && s?.[k] != null) parts.push(`${name} $${(bal * s[k] / 100).toFixed(2)}`);
  }
  $('mg-pct-info').textContent = bal ? `balance $${bal.toFixed(2)}${parts.length ? ' = ' + parts.join(', ') : ' (grey = your dollar boxes as %)'}${s?.mg_pct ? '' : ' · OFF: the dollar boxes rule'}` : '';
}
for (const [id, [k]] of Object.entries(PCT_BOX)) $(id).addEventListener('change', async () => {
  const raw = $(id).value.trim(), v = raw === '' ? null : +raw;
  if (v !== null && (!Number.isFinite(v) || v < 0 || v > 100)) { say('bad', 'Not saved: 0 to 100 %'); return pctPaint(trs.settings); }
  try { trs.settings = await deskJson('/api/me/trade-settings', { [k]: v }); say('ok', v === null ? 'Cleared: that box keeps its dollars' : `Saved: ${v}% of your balance, applied from the next window`); }
  catch (e) { say('bad', `Not saved: ${e.message}`); }
  pctPaint(trs.settings);
});
function mgFromServer(s) {
  latePaint(s); s2Paint(s); caPaint(s); toendPaint(s); srvBoxPaint(s); swPaint(s); pctPaint(s); srvAutoPaint(s);
  if (!s || MG_BOX.includes(document.activeElement?.id)) return; // never overwrite a box while it is being typed in
  const over = {}; for (const [k, sk] of Object.entries(MG_SRV)) if (s[sk] != null && Number.isFinite(+s[sk])) over[k] = +s[sk];
  if (!Object.keys(over).length) return void mgToServer(); // nothing saved on the server yet: this phone's boxes become the shared ones
  mg = mgSanitize({ ...mg, ...over, plan: mg.plan }); mgInputs(); try { localStorage.setItem(MG_KEY, JSON.stringify(mg)); } catch {} paintMg();
}
async function mgToServer() {
  const body = {}; for (const [k, sk] of Object.entries(MG_SRV)) body[sk] = mg[k];
  try { trs.settings = await deskJson('/api/me/trade-settings', body); } catch (e) { say('bad', `Martingale settings saved on this phone only: ${e.message}`); }
}
function mgInputs() {
  $('mg-start').value = mg.startBid; $('mg-sure').value = mg.sureX; $('mg-target').value = mg.target; $('mg-steps').value = mg.maxSteps; $('mg-max').value = mg.maxStake; $('mg-real').checked = mg.real; $('mg-auto').checked = mg.auto;
}
$('mg-toggle').addEventListener('click', () => {
  mg.on = !mg.on; mgSave();
  if (!mg.on && trs.settings?.mg_auto) { mg.auto = false; mgInputs(); mgSave(); mgAutoSwitch(false); say('ok', 'Martingale off: the server\'s Auto is switched off too.'); }
});
$('srv-auto-stop').addEventListener('click', () => { mg.auto = false; mgInputs(); mgSave(); mgAutoSwitch(false); say('ok', 'Auto stopped: no more automatic orders, on any phone.'); });
for (const id of ['mg-start', 'mg-sure', 'mg-target', 'mg-steps', 'mg-max']) $(id).addEventListener('change', () => {
  const was = mg.real; mg = mgSanitize({ ...mg, auto: mg.auto, startBid: $('mg-start').value, sureX: $('mg-sure').value, target: $('mg-target').value, maxSteps: $('mg-steps').value, maxStake: $('mg-max').value, real: was }); mgInputs(); mgSave(); mgToServer();
});
$('mg-real').addEventListener('change', () => { mg.real = $('mg-real').checked; mgSave(); if (mg.auto) mgAutoSwitch(mg.real); });
$('mg-auto').addEventListener('change', () => { mg.auto = $('mg-auto').checked; mgSave(); if (mg.real || !mg.auto) mgAutoSwitch(mg.auto && mg.real); });
$('mg-stop').addEventListener('click', () => { mg.auto = false; mgInputs(); mgSave(); mgAutoSwitch(false); say('ok', 'Auto stopped: no more automatic orders, on any phone.'); });
$('mg-reset').addEventListener('click', () => { mgReset(mg); mgSave(); });
mgInputs(); paintMg();
setInterval(mgResolve, 5000);
setInterval(paintMg, 1000);
$('acctbtn').addEventListener('click', tradeSettings);

function paintMine(c) {
  // the account, when connected, supplies the position for this window (a typed one still wins)
  const auto = acct.configured && W.us?.slug ? usPosition(acct.positions, W.us.slug) : null;
  if (!mine?.manual && auto && fin(auto.entry)) mine = { side: auto.side, entry: auto.entry, start: W.start, qty: auto.qty, auto: true };
  else if (mine?.auto && !auto) mine = null;
  if (mine && mine.start !== W.start) { mine = null; mineSide = null; $('mine-btn').textContent = "I'm in"; $('mine-info').textContent = 'last position settled'; }
  if (!mine) return null;
  const sb = sellBid(mine.side), adv = mineAdvice(mine, c.m?.pUp, sb?.bid);
  const pl = sb ? (sb.bid - mine.entry) * 100 : null;
  $('mine-info').textContent = `${mine.auto ? `account: ${mine.qty.toFixed(0)} ` : 'you: '}${mine.side.toUpperCase()} at ${cents(mine.entry)}${fin(pl) ? ` · now ${cents(sb.bid)} (${pl >= 0 ? '+' : '−'}${Math.abs(pl).toFixed(0)}¢)` : ''}${sb?.src === 'poly' ? ' · polymarket.com bid' : ''}`;
  return adv;
}

function paintBanner(c, t) {
  const adv = paintMine(c);
  if (adv) { $('bn-text').textContent = adv.txt; $('bn-sub').textContent = `your position · ${adv.why}`; $('banner').className = `bv-banner ${adv.k}`; return; }
  const eng = W.engine, last = eng.events[eng.events.length - 1], st = eng.state(), m = c.m;
  const fair = (side) => (m ? pc(side === 'Up' ? m.pUp : 1 - m.pUp) : '—');
  const book = (side) => W.books[side];
  let k = 'wait', txt = 'WAIT', sub;
  if (last?.type === 'SELL' && st.sold) {
    k = 'sell'; txt = `SELL ${last.side.toUpperCase()}`; sub = `bid ${cents(book(last.side).bestBid)} · stop hit · fair ${fair(last.side)}`;
  } else if (st.side) {
    const p = eng.pos, fresh = t - p.ts < 20000, s = p.side;
    k = `${fresh ? 'buy' : 'hold'}-${s.toLowerCase()}`;
    txt = `${fresh ? 'BUY' : 'HOLD'} ${s.toUpperCase()}`;
    sub = fresh ? `ask ${cents(book(s).bestAsk ?? p.ask)} · fair ${fair(s)} · rule ${p.kind}` : `bought ~${cents(p.ask)} · bid now ${cents(book(s).bestBid)} · fair ${fair(s)}`;
  } else {
    const e = sideEdges(c), best = ['Up', 'Down'].filter((x) => fin(e[x].edge) && e[x].edge >= cfg.gapPts).sort((a, b) => e[b].edge - e[a].edge)[0];
    sub = `${sigHint(t)}${best ? ` · ⚑ ${best} looks ${e[best].edge.toFixed(0)} pts cheap` : ''}`;
  }
  $('bn-text').textContent = txt; $('bn-sub').textContent = `${sub}`;
  $('banner').className = `bv-banner ${k}`;
}

function sigHint(t) {
  if (IV !== '5m') return 'no buy rule for 15-minute windows · see Likely';
  const el = (t - W.start * 1000) / 1000;
  if (el < 1) return 'watching the open';
  if (el <= 20) return 'watching the open (S1)';
  if (el < 120) return `next check in ${mmss(120 - el)}`;
  if (el <= 270) return 'watching for a late favourite (S2)';
  return 'no more entries this window';
}

// ---------------- gap log: did the cheaper side win? ----------------
function recordFlag(g, c) {
  gapLog.push({ start: W.start, t: c.t, gap: +g.gap.toFixed(1), cheaper: g.cheaper, polyUp: c.polyUp, pUp: c.mWeb.pUp, left: Math.round(c.left), strike: W.tracker.strike, winner: null });
  while (gapLog.length > 500) gapLog.shift();
  saveLog();
}
// Settled by the Chainlink tick at or just before the close, as seen here. Polymarket's own result
// can differ on a tie or a late tick; a window without a tick within 5 s of the close is not called.
function settle(w) {
  const endMs = w.end * 1000, last = priceAt(cl.ticks(), endMs);
  if (!last || endMs - last.ts > 5000) return;
  // both venues settle on the average of the last 60 s, so ours is the Chainlink average of that minute
  const avg = twap(cl.ticks(), endMs - MODEL_DEFAULTS.avgSec * 1000, endMs) ?? last.price;
  const winner = avg >= w.strike ? 'Up' : 'Down';
  mgOurs.set(w.start, winner);
  const mk = { time: w.end - cSec(), position: 'belowBar', // below: the next start marker sits above the bar 5 s later color: winner === 'Up' ? TV.up : TV.down,
    shape: 'circle', size: 1, text: `${hhmm(endMs)} close ${usd(avg, 2)} ${winner.toUpperCase()} …` };
  addMarker(mk, true);
  officialResult(w, mk, winner);
  for (const r of gapLog) if (r.start === w.start && r.winner === null) r.winner = winner;
  saveLog();
}
// Polymarket US publishes the official start and close (BRTI, 60-second averages) a few seconds after
// the window: the close marker then shows the app's number and whether our call matched it.
async function officialResult(w, mk, ours) {
  const base = mk.text.replace(/ …$/, '');
  for (let i = 0; i < 24; i++) {
    await new Promise((res) => setTimeout(res, 5000));
    try {
      const u = await api.usMarket(coin, w.start, undefined, IV);
      if (u?.settle && u.target) {
        const off = u.settle >= u.target ? 'Up' : 'Down';
        mk.text = `${hhmm(w.end * 1000)} close app ${usd(u.settle, 2)} ${off.toUpperCase()} ${off === ours ? '✓' : `✗ (we said ${ours})`}`;
        mk.color = off === 'Up' ? TV.up : TV.down; refreshMarkers(); return;
      }
    } catch {}
  }
  mk.text = `${base} (no official result yet)`; refreshMarkers();
}
// The open marker: the app's official start price, and how far our Chainlink start is from it.
function paintOpenMarker() {
  const mk = W.openMk, tgt = W.us?.target, K = W.tracker?.strike;
  if (!mk || !fin(tgt)) return;
  const d = fin(K) ? K - tgt : null;
  const t = `${hhmm(W.start * 1000)} start app ${usd(tgt, 2)} ✓${fin(d) ? ` · ours ${d >= 0 ? '+' : '−'}${Math.abs(d).toFixed(0)}` : ''}`;
  if (mk.text !== t) { mk.text = t; refreshMarkers(); }
}
const refreshMarkers = () => setPriceMarkers();

const saveLog = () => { try { localStorage.setItem(LOG_KEY, JSON.stringify(gapLog)); } catch {} };
function paintLog() {
  const done = gapLog.filter((r) => r.winner);
  const first = new Map(); for (const r of done) if (!first.has(r.start)) first.set(r.start, r); // one flag per window: the first
  const rows = [...first.values()], won = rows.filter((r) => r.cheaper === r.winner).length;
  $('t-log').textContent = rows.length ? `${won} of ${rows.length} windows` : 'none settled yet';
  $('t-log-sub').textContent = rows.length ? `cheaper side won ${pc(won / rows.length)} · this phone only, small sample` : `${gapLog.filter((r) => !r.winner).length} open`;
}

// ---------------- alerts ----------------
let audio;
function alertUser(text, freq) {
  const t = document.createElement('div'); t.className = 'toast hit'; t.textContent = text;
  $('toasts').append(t); setTimeout(() => t.remove(), 8000);
  if (!cfg.sound) return;
  try { navigator.vibrate?.(120); } catch {}
  try {
    audio ||= new AudioContext();
    const o = audio.createOscillator(), gn = audio.createGain();
    o.frequency.value = freq; gn.gain.setValueAtTime(0.12, audio.currentTime); gn.gain.exponentialRampToValueAtTime(0.001, audio.currentTime + 0.3);
    o.connect(gn).connect(audio.destination); o.start(); o.stop(audio.currentTime + 0.3);
  } catch {}
}

// ---------------- controls ----------------
$('coin').value = coin;
$('coin').addEventListener('change', () => { const u = new URL(location.href); u.searchParams.set('coin', $('coin').value); location.href = u; });
$('title').textContent = `${coinName(coin)} ${IV}`;
document.title = `${coin.toUpperCase()} ${IV} window`;
$('iv-15m').classList.toggle('on', IV === '15m'); $('iv-5m').classList.toggle('on', IV === '5m');
for (const v of ['5m', '15m']) $(`iv-${v}`).addEventListener('click', () => { if (v === IV) return; const u = new URL(location.href); if (v === '5m') u.searchParams.delete('iv'); else u.searchParams.set('iv', v); location.href = u; });
const setTab = (which) => { // 'chart' | 'odds' | 'rec' | 'jrn' (true/false = odds/chart, as before)
  const tab = which === true ? 'odds' : which === false ? 'chart' : which;
  const odds = tab === 'odds', rec = tab === 'rec', jrn = tab === 'jrn';
  document.body.classList.toggle('odds', odds); $('oddsview').hidden = !odds;
  document.body.classList.toggle('rec', rec || jrn); $('recview').hidden = !rec; $('jrnview').hidden = !jrn; // 'rec' hides the chart for both
  for (const t of ['chart', 'odds', 'rec', 'jrn']) $(`tab-${t}`).classList.toggle('on', t === tab);
  cfg.tab = tab; saveCfg();
  if (odds) { try { oChart.timeScale().setVisibleRange({ from: W.start - 60, to: W.end + 5 }); } catch {} queue(); }
  if (rec) loadRecord();
  if (jrn) loadJournal();
};
$('tab-chart').addEventListener('click', () => setTab('chart'));
$('tab-odds').addEventListener('click', () => setTab('odds'));
$('tab-rec').addEventListener('click', () => setTab('rec'));
$('tab-jrn').addEventListener('click', () => setTab('jrn'));
document.body.classList.toggle('iv15', IV === '15m');

// ---------------- Record tab: the server's scored predictions, 5m and 15m (predlog.py) ----------------
const REC = { by: 'windows', data: {} };
const when = (sec, by) => {
  const d = new Date(sec * 1000);
  const tm = d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
  if (by === 'windows' || by === 'hour') return `${d.toLocaleDateString([], { weekday: 'short' })} ${tm}`;
  if (by === 'six') return `${d.toLocaleDateString([], { month: 'short', day: 'numeric' })} ${tm}`;
  return d.toLocaleDateString([], { weekday: 'short', month: 'short', day: 'numeric' });
};
const pcts = (xs) => xs.map((x) => (x == null ? '—' : `${Math.round(x)}`)).join(' · ');
const marks = (ps, winner) => ps.map((p) => (p == null || p === 0.5 ? '·' : (p > 0.5 ? 'Up' : 'Down') === winner ? '<b class="hit">✓</b>' : '<b class="miss">✗</b>')).join('');
function paintRecord(iv) {
  const el = $(`rec-${iv}`), d = REC.data[iv];
  if (!d) { el.innerHTML = `<h3>${iv} windows</h3><div class="head">${REC.err?.[iv] || 'loading…'}</div>`; return; }
  const cpm = d.checkpoints.map((c) => `${c / 60}m`).join(' · '), a = d.all;
  const head = a.n ? `Model picked the winner <b>${pcts(a.model)}%</b> of ${a.n} windows (at ${cpm}). Polymarket's favourite: ${pcts(a.poly)}%.${iv === '15m' && a.kalshi_same[1] ? ` Kalshi had the same result in ${a.kalshi_same[0]} of ${a.kalshi_same[1]}.` : ''}` : 'No scored windows yet. The first one lands a few minutes after a window closes.';
  let rows;
  if (REC.by === 'windows') {
    rows = `<tr><th>Window</th><th>Result</th><th>Model ${cpm}</th><th>Polymarket</th></tr>` + d.windows.map((w) => `<tr><td>${when(w.start, 'windows')}</td><td class="${w.winner === 'Up' ? 'up' : 'down'}">${w.winner.toUpperCase()}${iv === '15m' && w.kalshi && w.kalshi !== w.winner ? ' (Kalshi ' + w.kalshi + ')' : ''}</td><td>${marks(w.pUp, w.winner)}</td><td>${marks(w.poly, w.winner)}</td></tr>`).join('');
  } else {
    rows = `<tr><th>From</th><th>n</th><th>Model %</th><th>Polymarket %</th></tr>` + d[REC.by].map((b) => `<tr><td>${when(b.start, REC.by)}</td><td>${b.n}</td><td>${pcts(b.model)}</td><td>${pcts(b.poly)}</td></tr>`).join('');
  }
  const ps = Object.values(d.patterns || {}).filter((x) => x.n > 0);
  const pt = ps.length ? `<table class="pt"><tr><th>Pattern</th><th>n</th><th>Its side won</th><th>Model</th><th>Polymarket</th><th>In Likely?</th></tr>${ps.map((x) => `<tr><td>${x.label} ${x.dir === 'Up' ? '↑' : '↓'}</td><td>${x.n}</td><td>${x.hit ?? '—'}%</td><td>${x.model ?? '—'}%</td><td>${x.poly ?? '—'}%</td><td>${x.active ? `yes (${x.w > 0 ? '+' : ''}${x.w})` : x.n < (PAT.minN || 100) ? `not yet (${x.n}/${PAT.minN || 100})` : 'no: adds nothing'}</td></tr>`).join('')}</table>` : '<div class="head">No chart patterns scored yet.</div>';
  const fc = d.forecasts || {}, fl = (r, what) => (r?.called ? `${what}: picked the winner <b>${r.hit}%</b> of ${r.called} (Brier ${r.brier}, a coin flip is 0.25)` : `${what}: not scored yet`);
  const fch = `<div class="head">${fl(fc.pre, 'Next-window call (made before it opened)')}<br>${fl(fc.open, 'Whole-window call at the open')}</div>`;
  el.innerHTML = `<h3>${iv} windows</h3><div class="head">${head}</div>${fch}<table>${rows}</table><h4>Chart patterns</h4>${pt}`;
}
// ---------------- Alerts card (alerts.py): phone pushes through ntfy, each one scored on the result ----------------
const acents = (x) => (x == null ? '—' : `${x >= 0 ? '+' : '−'}${Math.abs(x * 100).toFixed(1)}c`);
function paintAlerts(d, err) {
  const el = $('rec-alerts'); if (!el) return;
  if (!d) { el.innerHTML = `<h3>Phone alerts</h3><div class="head">${err || 'loading…'}</div>`; return; }
  const s = d.settings, e5 = d.edge_5m, e15 = d.edge_15m, g = d.gap_15m;
  const edgeLine = (e, iv) => (e.n ? `${iv}: ${e.won} of ${e.n} won, ${acents(e.avg_pnl_per_1)} per $1 on average (${e.sum_pnl_per_1 >= 0 ? '+' : ''}$${e.sum_pnl_per_1} on $1 each)` : `${iv}: none scored yet`);
  const rows = (d.recent || []).map((r) => {
    const res = r.winner == null ? (r.unscored ? 'no result' : 'waiting') : r.type === 'edge' ? (r.won ? `<b class="hit">won ${acents(r.pnl_per_1)}</b>` : '<b class="miss">lost −100c</b>') : `<b class="${r.pnl_pair >= 0 ? 'hit' : 'miss'}">${acents(r.pnl_pair)}</b>${r.same ? '' : ' (venues split)'}`;
    const what = r.type === 'edge' ? `${r.iv} ${r.side.toUpperCase()} at ${Math.round(r.px * 100)}c, model ${Math.round(r.fair * 100)}% (+${r.pts} pts)` : `15m gap: Up on ${r.up_on === 'kalshi' ? 'Kalshi' : 'app'} ${Math.round(r.up_px * 100)}c + Down ${Math.round(r.down_px * 100)}c, ${acents(r.profit)} after fees`;
    return `<tr><td>${when(r.t, 'windows')}</td><td>${what}</td><td>${res}</td><td>${r.push === 'sent' ? '📲' : r.push || ''}</td></tr>`;
  }).join('');
  el.innerHTML = `<h3>Phone alerts</h3>
    <div class="head">Get them on your iPhone: install the free <b>ntfy</b> app, tap +, and subscribe to <b class="sel">${d.topic}</b> (server ntfy.sh). Then press Test.</div>
    <div class="al-ctl"><label><input type="checkbox" id="al-edge" ${s.edge_on ? 'checked' : ''}> Model vs app ≥ <input id="al-pts" type="number" min="2" max="30" step="1" value="${s.edge_pts}"> pts</label>
    <label><input type="checkbox" id="al-gap" ${s.gap_on ? 'checked' : ''}> Kalshi vs app gap (15m) ≥ ${s.gap_cents}c after fees</label>
    <button id="al-test">Test</button> <small id="al-msg">${d.pushed_today} of ${d.push_cap} pushes today${d.last_err ? ` · last error: ${d.last_err}` : ''}</small></div>
    <div class="head"><b>Model edge</b>, if you bought $1 at the app's ask each time: ${edgeLine(e5, '5m')}; ${edgeLine(e15, '15m')}.<br><b>Kalshi gap</b>: ${g.n ? `${g.n} pairs, ${acents(g.avg_pnl_pair)} each on average, venues agreed ${g.same} of ${g.n}` : 'none scored yet'}. Last ${d.days} days. Fees are estimates.</div>
    <table><tr><th>When</th><th>Alert</th><th>Result</th><th></th></tr>${rows || '<tr><td colspan="4">No alerts yet.</td></tr>'}</table>`;
  const post = async (path, body) => { const r = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Desk': '1' }, body: JSON.stringify(body) }); return r.ok ? r.json() : null; };
  const save = async () => { await post('/api/alerts/settings', { edge_on: $('al-edge').checked, gap_on: $('al-gap').checked, edge_pts: parseFloat($('al-pts').value) || 5 }); loadAlerts(); };
  for (const id of ['al-edge', 'al-gap', 'al-pts']) $(id).addEventListener('change', save);
  $('al-test').addEventListener('click', async () => { const r = await post('/api/alerts/test', {}); $('al-msg').textContent = r?.push === 'sent' ? 'Sent. Check your phone.' : `Not sent: ${r?.push || 'server error'}`; });
}
async function loadAlerts() {
  try { const r = await fetch('/api/alerts', { cache: 'no-store' }); if (r.ok) paintAlerts(await r.json()); else paintAlerts(null, `alerts are not running on this server (${r.status})`); } catch { paintAlerts(null, 'server unreachable'); }
}
async function loadRecord() {
  if (!document.activeElement?.closest?.('#rec-alerts')) loadAlerts();
  for (const iv of ['5m', '15m']) {
    try { const r = await fetch(`/api/preds?iv=${iv}`, { cache: 'no-store' }); if (r.ok) { REC.data[iv] = await r.json(); } else (REC.err ||= {})[iv] = `no record on this server yet (${r.status})`; } catch { (REC.err ||= {})[iv] = 'server unreachable'; }
    paintRecord(iv);
  }
}
for (const b of document.querySelectorAll('.rec-pick button')) b.addEventListener('click', () => {
  REC.by = b.dataset.by; for (const x of document.querySelectorAll('.rec-pick button')) x.classList.toggle('on', x === b);
  paintRecord('5m'); paintRecord('15m');
});
setInterval(() => { if (cfg.tab === 'rec' && !document.hidden) loadRecord(); }, 30000);

// ---------------- Journal tab: every bet, real and paper, with stats (journal.py) ----------------
// the owner, 2026-11-19: log every bet with entry, exit and P&L, so we can see where he actually wins and loses.
const JRN = { book: 'all', by: 'bets', show: 'all', data: null, err: null };
const money = (x) => (fin(x) ? `${x >= 0 ? '+' : '−'}${usd(Math.abs(x), 2)}` : '—');
const pnlCls = (x) => (fin(x) ? (x > 0 ? 'up' : x < 0 ? 'down' : '') : '');
const STRAT = { manual: 'Buttons', martingale: 'Martingale', follow: 'Follow', peak: 'Peak fade', app: 'Phone app' };
const hourLbl = (h) => `${((+h + 11) % 12) + 1} ${+h < 12 ? 'AM' : 'PM'}`;
function aggRow(label, a) {
  return `<tr><td>${label}</td><td>${a.bets}${a.open ? ` <span class="muted">+${a.open} open</span>` : ''}</td><td>${a.win_pct ?? '—'}${a.win_pct != null ? '%' : ''}</td><td>${usd(a.staked, 2)}</td><td class="${pnlCls(a.pnl)}">${money(a.pnl)}</td><td>${a.roi_pct ?? '—'}${a.roi_pct != null ? '%' : ''}</td><td>${a.avg_edge ?? '—'}</td></tr>`;
}
const aggHead = (k) => `<tr><th>${k}</th><th>Bets</th><th>Won</th><th>Staked</th><th>P&amp;L</th><th>Return</th><th>Edge pt</th></tr>`;
// what the page showed at the tap: time left, BTC vs the strike, and the Up price's move over the last 10 s
const tapNote = (c, lbl) => {
  if (!c || !fin(c.secs_left)) return '';
  const m = Math.floor(Math.max(0, c.secs_left) / 60), sec = Math.round(Math.max(0, c.secs_left) % 60);
  const bits = [`${m}:${String(sec).padStart(2, '0')} left`];
  if (fin(c.dist)) bits.push(`${c.dist >= 0 ? '+' : '−'}$${Math.abs(c.dist).toFixed(0)} vs strike`);
  if (fin(c.mom10)) bits.push(`odds ${c.mom10 >= 0 ? '+' : ''}${c.mom10.toFixed(0)}/10s`);
  return `<br><span class="muted">${lbl}: ${bits.join(' · ')}</span>`;
};
function paintJournal() {
  const el = $('jrn-body'), d = JRN.data;
  if (!d) { el.innerHTML = `<div class="head">${JRN.err || 'loading…'}</div>`; return; }
  const a = d.stats.all, t = d.today;
  let h = `<div class="head">${a.bets ? `<b class="${pnlCls(a.pnl)}">${money(a.pnl)}</b> on ${a.bets} settled bets in the last ${d.days} days · won ${a.win_pct}% · staked ${usd(a.staked, 2)}${a.open ? ` · ${a.open} still open` : ''}` : 'No settled bets yet. Every Buy, Sell and martingale bet from this page lands here, and positions bought in the phone app too while your key is saved.'}</div>`;
  h += `<div class="head">Today (Chicago): real <b class="${pnlCls(t.real.pnl)}">${money(t.real.pnl)}</b>${t.real.locked ? ' 🔒' : ''} · paper <b class="${pnlCls(t.paper.pnl)}">${money(t.paper.pnl)}</b>${t.paper.locked ? ' 🔒' : ''}${t.limit > 0 ? ` · daily loss limit ${usd(t.limit, 0)}` : ' · no daily loss limit'}</div>`;
  if (JRN.by === 'bets') {
    // the owner, 2026-11-20: "make a list of all the trades using this like all the profitable trades" (Follow / Profitable)
    const sh = JRN.show, list = d.bets.filter((b) => (!sh.startsWith('follow') || b.strategy === 'follow') && (!sh.endsWith('wins') || b.pnl > 0));
    if (sh !== 'all') {
      const st = list.filter((b) => fin(b.pnl)), pnl = st.reduce((x, b) => x + b.pnl, 0), cost = st.reduce((x, b) => x + (b.buy_usd || 0), 0);
      const name = { follow: 'Follow trades', wins: 'Profitable trades', 'follow-wins': 'Profitable Follow trades' }[sh];
      h += `<div class="head">${name}: <b>${list.length}</b>${st.length ? ` · P&amp;L <b class="${pnlCls(pnl)}">${money(pnl)}</b> on ${usd(cost, 2)} staked` : ''}${sh === 'follow' && st.length ? ` · won ${Math.round((100 * st.filter((b) => b.pnl > 0).length) / st.length)}%` : ''}</div>`;
    }
    h += `<table><tr><th>When</th><th>Bet</th><th>Entry</th><th>Model</th><th>Exit</th><th>P&amp;L</th></tr>` + list.map((b) => {
      const tm = new Date((b.first_at || b.start) * 1000), S = b.side.toUpperCase();
      const st = b.status === 'open' ? 'open' : b.status === 'waiting' ? 'result…' : b.status.startsWith('sold') ? `sold ${cents(b.exit)}` : b.status === 'won' ? 'won $1' : 'lost $0';
      return `<tr><td>${tm.toLocaleDateString([], { weekday: 'short' })} ${tm.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })}</td>`
        + `<td class="${b.side === 'Up' ? 'up' : 'down'}">${S} ${b.iv} · ${(b.strategies?.length ? b.strategies : [b.strategy]).map((x) => STRAT[x] || x).join(' + ')}${b.book === 'paper' ? ' <span class="muted">paper</span>' : ''}${b.approx ? ' <span class="muted">≈</span>' : ''}${tapNote(b.entry_ctx, 'in')}${tapNote(b.exit_ctx, 'out')}</td>`
        + `<td>${fin(b.buy_usd) ? usd(b.buy_usd, 2) : '?'} @ ${cents(b.entry)}${fin(b.price) && fin(b.entry) && Math.abs(b.price - b.entry) >= 0.005 ? ` <span class="muted">(ask ${cents(b.price)})</span>` : ''}</td>`
        + `<td>${fin(b.model_p) ? `${Math.round(b.model_p * 100)}%${fin(b.edge) ? ` <span class="${pnlCls(b.edge)}">${b.edge > 0 ? '+' : ''}${b.edge}</span>` : ''}` : '—'}</td>`
        + `<td>${st}</td><td class="${pnlCls(b.pnl)}">${money(b.pnl)}</td></tr>`;
    }).join('') + (list.length ? '' : `<tr><td colspan="6">${JRN.show.startsWith('follow') ? 'No Follow trades yet. Hold a FOLLOW button on the Chart tab to make one.' : 'Nothing here yet.'}</td></tr>`) + '</table>';
    h += '<p class="muted"><a href="/api/journal/fills?days=30&format=csv" download>Download every fill with its tap notes (CSV)</a></p>';
    if (d.bets.some((b) => b.approx)) h += '<p class="muted">≈ a phone-app bet sold before the close: the shares are seen, the sale price is not, so it has no P&amp;L.</p>';
  } else {
    const g = { day: d.stats.by_day, hour: d.stats.by_hour, strategy: d.stats.by_strategy, market: { ...d.stats.by_iv, ...Object.fromEntries(Object.entries(d.stats.by_side).map(([k, v]) => [k === 'Up' ? 'Up bets' : 'Down bets', v])) } }[JRN.by];
    const lbl = { day: (k) => new Date(`${k}T12:00:00`).toLocaleDateString([], { weekday: 'short', month: 'short', day: 'numeric' }), hour: (k) => `${hourLbl(k)} CT`, strategy: (k) => STRAT[k] || k, market: (k) => k }[JRN.by];
    const keys = Object.keys(g || {});
    h += keys.length ? `<table>${aggHead({ day: 'Day', hour: 'Hour', strategy: 'Strategy', market: 'Market' }[JRN.by])}${keys.map((k) => aggRow(lbl(k), g[k])).join('')}</table>` : '<div class="head">Nothing yet.</div>';
    h += '<p class="muted">Edge pt = the model\'s chance minus the price paid, in points, at the tap. Hours are Chicago time, by when the bet was placed.</p>';
  }
  el.innerHTML = h;
}
async function loadJournal() {
  try { const r = await fetch(`/api/journal?book=${JRN.book}&days=30`, { cache: 'no-store' }); if (r.ok) { JRN.data = await r.json(); JRN.err = null; } else JRN.err = `no journal on this server yet (${r.status})`; } catch { JRN.err = 'server unreachable'; }
  paintJournal();
}
for (const b of document.querySelectorAll('.jrn-show button')) b.addEventListener('click', () => { JRN.show = b.dataset.show; JRN.by = 'bets'; for (const x of document.querySelectorAll('.jrn-show button')) x.classList.toggle('on', x === b); for (const x of document.querySelectorAll('.jrn-by button')) x.classList.toggle('on', x.dataset.by === 'bets'); paintJournal(); });
for (const b of document.querySelectorAll('.jrn-by button')) b.addEventListener('click', () => { JRN.by = b.dataset.by; for (const x of document.querySelectorAll('.jrn-by button')) x.classList.toggle('on', x === b); paintJournal(); });
for (const b of document.querySelectorAll('.jrn-book button')) b.addEventListener('click', () => { JRN.book = b.dataset.book; for (const x of document.querySelectorAll('.jrn-book button')) x.classList.toggle('on', x === b); loadJournal(); });
setInterval(() => { if (cfg.tab === 'jrn' && !document.hidden) loadJournal(); }, 20000);
const setSimple = (on) => { document.body.classList.toggle('simple', on); for (const x of [sTwap, sU2, sD2]) x.applyOptions({ visible: !on }); drawLevels(); $('details').classList.toggle('on', !on); $('details').textContent = on ? 'Details' : 'Simple'; };
setSimple(cfg.simple !== false);
$('details').addEventListener('click', () => { cfg.simple = !document.body.classList.contains('simple'); saveCfg(); setSimple(cfg.simple); });
$('keybtn').addEventListener('click', () => { $('key').hidden = false; });
$('build').textContent = `version ${BUILD} · clock: ${CLOCK.src}${CLOCK.offset ? ` (${(CLOCK.offset / 1000).toFixed(1)} s)` : ''}`;
$('keybtn').addEventListener('click', () => { $('build').textContent = `version ${BUILD} · clock: ${CLOCK.src}${CLOCK.offset ? ` (phone off by ${(-CLOCK.offset / 1000).toFixed(1)} s, corrected)` : ' (phone clock correct)'}`; });
$('keyclose').addEventListener('click', () => { $('key').hidden = true; });
$('key').addEventListener('click', (e) => { if (e.target.id === 'key') $('key').hidden = true; });
$('more').addEventListener('click', () => { const tb = $('table'); tb.classList.toggle('open'); $('more').textContent = tb.classList.contains('open') ? 'Less' : 'More'; });
$('sound').checked = cfg.sound; $('sound').addEventListener('change', () => { cfg.sound = $('sound').checked; saveCfg(); });
$('carry').value = cfg.carry; $('carry').addEventListener('change', () => { const v = parseFloat($('carry').value); if (v >= 0 && v <= 1) { cfg.carry = v; saveCfg(); queue(); } });
$('gappts').value = cfg.gapPts; $('gappts').addEventListener('change', () => { const v = parseFloat($('gappts').value); if (v > 0) { cfg.gapPts = v; saveCfg(); queue(); } });
$('clearlog').addEventListener('click', () => { gapLog = []; saveLog(); queue(); });
$('full').href = `index.html?market=${slugFor(coin, IV)}&tf=tick`;

// ---------------- clock ----------------
function tickClock() {
  const ws = windowStart(Math.floor(now() / 1000), SEC);
  if (ws !== W.start) openWindow(ws);
  if (now() - sigAt > 60000) refreshSigma();
  queue();
}
// ---------------- scroll and zoom bars (the owner, 2026-11-19: "add like scrolls on the bottom and the top of the chart") ----------------
const view = { follow: true, dragging: false, w: null, ph: null }; // w: his time zoom (s), ph: his price zoom (half-height, $); null = fit
// his zoom is never reset (the owner, 2026-11-19: "i dont want the zoom to be reset"): kept across windows, Live and reloads
const ZOOM_KEY = `polychart.btcview.zoom.v1.${IV}`;
try { const z = JSON.parse(localStorage.getItem(ZOOM_KEY) || 'null'); if (z) { view.w = z.w ?? null; view.ph = z.ph ?? null; } } catch {}
const saveZoom = () => { try { localStorage.setItem(ZOOM_KEY, JSON.stringify({ w: view.w, ph: view.ph })); } catch {} };
const ts = chart.timeScale();
const dataLo = () => Math.min(perSec.price[0]?.time ?? Infinity, W.start - 150);
const dataHi = () => W.start + SEC + 5;
function liveView(start = W.start) {
  view.follow = true;
  const w = view.w ?? SEC + 155, to = followTo(w);
  try { ts.setVisibleRange({ from: to - w, to }); } catch {}
}
// follow (the owner, 2026-11-19: "can we do the chart function to just follow it its hard to follow when youre zoomed in"):
// zoomed in on time, the right edge rides just ahead of now instead of sitting at the window's end; zoomed in on price,
// the live price stays centred. Dragging back in time stops it; ● Live (or L) turns it back on.
const nowSec = () => now() / 1000;
const followTo = (w) => (w >= SEC ? dataHi() : Math.min(dataHi(), nowSec() + Math.max(5, 0.15 * w)));
const livePx = () => LIVE.pts[LIVE.pts.length - 1]?.value ?? perSec.price[perSec.price.length - 1]?.close;
function followTick() {
  if (!view.follow || view.dragging || cfg.tab !== 'chart' && cfg.tab) return;
  const r = ts.getVisibleRange(); if (!r) return;
  const w = r.to - r.from, to = followTo(w);
  if (Math.abs(r.to - to) > 0.5) try { ts.setVisibleRange({ from: to - w, to }); } catch {} // slide, never resize: his zoom stays
  if ($('pz-in').classList.contains('on')) {
    const p = livePx(); let pr = null; try { pr = pscale().getVisibleRange(); } catch {}
    if (p && pr) { const h = !view.phDone && view.ph ? view.ph : (pr.to - pr.from) / 2, c = (pr.from + pr.to) / 2; view.phDone = true; if (Math.abs(p - c) > h * 0.02 || Math.abs((pr.to - pr.from) / 2 - h) > 0.5) try { pscale().setVisibleRange({ from: p - h, to: p + h }); } catch {} }
  }
}
setInterval(followTick, 250);
function showRange(from, to, lo = dataLo()) {
  const hi = dataHi(), w = to - from;
  if (to > hi) { to = hi; from = hi - w; }
  if (from < lo) { from = lo; to = Math.min(hi, lo + w); }
  try { ts.setVisibleRange({ from, to }); } catch {}
}
function paintScroll() {
  const r = ts.getVisibleRange(); if (!r) return;
  const lo = dataLo(), hi = dataHi(), w = r.to - r.from, span = hi - lo - w;
  view.follow = r.to >= followTo(w) - Math.max(3, 0.05 * w);
  if (!view.dragging) $('sc-range').value = span > 0 ? Math.round(Math.max(0, Math.min(1, (r.to - lo - w) / span)) * 1000) : 1000;
  $('sc-live').classList.toggle('on', view.follow);
  $('sc-at').textContent = view.follow ? 'live' : `${hhmm(r.to * 1000)}`;
  const mins = Math.round(w / 60);
  for (const b of document.querySelectorAll('#zoombar .zb[data-min]')) b.classList.toggle('on', +b.dataset.min === mins || (b.dataset.min === '0' && w >= hi - lo - 5 && ![5, 15, 30].includes(mins)));
}
ts.subscribeVisibleTimeRangeChange(() => paintScroll());
$('sc-range').addEventListener('input', () => {
  view.dragging = true;
  const r = ts.getVisibleRange(); if (!r) return;
  const lo = dataLo(), hi = dataHi(), w = Math.min(r.to - r.from, hi - lo), to = lo + w + (+$('sc-range').value / 1000) * (hi - lo - w);
  showRange(to - w, to);
});
$('sc-range').addEventListener('change', () => { view.dragging = false; paintScroll(); });
const nudge = (dir) => { const r = ts.getVisibleRange(); if (r) { const w = r.to - r.from, d = dir * w / 2; showRange(r.from + d, r.to + d); } };
$('sc-back').addEventListener('click', () => nudge(-1));
$('sc-fwd').addEventListener('click', () => nudge(1));
$('sc-live').addEventListener('click', () => liveView()); // back to now, his zoom kept
// zoom (the owner, 2026-11-19: "can you add a zoom in and zoom out"): + / − on time below the chart, ↕+ / ↕− on price above it
function zoomTime(f) {
  const r = ts.getVisibleRange(); if (!r) return;
  const lo = Math.min(dataLo(), view.axisFrom ?? Infinity), hi = dataHi(), w = Math.max(30, Math.min((r.to - r.from) * f, hi - lo)), to = view.follow ? followTo(w) : r.to;
  showRange(to - w, to, lo); // zooming out may show the empty run-up before the data
  view.w = w; saveZoom();
}
$('tz-in').addEventListener('click', () => zoomTime(0.5));
$('tz-out').addEventListener('click', () => zoomTime(2));
const pscale = () => sPrice.priceScale();
function priceAuto() { view.ph = null; saveZoom(); try { pscale().setAutoScale(true); } catch {} $('pz-in').classList.remove('on'); $('pz-out').classList.remove('on'); }
function zoomPrice(f) {
  let r = null; try { r = pscale().getVisibleRange(); } catch {}
  if (!r) return;
  const c = view.follow && livePx() ? livePx() : (r.from + r.to) / 2, h = Math.max(1, ((r.to - r.from) / 2) * f);
  try { pscale().setVisibleRange({ from: c - h, to: c + h }); } catch {}
  $('pz-in').classList.add('on'); $('pz-out').classList.add('on');
  view.ph = h; saveZoom();
}
if (view.ph) { $('pz-in').classList.add('on'); $('pz-out').classList.add('on'); } // his price zoom from before the reload
// a pinch, wheel or drag on the price axis is a zoom too: remember it the same way
function rememberGesture() {
  setTimeout(() => {
    const r = ts.getVisibleRange(); if (r && view.follow) { const w = r.to - r.from; if (!view.w || Math.abs(w - view.w) > 2) { view.w = w; saveZoom(); } }
    let auto = true; try { auto = pscale().options().autoScale; } catch {}
    if (!auto) { let pr = null; try { pr = pscale().getVisibleRange(); } catch {} if (pr) { view.ph = (pr.to - pr.from) / 2; saveZoom(); $('pz-in').classList.add('on'); $('pz-out').classList.add('on'); } }
  }, 60);
}
for (const ev of ['wheel', 'pointerup', 'touchend']) $('chart').addEventListener(ev, rememberGesture, { passive: true });
$('pz-in').addEventListener('click', () => zoomPrice(0.6));
$('pz-out').addEventListener('click', () => zoomPrice(1 / 0.6));
$('pz-in').addEventListener('dblclick', priceAuto); $('pz-out').addEventListener('dblclick', priceAuto);
// keyboard (the owner, 2026-11-19: "or better yet we can also on keyboard too"): + − time, ↑ ↓ price, ← → scroll, L live, 0 reset zoom
document.addEventListener('keydown', (e) => {
  if (e.metaKey || e.ctrlKey || e.altKey || /^(INPUT|TEXTAREA|SELECT)$/.test(e.target?.tagName || '') || document.body.classList.contains('rec')) return;
  const plus = e.code === 'Equal' || e.code === 'NumpadAdd' || e.key === '+', minus = e.code === 'Minus' || e.code === 'NumpadSubtract' || e.key === '-';
  let done = true;
  if (plus) zoomTime(0.5); // + is Shift+= on a laptop, so Shift can't also mean price: price is ↑ ↓
  else if (minus) zoomTime(2);
  else if (e.key === 'ArrowUp') zoomPrice(0.6);
  else if (e.key === 'ArrowDown') zoomPrice(1 / 0.6);
  else if (e.key === 'ArrowLeft') nudge(-1);
  else if (e.key === 'ArrowRight') nudge(1);
  else if (e.key === 'l' || e.key === 'L') liveView();
  else if (e.key === '0') { view.w = null; priceAuto(); liveView(); } // the one reset: fit the whole window
  else if (e.key === 'f' || e.key === 'F') toggleMax();
  else done = false;
  if (done) e.preventDefault();
});
for (const b of document.querySelectorAll('#zoombar .zb[data-min]')) b.addEventListener('click', () => {
  const lo = dataLo(), hi = dataHi(), r = ts.getVisibleRange(), w = +b.dataset.min ? +b.dataset.min * 60 : hi - lo;
  const to = view.follow || !r ? followTo(w) : r.to;
  showRange(to - w, to);
  view.w = +b.dataset.min ? w : null; saveZoom();
});

// ---------------- chart size (the owner, 2026-11-20: "can you make the window chart adjustable by size") ----------------
// drag the bar under the chart; ⤢ (or F) makes it fill the screen. Both are kept on this device.
const SIZE_KEY = 'polychart.btcview.size.v1';
const size = (() => { try { return JSON.parse(localStorage.getItem(SIZE_KEY) || 'null') || {}; } catch { return {}; } })();
const saveSize = () => { try { localStorage.setItem(SIZE_KEY, JSON.stringify(size)); } catch {} };
function applySize() {
  const root = document.body.style;
  if (size.h) root.setProperty('--chart-h', `${Math.round(size.h)}px`); else root.removeProperty('--chart-h');
  const bars = ($('zoombar').offsetHeight || 0) + ($('indbar')?.offsetHeight || 0) + ($('chart-grip').offsetHeight || 0) + ($('scrollbar').offsetHeight || 0);
  root.setProperty('--bars-h', `${bars}px`);
  document.body.classList.toggle('chartmax', !!size.max);
  $('ch-max').classList.toggle('on', !!size.max);
  $('ch-max').textContent = size.max ? '⤡' : '⤢';
}
function toggleMax() {
  size.max = !size.max; saveSize(); applySize();
  if (size.max) $('zoombar').scrollIntoView({ block: 'start' });
}
$('ch-max').addEventListener('click', toggleMax);
{
  const grip = $('chart-grip'); let y0 = 0, h0 = 0;
  const move = (e) => {
    const h = Math.max(180, Math.min(window.innerHeight * 2, h0 + e.clientY - y0));
    size.h = h; if (size.max) size.max = false; applySize();
  };
  const up = () => { grip.classList.remove('drag'); window.removeEventListener('pointermove', move); window.removeEventListener('pointerup', up); saveSize(); };
  grip.addEventListener('pointerdown', (e) => {
    e.preventDefault(); y0 = e.clientY; h0 = $('chart-wrap').offsetHeight; grip.classList.add('drag');
    window.addEventListener('pointermove', move); window.addEventListener('pointerup', up);
  });
  grip.addEventListener('dblclick', () => { size.h = null; size.max = false; saveSize(); applySize(); });
}
applySize();
window.addEventListener('resize', applySize);

// ---------------- history: the last 15 minutes survive a reload (kept on this phone only) ----------------
const HIST_KEY = `polychart.btcview.hist.v1.${coin}${IV === '5m' ? '' : `.${IV}`}`, HIST_SEC = Math.max(15 * 60, 2 * SEC);
const keepPt = (x) => (x.value == null ? { time: x.time } : { time: x.time, value: Math.round(x.value * 100) / 100 });
function saveHist() {
  try {
    const from = Math.floor(now() / 1000) - HIST_SEC, recent = (arr) => arr.filter((x) => x.time >= from);
    localStorage.setItem(HIST_KEY, JSON.stringify({
      v: 1, saved: now(), price: TF ? recent(perSec.price) : [], tf: TF,
      raw: (() => { const out = []; let lastMs = -1e15; for (const t of RAW) if (t.ms >= from * 1000 && t.ms - lastMs >= 250) { out.push([t.ms, Math.round(t.p * 100) / 100]); lastMs = t.ms; } return out; })(),
      poly: recent(perSec.poly).map(keepPt), model: recent(perSec.model).map(keepPt), polyDn: recent(perSec.polyDn).map(keepPt), modelDn: recent(perSec.modelDn).map(keepPt), kal: recent(perSec.kal).map(keepPt),
      markers: recent(allMarkers).map(({ time, position, color, shape, size, text }) => ({ time, position, color, shape, size, text })),
      gapMarkers: recent(allGapMarkers), strikes: [...strikeSegs].filter(([st]) => st + SEC >= from),
    }));
  } catch {}
}
function restoreHist() {
  let h; try { h = JSON.parse(localStorage.getItem(HIST_KEY) || 'null'); } catch { return 0; }
  if (!h || h.v !== 1) return 0;
  const from = Math.floor(now() / 1000) - HIST_SEC, ok = (x) => x && Number.isFinite(x.time) && x.time >= from && x.time <= now() / 1000 + 5;
  const sorted = (arr) => (Array.isArray(arr) ? arr.filter(ok).sort((a, b) => a.time - b.time).filter((x, i, a) => !i || x.time > a[i - 1].time) : []);
  const raw = Array.isArray(h.raw) ? h.raw.filter((r) => Array.isArray(r) && Number.isFinite(r[0]) && Number.isFinite(r[1]) && r[0] >= from * 1000 && r[0] <= now() + 5000) : [];
  if (raw.length) {
    for (const [ms, p] of raw.sort((a, b) => a[0] - b[0])) RAW.push({ ms, p });
    const b = buildCandles(RAW, TF); perSec.price.push(...b.candles); candleSt = b.state;
  } else if ((h.tf ?? 5) === TF) perSec.price.push(...sorted(h.price).filter((c) => [c.open, c.high, c.low, c.close].every(Number.isFinite)));
  if (perSec.price.length) sPrice.setData(perSec.price.map((c) => ({ ...c })));
  for (const [k, ser] of [['poly', sPoly], ['model', sModel], ['polyDn', sPolyDn], ['modelDn', sModelDn], ['kal', sKal]]) {
    perSec[k].push(...sorted(h[k]));
    ser.setData(perSec[k].map((x) => ({ ...x })));
    for (const m of mirrors(ser)) m.setData(perSec[k].map((x) => ({ ...x })));
  }
  allMarkers.push(...sorted(h.markers).filter((m) => typeof m.text === 'string'));
  allGapMarkers.push(...sorted(h.gapMarkers));
  refreshMarkers(); gapMarkers.setMarkers(allGapMarkers.filter((x) => perSec.poly.length && x.time >= perSec.poly[0].time));
  for (const [st, K] of Array.isArray(h.strikes) ? h.strikes : []) if (Number.isFinite(st) && K > 0) strikeSegs.set(st, K);
  drawStrikeSegs();
  return perSec.price.length;
}
const restored = restoreHist();
for (const b of document.querySelectorAll('#tfbar .zb')) b.addEventListener('click', () => setTimeframe(+b.dataset.tf));
chart.applyOptions({ timeScale: { secondsVisible: TF < 60 } });
paintTf();
setInterval(saveHist, 5000);
addEventListener('pagehide', saveHist);
document.addEventListener('visibilitychange', () => { if (document.hidden) saveHist(); });

cl.subscribe(`${coin}/usd`);
openCoinbase();
if (cfg.tab === 'odds' || cfg.tab === 'rec' || cfg.tab === 'jrn') setTimeout(() => setTab(cfg.tab), 0);
syncClock().then(() => { tickClock(); queue(); });
setInterval(() => syncClock(), 60 * 1000); // phones drift; a minute keeps the countdown on the exchange's second
setInterval(() => { if (CLOCK.src !== 'server') syncClock(); }, 20 * 1000); // keep trying the server clock
tickClock();
setInterval(tickClock, 250);

window.btcview = { priceRange: () => sPrice.priceScale().getVisibleRange(), PAT, patternNow, LIVE, IV, kal: () => W.kal, view, restored, saveHist, visible: () => ts.getVisibleRange(), CLOCK, W, winEnd, strikeSegs: () => sStrike.data(), markers: () => allMarkers.map((m) => m.text), cfg, current, perSec, gapLog: () => gapLog, cl, poly, proj: () => ({ path: sProj.data().length, marks: speedCandleMarks.length, score: projScore.stats() }), panes: () => chart.panes().length, ind: () => ({ ...IND }), taTrades: () => TA.trades.length };
