# BTC 5-minute backtest data + Polymarket odds (the owner, 2026-10-30)

"Can we get backtest data for btc 5 min for 6 months and odds."

## What it is
One file, one row per 5-minute BTC candle for the last ~6 months, with Polymarket's 5-minute BTC Up/Down odds for the same
window beside it. **Minute data, not ticks**: the odds are the CLOB's 1-minute price history of the Up token.

| file | what |
|---|---|
| `btc5m_odds.csv.gz` | the joined table below (~52k rows) |
| `odds_raw.jsonl.gz` | the raw per-window odds rows, before the join |
| `poly_us_history.jsonl.gz` | Polymarket US (the owner's venue) minute prices, since 2026-10-22. 30 MB, so it stays on branch `diag/btc5m-data-20261030` |
| `btc_1m_2026-08-20_10-22.csv.gz` | Coinbase BTC-USD 1-minute candles, 2026-08-20 .. 2026-10-22 (from branch diag/other-markets-feeds-20261023; one corrupted line, skip bad lines) |
| `poly_us_quotes_2026-11-09.jsonl.gz` | Polymarket US quotes every 2 s from second 30, with Coinbase BTC and priceToBeat, 128 windows (scripts/poly5m_paper.py recorder, from branch diag/poly5m-paper) |
| `status.txt` | span, gaps, odds coverage, and how often Polymarket's winner matched the Coinbase candle |

## What the first build holds (server, 2026-10-30 04:30Z)
- 52,676 candles, 2026-04-30 00:00Z to 2026-10-30 04:05Z, 2 gaps.
- Odds on 52,645 windows: 52,479 from the CLOB, 166 from the trade fallback, 8 with none, 23 candles with no Polymarket window.
- Polymarket's winner matched the Coinbase candle direction on 48,471 of 52,653 windows (92.1%). It settles on Chainlink, and
  since about 2026-08 on a 60-s TWAP, so **a backtest must settle on `winner`, not on `btc_up`**.
- Up won 49.8% of windows. The median Up price is 0.505 before the open and 0.495 at minute 4.

## Columns (`btc5m_odds.csv.gz`)
Every `ts` is the window START in unix seconds UTC; the candle covers `[ts, ts+300)`, and the Polymarket window with slug
`btc-updown-5m-<ts>` covers the same five minutes.

| column | meaning |
|---|---|
| `ts, open, high, low, close, volume` | Coinbase BTC-USD 5-min candle |
| `btc_up` | 1 if close > open (Coinbase). Polymarket settles on Chainlink, so a small share of windows disagree |
| `slug` | Polymarket market slug |
| `up_pre` | Up price at the last point before the window opened (the "opening odds") |
| `up_m0 .. up_m4` | Up price from the CLOB point stamped `ts + 60K` (the last point at or before `ts+60K+59`). **Measured 2026-11-18 (research/btc5m_pup): it tracks the BTC price at the START of minute K (`ts+60K`), not the end.** Down = 1 - Up |
| `up_last` | last Up price inside the window |
| `winner` | Polymarket's resolution: 1 Up, 0 Down, blank if unresolved |
| `poly_vol` | the market's traded volume, $ |
| `src` | `clob` (prices-history), `trades` (fallback: last public trade of each minute), `none` |
| `n_pts` | price points inside the window |

## Load it
```python
import sys; sys.path.insert(0, "scripts")
from btc5m_load import load
rows = load()                  # list of dicts
df = load(as_pandas=True)      # DataFrame indexed by UTC time
```
`python3 scripts/btc5m_load.py` prints the span and coverage.

## How it is built (rebuild any time)
The cloud container cannot reach Coinbase, Binance or Polymarket (proxy 403), so the server builds it:
`deploy/server/jobs/20261030-0315-btc5m-data.sh` -> `deploy/server/run/btc5m_data_push.sh`, which runs
`crypto_bars.py --build --pairs BTC --days5m 185`, `poly5m_data.py index`, `btc5m_odds.py odds`, `poly5m_data.py us`,
`btc5m_odds.py join`, and pushes to branch `diag/btc5m-data-20261030`. Same commands work on any machine with internet.

Already in the repo without the server: `cache/crypto/BTC_5m.csv` (Coinbase, 2026-03-10 to 2026-09-22, 56,588 bars, 2 gaps).
The deeper Polymarket data (seconds-level taker trades, 65k windows since Feb) is `scripts/poly5m_data.py` and its study is
`backtests/polymarket_btc_5m_2026-10-24.md`.
