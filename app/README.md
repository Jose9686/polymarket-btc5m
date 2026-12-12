# Polymarket chart with TradingView-style indicators

A candlestick chart of any Polymarket outcome token, with a TradingView-style indicator system
(searchable library, active list, settings windows, legends, resizable panels) and target prices
checked on every live tick. Every number on it comes from Polymarket's own public API.

## Run it

```
python3 app/serve.py                                   # http://127.0.0.1:8080
python3 app/serve.py --host 127.0.0.1 --port 8080 --cache-dir ~/desk-ui-cache   # how deploy/ui runs it
```

Python 3 standard library only, no build step, no npm install. `serve.py` serves this folder,
proxies Polymarket's read-only APIs on the same origin (`/api/gamma`, `/api/clob`, `/api/data`) and
caches the answers on disk. `/healthz` answers `ok`. The browser opens Polymarket's WebSocket
(`wss://ws-subscriptions-clob.polymarket.com/ws/market`) directly. No keys, no orders.

Open a market by searching, pasting a polymarket.com link, a slug, a condition id or a token id, or
with `?market=<slug>&outcome=0&tf=5m` in the URL. Press `/` to open the indicator library.

Recurring crypto Up/Down markets: type `btc 5 min` (or `bitcoin 5m`, `eth 15 min`, `sol up or down`)
and the live window is the first row, the next window the second; Enter opens the live one. Each
window is its own market (`btc-updown-5m-<window start>`), so the chart computes the slug from the
clock instead of relying on text search, and when the open window ends it rolls to the next one on
the same outcome. `?market=btc-updown-5m` (no start time) always opens the live window, and that is
what a reload remembers. Coins: btc, eth, sol, xrp; intervals 5m and 15m.

## Window view (`btc.html`): the TradingView "BTC 5m Window Strike" indicator on settlement data

`btc.html` (the **📈 Window view** button in the toolbar) is the owner's Pine indicator rebuilt on the feeds the
5-minute Up/Down windows settle on, sized for a phone, in TradingView's dark theme with 5-second Chainlink candles.
It opens in **simple mode**: one banner, `BUY UP · ask 62¢ · fair 71%` / `HOLD UP` / `SELL UP` / `WAIT`, the countdown
and the chart. **Details** shows every number below (and the window average, ±2σ, previous high/low, round levels). `?coin=eth|sol|xrp` for the other coins.

| On screen | Source | How |
|---|---|---|
| Price line | Chainlink `btc/usd`, Polymarket's live-data socket (js/rtds.js) | one point per second, every tick updates it |
| Strike | Polymarket's price to beat, else the Chainlink tick at the open | js/strike.js, same order as the Strike panel |
| P(Up) model | normal CDF of (projected end − strike) / (price × σ per second × √seconds left) | js/window_model.js `model()` |
| σ | std of 1-minute log returns over the last hour × √5, from Coinbase candles (`/api/coinbase`) | the paper trader's `sigma5m_bps` |
| Projected path, ±1σ / ±2σ cone | price + last 60 s of Chainlink drift × carry-over (default 0 since the P(Up) study, research/btc5m_pup; settable) | `cone()` |
| Polymarket Up | the live book: midpoint, or the last trade when the spread is over 10¢ | js/orderbook.js `displayed` |
| Gap | Polymarket − model, in points; flagged (yellow, beep, vibrate) at 5+ | `oddsGap()` |
| Window avg | time-weighted average of the window's Chainlink ticks (Chainlink has no volume, so not a VWAP) | `twap()` |
| Signals | the paper trader's S1 / S2 rules with the real Polymarket asks, S1 stop at a 30¢ bid | `SignalEngine` |
| Gap log | after each window, whether the side Polymarket priced below the model won, by the Chainlink tick at the close | localStorage, this device only |

The model is a random walk with a small drift: an estimate, not a forecast. The signals copy the paper trader
(paper/poly5m_papertrade.py). The chart starts when the page opens (Chainlink has no
history endpoint the browser can read), so the first window after opening may lack its first seconds.

### Whole-window and next-window forecasts, chart patterns (the owner 2026-11-20)

- **Whole window:** the cone as it stood at the open (white dashes: flat middle, ±1σ by the close) stays on the chart
  until the close, and the line under the price reads "at open UP 52% → now DOWN 90%". `predlog.py` writes the call
  made in the window's first 30 s (`open`) and scores it.
- **Next window:** its strike is this window's close, so it starts at 50/50. The only measured lean is a small
  reversal: on 52,645 BTC 5m windows (2026-04-30..10-30) the result repeated 49.54% of the time, 48.89% after 3 in a
  row (`predlog.PERSIST`). The page shows it as a coin flip with that lean; `pre` is written when the window opens and
  scored. 15m has no measurement and shows 50/50. Record tab: both calls' hit rate and Brier against a coin flip's 0.25.
- **Patterns** (`patterns.py`, 15 s bars): breakout/breakdown, double top/bottom, bull/bear flag, head and shoulders
  (and inverse), ascending/descending triangle, bullish/bearish engulfing, three white soldiers/black crows, V
  bottom/top. Each Down pattern is its Up twin run on the price upside down. None moves the Likely % until it has
  100 scored detections and improves log loss.

### Martingale sizing (`js/martingale.js`, the owner 2026-11-19, in-window since 2026-11-20)
"Martingale is not per bet, it is a group of bets ... I want to be profitable in the same window." With **Martingale** on,
every buy and sell in one window is one group. Bet 1 is the **Starting bid** you set ($1 by default; the owner 2026-11-20, "make
the martingale a starting bid", after a $10 goal sized every first bet to the $50 max). A side you already hold that wins money
is not topped up. A recovery bet in the same window, on either side, stakes just enough that **if it wins, the whole window nets
the profit goal** (all earlier fills at their
real prices and fees). The status line shows what the window nets if Up wins and if Down wins. Caps: max steps = bets per
window, max stake = the window's total, plus the server's per-order max and the daily loss limit. The group settles on
Polymarket US's official result and the next window starts fresh. Paper by default; *Real money* is a separate tick, and
then plain-button fills in the window join the group too. State is per phone (`polychart.mg.v1.<coin>.<iv>`).

**Auto** (the owner 2026-11-20, "the goal is for this to automated"; he chose *advisor signal + martingale*): with Auto ticked, the
bet-sizing advisor (`js/advisor.js` `decide()`, on a paper bank and no position) decides WHEN and WHICH SIDE, and the
martingale above decides HOW MUCH. A window's first bet goes in when the advisor shows an edge; a later bet only when it points
at a side the window would not yet net the target on. 5-minute windows only, at most one auto bet every 5 s, nothing after
4:00. Only while the page is open. **Real money** (the owner 2026-11-20, "Yes, real Auto with limits"): with *Real money* ticked,
Auto sends real orders, but only while trading is ON, a daily loss limit is set (🔑) and the server's own `mg_auto` switch is
on (ticking Auto turns it on; the red **STOP AUTO** turns it off for every phone). trade.py re-checks every auto order:
5-minute windows, no entry after 4:00, at most $10 of martingale buys per window, orders flagged AUTOMATED to the exchange.

### Recovery panel (`js/recovery.js`, the owner 2026-11-20)
Beside the trading controls. **Advice only**: execution stays on the Buy / Sell buttons. For the window on screen it reads
Polymarket US's own position for that market (slug = one exact window, so 5m, 15m and the next window never mix): `realized`
(every sell so far, any direction, never reset by a switch or a win) and the shares still open with their cost. For Up and for
Down it shows the **recovery stake**: what a bet bought at the ask + your price room must be so that, if that side wins at
settlement, the whole window ends at +$0.01 (open shares on the other side count as lost, fees included). Beside it, the
advisor's own direction and size from its edge test, the most a bet may be now (per-order max, $100 daily budget left, cash,
minus any order in flight) and a status: AVAILABLE / INSUFFICIENT BUDGET / NO VALID OPPORTUNITY. The arithmetic is ChatGPT's
`research/btc5m_lab/window_recovery.py` (PR #389) in page terms; tests/recovery.test.mjs checks the two agree and walks
the owner's 15 scenarios. #389's $25 per-sequence limit is a research setting and is not used here.

## Where the data comes from

| What | Endpoint | Used for |
|---|---|---|
| Market, outcomes, token ids, end date | Gamma `/markets`, `/events`, `/public-search` | picking the market and the outcome token |
| Price samples `{t, p}` | CLOB `/prices-history?market=<token>&startTs&endTs&fidelity` | candles |
| Trade executions (price, size, time, token, wallet) | Data API v2 `/v2/trades?condition=<conditionId>&taker_only=true` (cursor pages; v1 retired 2026-11-02) | volume, VWAP, OBV, tick chart, whales |
| Top holders of each outcome | Data API v2 `/v2/holders?condition=<conditionId>` | whales: positions now |
| Live book, price changes, trades | CLOB WebSocket market channel | forming bar, book indicators, targets |

Six months of history load per market: the newest chunk first, so the chart draws at once, then
older chunks in the background. Each request covers a fixed UTC-aligned span, so a chunk that has
ended never changes and `serve.py` keeps it forever; the live edge is re-asked every ~20 s. A market
younger than six months loads from the day it opened and the status bar says so. A market that has
closed loads the six months before its end.

## How candles are built (and what they cannot tell you)

Polymarket's price history has **no OHLC and no volume**. It is a series of price samples, one per
`fidelity` minutes (1-minute samples for the 1m-15m charts, 5 for 30m-1H, 15 for 4H, 60 for 1D).

- A bar of timeframe T covers `[k·T, (k+1)·T)` in UTC. Open = first sample in it, close = last,
  high/low = max/min of the samples, `n` = number of samples (shown in the legend).
- High and low are the extremes of the **samples**, not of every trade. With one sample per bar,
  open = high = low = close. ATR and Stochastic refuse to draw when the median bar holds a single
  sample, and say why.
- An interval without a sample gets **no bar**. Gaps are never filled or interpolated. Indicators
  count bars that exist: EMA(50) on 5m is fifty 5-minute bars that had a price.
- **Volume** comes only from real trades of the selected outcome token. A bar inside the span the
  trade history covers gets the summed size (0 if nothing traded); a bar before it gets *unknown*,
  never 0. The Data API caps how far back it pages, so on busy markets volume may start later than
  price; the status bar names the date. Volume, Volume MA, Relative Volume, OBV and VWAP do not draw
  without real volume.
- **Live**: the forming bar follows the price Polymarket displays (the midpoint, or the last trade
  when the spread is wider than 10¢), which is the same quantity its price history records. A live
  bar's high/low can be wider than a historical bar's because it sees every tick.
- **Order book** indicators (spread, imbalance, depth, liquidity changes) have values only from the
  moment the chart opened: Polymarket has no order-book history endpoint. Their legends say so.
- **Tick** timeframe: one bar per real trade, in order, with the trade's real time on the axis.
  Until an outcome has its first trade (a 5-minute window that just opened, a quiet market) the tick
  chart shows Polymarket's price instead: 1-minute price samples (from the window's open for an Up/Down
  window) plus every live change of the displayed price, with no volume. The status bar says so, and
  the first real trade replaces them. With nothing at all to draw, one sentence over the chart says why
  (opens at, opened N s ago, or the trades request failed and with what error).
- **YES/NO comparison** pairs the other outcome's close from the same interval only (no carry-forward).

## Indicators

Trend: SMA, EMA, WMA, Bollinger Bands, VWAP. Momentum: RSI, MACD, Stochastic, ROC, Momentum.
Volatility: ATR, Historical Volatility, Bollinger Band Width. Volume: Volume, Volume MA, Relative
Volume, OBV. Polymarket: Implied Probability, Probability Momentum (pp over n bars), Probability Rate
of Change (pp per hour over the real elapsed time), Probability Acceleration (change in momentum),
YES/NO Price Comparison, Bid/Ask Spread, Order Book Imbalance, Liquidity Changes, Market Depth,
Time to Resolution.

Conventions, matching TA-Lib / StockCharts / Pine: EMA is seeded with the SMA of its first n values;
RSI and ATR use Wilder's smoothing seeded the same way; Bollinger Bands use the population standard
deviation; Historical Volatility is the population stdev of log returns annualised on a 24/7 calendar.
Where a value is undefined (a flat RSI window, a flat Stochastic range) it is left empty rather than
printed as 100 or 50. Each indicator shows a warning instead of values when the market has fewer bars
than it needs, and a note while early values still depend on the starting point.

Adding one is one object in `js/indicators/registry.js` (or `registerIndicator()` for the Custom
category); the menu, settings window, legend and panes read the definition.

## Whales: which side they favor, and when they sell

The **🐋 Whales** button in the toolbar shows, for the open market, which side the whales lean to
(the badge, e.g. `Up 72%`); click it for the panel. Everything comes from Polymarket's Data API.

- **Whale** = a wallet that has traded at least **$1,000** (settable) in the lookback, counting all
  its fills together, so a whale that splits one order into twenty small fills still counts.
  Lookback **Auto** = the whole window on a 5/15-minute Up/Down market, the last 24 h otherwise.
- **Whales favor (by their trades)**: buying Up counts for Up; selling Up counts for Down. A sell at
  price p counts as `shares x (1 - p)`, what the same position costs bought on the other side, so
  taking profit at 99.9¢ is not read as a huge bet against (a real case in the test fixture).
- **Top holders now**: shares held by the biggest holders of each side (`/holders`, up to 20 per side).
  Each share pays $1 if its side wins. This is where the money sits now, trades or not.
- **Biggest whales**: each whale wallet, its side and lean, net shares bought minus sold, last sell,
  with a link to its Polymarket profile.
- **Whale sells**: every sell by a whale, fills within one minute merged, newest first. Sells are also
  marked on the price chart (red ▼ `🐋 SELL Up $2.4K`, one per whale, side and bar; tick **buys on
  chart** to add green ▲ buys), and a new one pops a toast and a low beep (**sell alerts**).
- **Live**: the newest page of trades is polled every 4 s, and within ~1 s of any WebSocket trade over
  $100 (the WebSocket carries no wallet, so it only tells the panel when to look).
- **Whale Flow** indicator (Polymarket category): per bar, the net dollars of single trades at or above
  its minimum (default $500), + for the charted outcome, - against it, both outcomes' trades counted,
  optional running total. It needs no wallet, so it is exact on history and live.

What it cannot see: `takerOnly` rows are the wallet that crossed the spread. A whale that leaves only
through resting limit orders (the maker side) is not in **Whale sells**; its shrinking position shows
in **Top holders**. On a busy long-running market the trade history stops at the API's page limit
and the panel says from when it is complete.

## Strike: live crossing and trend metrics (Up/Down windows)

On a recurring Up/Down window (`btc-updown-5m-…`, `eth-updown-15m-…`) the **📏 Strike** button opens a
panel of metrics about the coin's price against the window's **strike** (the price to beat). The button
itself shows the distance in bp and the crossing count, so it reads at a glance with the panel closed.

- **Strike** = the Chainlink price at the window's start, which is what Polymarket settles on. Best
  source first: Polymarket's own published open (`polymarket.com/api/crypto/crypto-price`, proxied as
  `/api/web/...`, or Gamma's `eventMetadata.priceToBeat`), then the Chainlink tick stamped in the window's
  first second, then the first tick after it (marked approximate, with how late). A strike typed in the
  panel overrides all of them. The panel always says which one it is using.
- **Price** = Chainlink ticks from Polymarket's live-data socket (`wss://ws-live-data.polymarket.com`,
  topic `crypto_prices_chainlink`), the same feed `paper/poly5m_ticks.py` records. No polling: each tick
  updates the numbers when it arrives, and the screen repaints on the next animation frame (6-16 ms after
  the tick in the browser test). The footer shows feed lag (arrival minus Chainlink's own timestamp).
- Metrics, each defined in its tooltip and under **?** in the panel (`js/strike.js` `DEFINITIONS`):
  strike distance ($ and bp), strike-price crossing count, threshold crossing count (lines at strike ± band,
  default 5 bp), crossing frequency (per minute), zero-crossing rate (crossings ÷ tick steps), time above /
  below strike (time-weighted), last crossing time, and over a trend lookback (default 60 s, or the whole
  window): directional persistence, directional efficiency ratio (Kaufman), directional velocity (least
  squares $/s and bp/min), directional bias (up-ticks vs down-ticks) and trend strength (R² of that line).
- Window metrics start at the window's first tick and freeze at its end; the chart's roll to the next
  window starts a fresh count. The page keeps 20 minutes of ticks, so a window that opens while the page is
  up has its first tick.

Not verified against live Polymarket from the cloud (it cannot reach Polymarket): the socket message
shape follows the recorder and Polymarket's RTDS docs, and the crypto-price `fifteen` variant name for
15-minute windows is a guess. `tools/verify_live.mjs` on the server is where to check.

## Targets, tick by tick

Type a price in cents (or press **Pick** and click the chart), choose the stream (last trade,
displayed price, midpoint, best bid, best ask) and the rule (crosses, at or above, at or below).
Every WebSocket event is checked synchronously as it arrives, not per bar or per frame. A hit
shows a toast with the exact tick time and price, beeps, sends a browser notification if allowed,
marks the bar and is logged in the Targets panel. Targets are saved per outcome token.

## Files

```
serve.py                 static server + caching Polymarket proxy
index.html, css/         the page
js/api.js                Polymarket endpoints, request dedupe, chunked history
js/candles.js            aggregation (the rules above)
js/store.js              MarketSession: one market/outcome/timeframe, all data, live merge, dispose
js/ws.js                 WebSocket with ping, backoff reconnect, resubscribe, message normalising
js/orderbook.js          live book, displayed price, depth
js/whales.js             whale logic (pure): wallets, side favored, sells, holders, per-bar flow
js/whalepanel.js         the Whales panel, polling, chart markers, sell alerts
js/strike.js             strike metrics (pure): crossings, time above/below, trend over a lookback
js/rtds.js               Chainlink prices from Polymarket's live-data socket
js/strikepanel.js        the Strike panel
js/indicators/           core.js steppers, registry.js definitions, engine.js incremental updates
js/chart.js              lightweight-charts 5.1 (vendored, Apache-2.0): panes, series, legends geometry
js/ui.js, js/app.js      menu, settings, legends, targets, wiring
tools/verify_live.mjs    checks the data path against LIVE Polymarket
tests/                   node --test tests/*.test.mjs
```

## Tests

```
cd app && node --test tests/*.test.mjs          # math, aggregation, live, browser (Playwright)
python3 app/tests/make_reference.py               # rebuild the reference fixtures
node app/tools/verify_live.mjs <market> --tf 5m   # against live Polymarket
```

The math tests check RSI against the published StockCharts/Wilder table and every indicator against
an independent NumPy implementation on real Polymarket trades (the desk's cached Data API rows).
Incremental updates are checked to equal a full recompute for every indicator. The browser test
drives the real page in Chromium with Polymarket's API and WebSocket answered from real trade data.

## Chop score (chop.py, chopscore.py, js/chopline.js), 2026-12-12

The window view's line under the price: how choppy BTC is (chop 1-5 from the efficiency ratio of the last 5 minutes on
10-second steps: 1 = a straight run, 5 = back and forth), trend up/down/mixed/choppy, size of moves 1-5 (1-second
volatility), BTC's move over 5 minutes and 1 hour in percent, crossings of the window's target and the window's range.
Quintile cuts from 64,575 Binance windows May 1-Dec 11 (research/chop_calibrate.py, research/chop_calibration.md).
GET /api/chop. Every window is logged to <cache>/chop_windows.jsonl (readouts at 0:00, 1:00 ... 4:00 and 5:00), exported
by cloud ops (raw/ and each window's "chop" in windows.jsonl.gz). research/rdata/winfilter.py labels history the same
way (chop_open, move_open, vol_open known before the window; chop after). Info only: no trading code reads it.
