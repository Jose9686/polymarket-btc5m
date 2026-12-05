// Polymarket's recurring crypto "Up or Down" markets (5-minute and 15-minute windows).
// Each window is its own market whose slug is fully determined by the window START:
//   btc-updown-5m-<unix start>   (start is a multiple of 300)
//   eth-updown-15m-<unix start>  (start is a multiple of 900)
// (scripts/poly5m_data.py, scripts/poly15_trade.py, research/btc5m_data/README.md use the same names.)
// Text search (Gamma /public-search) ranks them below old markets, and a window lives only five
// minutes, so the chart finds them by computing the slug instead of searching for it.

export const INTERVALS = { '5m': 300, '15m': 900 };

// Coin code -> words people type for it. Only coins Polymarket runs Up/Down windows on.
export const COINS = {
  btc: ['btc', 'bitcoin', 'xbt'],
  eth: ['eth', 'ethereum', 'ether'],
  sol: ['sol', 'solana'],
  xrp: ['xrp', 'ripple'],
};
const NAMES = { btc: 'Bitcoin', eth: 'Ethereum', sol: 'Solana', xrp: 'XRP' };
export const coinName = (c) => NAMES[c] || c.toUpperCase();

export const windowStart = (t, sec) => Math.floor(t / sec) * sec;
export const slugFor = (coin, iv, ts) => (ts == null ? `${coin}-updown-${iv}` : `${coin}-updown-${iv}-${ts}`);

// 'btc-updown-5m-1761892200' -> {coin, iv, sec, ts}; 'btc-updown-5m' (no start) -> {..., ts: null} = "the live one".
export function parseSlug(slug) {
  const m = /^([a-z]+)-updown-(5m|15m)(?:-(\d{9,11}))?$/.exec(String(slug || '').trim().toLowerCase());
  if (!m) return null;
  return { coin: m[1], iv: m[2], sec: INTERVALS[m[2]], ts: m[3] ? +m[3] : null };
}

// Free text -> the recurring series it asks for, or null.
//   "btc 5 min", "bitcoin 5m", "BTC 5-minute up or down", "btc5m"  -> [{coin:'btc', iv:'5m'}]
//   "eth 15 minutes"                                                 -> [{coin:'eth', iv:'15m'}]
//   "btc up or down", "bitcoin updown"                               -> 5m and 15m
// A coin with no interval and no "up/down" words is an ordinary search (e.g. "bitcoin 100k").
export function parseQuery(text) {
  const s = String(text || '').toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim();
  if (!s) return null;
  const words = s.split(' ');
  let coin = null;
  for (const [c, names] of Object.entries(COINS)) {
    if (words.some((w) => names.includes(w) || names.some((n) => new RegExp(`^${n}(5|15)(m|min|mins|minute|minutes)?$`).test(w)))) { coin = c; break; }
  }
  if (!coin) return null;
  const UNIT = /^(m|min|mins|minute|minutes)$/;
  const ivs = [];
  const add = (n) => { const iv = `${n}m`; if (INTERVALS[iv] && !ivs.includes(iv)) ivs.push(iv); };
  words.forEach((w, i) => {
    let m = /^(?:[a-z]+)?(5|15)(m|min|mins|minute|minutes)$/.exec(w); // "5m", "15min", "btc5m"
    if (m) return add(m[1]);
    m = /^(5|15)$/.exec(w);                                          // "5 min", "15 minutes", bare "btc 5"
    if (m && (UNIT.test(words[i + 1] || '') || i === words.length - 1)) add(m[1]);
  });
  const compact = s.replace(/ /g, '');
  if (!ivs.length && (/updown|upordown/.test(compact) || (words.includes('up') && words.includes('down')))) ivs.push('5m', '15m');
  return ivs.length ? ivs.map((iv) => ({ coin, iv })) : null;
}
