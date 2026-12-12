# polymarket-btc5m

An automated trading system for **Polymarket US's 5-minute Bitcoin Up/Down markets**: a small Python server that
watches each 5-minute window, decides when and which side to buy, sizes the bets, and places orders on your own
Polymarket US account through its API. It includes a phone-friendly live chart ("window view"), a trade journal with
daily loss limits, a paper-trading mode, a public-data paper trader, and the replay/backtest tools used to test rules.

> Software provided as-is, with no warranty (see LICENSE). It is not financial advice, and trading carries risk.

## What's in here

| Folder | What it is |
|---|---|
| `app/` | The trading server (`serve.py`, Python standard library) and the web UI. |
| `app/mgauto.py` | **Auto**: the server-side bot. Advisor entry signal + in-window martingale sizing, recovery/switch rules, late-favourite rule, profit locks, day stops. Runs every second while the server is up. |
| `app/s2live.py` | **S2**: a separate small bot that buys the late favourite (95–98¢ between 2:00 and 4:30 of the window) at a fixed stake with its own day cap. |
| `app/trade.py` | Order path: quotes, gates (max per order, daily loss lock, price limits, no double taps), signed Polymarket US orders. |
| `app/journal.py`, `orderstate.py` | Trade journal (real and paper books), daily P&L, order state tracking. |
| `app/account.py` | Your API key (Ed25519 signing), positions and balance. |
| `app/btc.html`, `app/js/` | Window view: live BTC price vs the window's strike, model probability, Polymarket book, Auto controls and settings. `index.html` is a general Polymarket chart with indicators. |
| `app/advisor.py`, `autotune.py`, `alerts.py`, `predlog.py`, `patterns.py`, `xfollow.py` | Advisor shadow book, setting auto-tuner, ntfy phone alerts, prediction log, chart patterns, a paper-only crossing test. |
| `app/coinauto.py` | The same idea on other coins/commodities listed on Polymarket US (all off by default). |
| `app/ddown.py` | **Double down**: a second bet on Auto's side when the window is going strongly its way (paper and real switches, off by default). |
| `app/late99.py` | **late99**: buys the favourite at 97–99¢ in the last minute when BTC's lead is wide enough (paper and real switches, off by default). |
| `app/chop.py`, `chopscore.py` | **Chop score**: how choppy BTC is right now on a 1–5 scale, plus market labels, shown in the window view and logged per window. |
| `app/httppool.py` | Kept-alive HTTPS connections for faster order-path reads; positions/balance reads are shared between the bots to stay under the rate limit. |
| `app/shadowrelay.py` | Prices for a paper-only second copy of the server (`POLYUS_SHADOW=1`), so you can run other settings on paper beside the live one. |
| `app/wallets.py`, `btcwhales.py` | Read-only whale/trader-rating tools (info only). |
| `paper/` | `poly5m_papertrade.py`: a standalone paper trader on public feeds (S1/S2 rules); `poly5m_ticks.py`: tick recorder. |
| `scripts/poly5m_data.py`, `research/btc5m_data/` | Public-data downloader and a six-month BTC 5-minute candles + Polymarket odds dataset (Apr–Oct 2026). |
| `replay/` | Whole-system replay harnesses that run the live `mgauto.Auto` on recorded windows with fake exchange and clock. |
| `deploy/` | systemd unit + Caddy (HTTPS, password) installer for an Ubuntu VPS. |

## Requirements

- A **Polymarket US** account (the CFTC-regulated US venue at polymarket.us) with API access, and a funded balance if
  you want real orders. Polymarket's international site is a different exchange and restricts US persons; this code
  trades the US venue. Make sure using it is legal where you live and allowed by Polymarket's terms.
- Python 3.10+. Nothing to `pip install` for the server. `pip install cryptography` is optional (faster signing; a
  pure-Python Ed25519 fallback is built in).
- Optional: Node 20+ to run the JavaScript tests; `pip install websockets` for `paper/`; `pip install numpy` for `replay/`.

## Setup (local, five minutes)

1. Create an API key in your Polymarket US account. You get a **Key ID** and a **secret key** (base64). Keep the secret
   private: anyone holding it can trade your account.
2. Put it in `.env`:

   ```
   cp .env.example .env
   # edit .env: POLYUS_KEY_ID=...  POLYUS_SECRET_KEY=...
   chmod 600 .env
   ```

   (Or leave `.env` empty and paste the key into the 🔑 box on the page; the server saves it to
   `~/.polybot/polyus.json`, mode 600, and never sends it back to the browser.)
3. Start the server and open the window view:

   ```
   python3 app/serve.py --port 8080
   # open http://127.0.0.1:8080/btc.html
   ```

   The server binds to `127.0.0.1` by default. Don't expose it to the internet without the password-protected
   Caddy setup below: anyone who can reach the page can place orders with your key.

## Turning trading on (carefully)

Everything that can trade is **off by default**: `live`, `mg_auto` (Auto), `s2_live` (S2), `ca_live` (other coins), `dd_real` (double down), `l99_real` (late99).
Settings live on the server (`~/.polybot/polyus_trade.json`) and are edited from the page's 🔑 / settings panel.

1. **Paper first.** Turn on `mg_paper` and Auto: every rule runs, fills are simulated at the live book with the real
   fee, and results go into the journal's paper book. No order is sent.
2. Set a **daily loss limit** (`daily_loss`) and a small **max per order** (`max_usd`) before going live. A limit of 0
   means no limit.
3. Only then turn on `live`, and Auto or S2. The red **STOP AUTO** button turns Auto off for every open page;
   stopping the server stops everything.

Fees: Polymarket US charges takers about `0.0695 × shares × p × (1 − p)`, which the code includes in sizing.

## Hosting on a VPS (optional)

On an Ubuntu box with ports 80 and 443 open:

```
git clone <this repo> ~/polymarket-btc5m && cd ~/polymarket-btc5m
cp .env.example .env && nano .env && chmod 600 .env
UI_PASSWORD='a-long-password' deploy/install.sh     # prints https://<ip-with-dashes>.sslip.io
```

This installs a systemd service (`desk-ui`, loopback only, reads `.env`) and Caddy with HTTPS and a login in front of it.
Logs: `journalctl -u desk-ui -n 50`. Stop: `sudo systemctl disable --now desk-ui caddy`.

## Tests

```
cd app && python3 -m unittest discover -s tests -p "test_*.py"     # ~620 offline tests
cd app && for t in tests/*.test.mjs; do node --test "$t"; done      # JS tests; btcview.e2e needs Playwright + Chromium, ~12 min
cd replay/wod_replay && python3 -m unittest test_wod_replay test_live_harness
```

## Paper trader (no key, no orders)

A separate program that paper-trades the windows on public live feeds and keeps a ledger in `state/`:

```
pip install websockets
python3 paper/poly5m_papertrade.py --run                # runs until stopped
python3 paper/poly5m_papertrade.py --status             # feed ages, open paper positions
python3 paper/poly5m_papertrade.py --report --day all   # results per strategy
```

## Backtesting

The backtest runs the **same Auto and S2 code the server runs** (`app/mgauto.py`, `app/s2live.py`) on past 5-minute
windows, with a fake exchange, fake clock and fake journal, so nothing can place an order or read a key. Everything it
downloads is public; no API key is needed.

**1. Download the windows** (every taker trade of each Polymarket BTC 5-minute window, plus the official result):

```
python3 replay/wod_replay/fetch_intl6m.py --start 2026-12-01 --end 2026-12-07 --out ~/data/tape -j 8
```

**2. Download BTC prices** (Binance 1-second candles, checksummed):

```
python3 replay/get_binance_1s.py --start 2026-12-01 --end 2026-12-07 --out ~/data/binance_1s
```

**3. Run it** (`pip install numpy` first). `--variant` is one of `live`, `one_switch`, `no_late_near_switch`,
`one_switch_and_no_late_near`; run each variant you want in its own command:

```
python3 replay/wod_replay/six_months.py run --variant live --tape ~/data/tape --binance ~/data/binance_1s \
    --settings replay/settings_example.json --out ~/data/runs --start 2026-12-01 --end 2026-12-07
```

One day of windows takes about 4 minutes. Useful options: `--cash 500` (starting balance, default 384), `--latency-ms 1000` (how long an order takes to reach the exchange),
`--no-s2` (Auto only), `--lag 2` (seconds the trade tape trails BTC; by default it is measured each day). Copy
`replay/settings_example.json` and change the numbers to test your own settings. That file is for the backtest only:
the live server keeps its settings in `~/.polybot/polyus_trade.json`, set from the page.

**4. Read the results:**

```
python3 replay/wod_replay/six_months.py report --out ~/data/runs --runs ~/data/report
```

This writes `report.md` (readable) and `report.json` into a new folder under `~/data/report`: every variant's daily
results and a train / holdout split. Each settled window is also one
line in `~/data/runs/<variant>.jsonl`.

Notes: the history comes from Polymarket's international market (the one with public trade history), charged at Polymarket
US's fee. A longer period works the same way; downloads are resumable. `replay/wod_replay/wod.py` (minute-level and
order-book replays) and `replay/system_replay/` (replays on recorded order books) need data you record yourself with
`paper/poly5m_ticks.py`.

## Known limitations

- **Chainlink price feed:** Polymarket retired its free real-time Chainlink feed (RTDS) at the end of Nov 2026. The window
  view and Auto fall back to Coinbase BTC-USD; `app/pbstream.py` can relay Polymarket's newer PolyBolt feed if you add
  CLOB credentials (and a Chainlink key) in `~/.polybot/polybolt.json`. Polymarket US settles on CF Benchmarks BRTI
  (60-second average), which Coinbase tracks closely but not exactly.
- Code comments are a working log: they quote the dates and reasons each rule was added, and refer to pull requests in
  the original private repository.
