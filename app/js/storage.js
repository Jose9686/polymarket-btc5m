// Persistent chart layout: active indicators with their settings and styles, timeframe,
// chart type, the last market, and target prices per outcome token. Saved in the browser's
// localStorage, so it survives reloads and new sessions on the same browser.

const KEY = 'polychart.v1';
const DEFAULT_LAYOUT = {
  tf: '5m', chartType: 'candles',
  // The reference screenshot's list.
  indicators: [{ id: 'volume' }, { id: 'rsi', params: { length: 14 } }, { id: 'ema', params: { length: 50 } }, { id: 'macd', params: { fast: 12, slow: 26, signal: 9 } }],
};

function read(k, fallback) {
  try { const v = localStorage.getItem(`${KEY}.${k}`); return v ? JSON.parse(v) : fallback; } catch { return fallback; }
}
function write(k, v) { try { localStorage.setItem(`${KEY}.${k}`, JSON.stringify(v)); } catch {} }

export const loadLayout = () => ({ ...DEFAULT_LAYOUT, ...read('layout', {}) });
export const saveLayout = (l) => write('layout', l);
export const loadMarketRef = () => read('market', null);
export const saveMarketRef = (m) => write('market', m);
export const loadTargets = (token) => read(`targets.${token}`, []);
export const saveTargets = (token, list) => write(`targets.${token}`, list);
export const loadUI = () => read('ui', {});
export const saveUI = (u) => write('ui', u);
