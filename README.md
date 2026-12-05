# polymarket-btc5m

An automated trading system for **Polymarket US's 5-minute Bitcoin Up/Down markets**: a small Python server that
watches each 5-minute window, decides when and which side to buy, sizes the bets, and places orders on your own
Polymarket US account through its API. It includes a phone-friendly live chart ("window view"), a trade journal with
daily loss limits, a paper-trading mode, a public-data paper trader, and the replay/backtest tools used to test rules.

> **Read this first: there is no proven edge.** Every pre-registered test run on this system (six months of
> international Polymarket data, a month of Polymarket US order books, whole-system replays with realistic delays)
> found **no strategy that reliably beats fees**. Replays that look profitable lose that profit once a 1–2 second
> execution delay is modelled. The original author's live real-money trading with this code **lost money**. This is
> a research and engineering project, published so others can study or build on it. It is **not financial advice**,
> it comes with **no warranty** (see LICENSE), and you can lose everything you put in. Start in paper mode.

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
| `app/wallets.py`, `btcwhales.py` | Read-only whale/trader-rating tools (info only, no edge found). |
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

Everything that can trade is **off by default**: `live`, `mg_auto` (Auto), `s2_live` (S2), `ca_live` (other coins).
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
cd app && for t in tests/*.test.mjs; do node --test "$t"; done      # JS tests (e2e/live ones need a browser/network)
cd replay/wod_replay && python3 -m unittest test_wod_replay
```

## Known limitations

- **Chainlink price feed:** Polymarket retired its free real-time Chainlink feed (RTDS) at the end of Nov 2026. The window
  view and Auto fall back to Coinbase BTC-USD; `app/pbstream.py` can relay Polymarket's newer PolyBolt feed if you add
  CLOB credentials (and a Chainlink key) in `~/.polybot/polybolt.json`. Polymarket US settles on CF Benchmarks BRTI
  (60-second average), which Coinbase tracks closely but not exactly.
- **Replay tools** (`replay/`) were written against the original author's recorded data formats (per-second
  Polymarket books and Binance 1-second BTC); you need to record or download your own data to run them. One
  end-to-end test in `replay/wod_replay/test_live_harness.py` is out of date with the live code.
- Code comments are a working log: they quote the dates and reasons each rule was added, and refer to pull requests in
  the original private repository.

## What the research found (summary)

- No entry signal (advisor model, momentum, whale following, order-book walls, wallet ratings) beat the market price
  out of sample after fees.
- Martingale/recovery sizing changes the shape of results (many small wins, rare large losses), not the expectation.
  Capped martingales lost over six months of data.
- The late-favourite rule (S2) was the best paper result over one week, but the sample is small and later checks did
  not confirm an edge.
- Apparent replay profits came from assuming zero execution delay; with a realistic 1–2 s delay they disappear.

Use this to learn how such a system is built and tested, not as a money machine.
