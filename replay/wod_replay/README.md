# Window of Doom (WOD) historical replay (issue #517)

Research only. Replays the live server Auto (`app/mgauto.py`, the martingale switch with the chop pause,
the whole-window crossing sell, the 75c switch, the 80c cap, the late favourite and overbuy) on recorded data, offline
and deterministically, and compares it with no-trade, holding the first bet, each risk guard alone and the combined
guards. No network (except `fetch`, which is `git fetch` only), no key, no order path: `features.py` replaces the desk
UI's `account` / `journal` / `trade` modules with inert stand-ins before it imports mgauto, so nothing in the process can
read a key or place an order.

```
python3 replay/wod_replay/wod.py fetch   --data ~/research-lab/wod_data     # branches poly5m-ticks, diag/btc5m-data-20261030, diag/wod-live-extract-20261201
python3 replay/wod_replay/wod.py catalog --data ~/research-lab/wod_data --out ~/research-lab/runs
python3 replay/wod_replay/wod.py run     --data ~/research-lab/wod_data --out ~/research-lab/runs [--latency-ms 500 --fill top|flow --hard-cap 100 --half-spread 0.01]
python3 -m unittest replay/wod_replay/test_wod_replay.py -v
```

Through the lab and the BTC Research MCP: `lab.py run wod_catalog|wod_replay --lab ~/research-lab`, MCP tools
`wod_catalog`, `wod_risk_report`, `list_runs(study="wod_replay")`, `get_run(run_id)`, and `run_study("wod_replay", {...})`.

## Data and what it can support

| tier | venue | data | what it is |
|---|---|---|---|
| **exact_tick** | International | `poly5m-ticks`: top of book at every change (ms), Coinbase ticks, Chainlink strike, Gamma outcome; >= 95% of the 0.25 s grid live | the only tick-level replay possible |
| approx_tick | International | same, with quote gaps (50-95% live) or a Coinbase proxy strike while Chainlink was silent | labelled approximation |
| approx_minute_intl | International | `btc5m_odds.csv.gz`: one CLOB price per minute for six months, Gamma outcome, assumed +/- spread | **approximation, not a strategy replay**: no sub-minute crossings, no 10 s Wait |
| approx_minute_us | US | `poly_us_history`: minute prices Oct 22-30 with the US `settlement` | approximation |
| live_us_reference | US | the live journal's real fills and official US outcomes (Nov 20 - Dec 1) | ACTUAL results, not a replay |

There is **no six-month tick replay**: tick books start 2026-11-19 (the `poly5m-ticks` branch keeps 14 days; the
full-depth originals are only on a second box, whose disk is full) and no Polymarket US book was recorded in that
period. The US and International outcomes differ on part of the shared windows (`venue_outcome_disagreement`), so the
two venues are never mixed: every window carries its venue, and P&L is settled only on that venue's official outcome.

`scripts/poly5m_data.py` (the trades archive) keeps only cells with a price >= 80c and seconds 30..330, and pages at most
10,000 trades a window; it cannot rebuild the WOD path and is not used. See `data.eighty_cent_filter_finding()`.

## Kalshi KXBTC15M (separate venue, `wod.py kalshi`)

```
python3 replay/wod_replay/wod.py kalshi --kalshi ~/research-lab/wod_kalshi --out ~/research-lab/runs [--latency-ms 500 --fill book|top]
```
`--kalshi` holds `ticks/` (the Kalshi tick recorder's `KXBTC15M` day files, branch `diag/kalshi-wod-20261201`), `settled/`
(official results; the API pull on that branch covers Oct 5 - Dec 2) and `binance_1s/` (data.binance.vision BTCUSDT 1-s
klines, checksummed). Ticks start 2026-10-05: no six-month Kalshi tick replay. The 5-minute strategy is PORTED to 15
minutes (`kalshi.py`: window phases x3, reaction times in real seconds, the advisor on a scaled clock, Kalshi fee rounded
up to the cent per order, fills capped by the displayed touch size). The first ~57 s of each window has no recorded book
(the recorder subscribed once a minute): no decision there. Binance is moved onto the strike at the open with no $100
clamp (USDT sits ~$100 under USD); the run reports how often the projected settlement lands on Kalshi's official side
(`spot_check`, 97.9% on 4,335 windows). Never mixed with either Polymarket venue.

## Rules the replay keeps

* Decision at t uses only rows received at or before t (`features.prepare`; `test_no_lookahead_in_features`).
* The decision grid is the live loop's 0.25 s. Crossing counts are mgauto's own definition
  (`test_grid_counter_matches_live_chop_count` checks them against `mgauto.chop_count`).
* A quote is carried while unchanged for at most 30 s (the export writes changes only; at 20-80c the p99.9 gap is 6.7 s);
  a BTC tick for 5 s. Older = missing: no decision, no fill. Nothing is interpolated.
* Orders arrive `latency_ms` later (default 500; live median decide+quote+post 349 ms, p90 2.2 s) and fill IOC at the
  book on arrival inside the limit. Fees: US 0.085 (measured), International 0.07 (assumed) x q x p x (1-p).
* Exposure: the strategy's Max stake ($60 = mg_max capped by max_usd) plus an independent hard cap ($100, the owner's modeled
  maximum per window) that cuts and logs. The `unlimited_*` variants drop both and report what recovery would have needed.
* Train / holdout: chronological, last 40% of scored windows. The guards were designed on these same Nov 19-29 windows
  (#503-#515), so the tick holdout is chronological but not independent of the guard design.

## Files

`kalshi.py` the Kalshi 15-minute port · `data.py` loaders, venue tags, coverage audit, dataset version · `features.py` decision grid · `engine.py` the Auto port
and execution model · `evaluate.py` variants, metrics, blocked losses, warning signs, run record · `wod.py` CLI ·
`inventory_20261201.json` the read-only server inventory · `test_wod_replay.py` deterministic tests.
