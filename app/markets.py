"""Every Polymarket US Up/Down market the server knows, in one table (the owner, 2026-12-01: "integrate the kalshi trading code ...
hybrid, majority of our stuff and just the kalshi code to help us do the rest of the coins and commodities").

Bitcoin keeps everything it has (martingale Auto, the favourite rule, S2). The other markets get the rule the Kalshi trader
(scripts/kalshi_trade.py) proved on its own 15-minute markets, through OUR order path: trade.quote/place, the journal, the
day's loss lock, Max per order, the live switch. coinauto.py runs it; this file says which markets exist and what each one
reads.

One row per market:
  coin      the code in the US slug: <prefix>-<coin>-updown-<iv>-YYYY-MM-DD-HHMMz (prefix per market, e.g. cpceth-eth)
  name      what the page shows
  ivs       the window lengths Polymarket US lists for it (only these are subscribed and tradable)
  kalshi    the Kalshi series the rule was measured on (the same coin's 15-minute market)
  feed      where the live price and 1-minute volatility come from (see MARKETS)
  z_min     the cushion the Kalshi trader requires for that series (CUSHION_Z_MIN 1.9 under its volatility floor;
            2.0 is its own fallback when the floor's reference is missing, which is what we use: no reference file here)
  minutes   the minutes of a 15-minute window the Kalshi trader enters in (ENTRY_DEFAULT: coins 5-12)

Adding a market = one row here + its <option> in btc.html. trade.SLUG_RE, journal.US_SLUG and usstream subscribe from COINS.
Every non-BTC market is OFF for live Auto until its own switch is turned on (settings ca_markets).
"""
import re
import time

# Slug prefixes, ivs and settlement sources measured on the exchange 2026-12-01 20:45Z (every one returned 200; DOGE, BNB, HYPE, ZEC,
# NEAR, LTC, ADA, AVAX, LINK, copper, SPX/NDX returned 404). Crypto settles on CF Benchmarks RTIs; commodities on Chainlink streams.
# feed: ("cb", product) = Coinbase ticker + 1-minute candles; ("sq", base) = Swissquote public quote, the Kalshi trader's gold, silver
# and WTI feed (pyth_minutes.FEEDS), whose minutes coinauto builds itself; None = no free live feed: listed, never traded.
MARKETS = {
    "btc": {"name": "Bitcoin", "prefix": "cpc", "ivs": ("5m", "15m"), "kalshi": "KXBTC15M", "feed": ("cb", "BTC-USD"), "z_min": 2.0, "minutes": (5, 12)},
    "eth": {"name": "Ethereum", "prefix": "cpceth", "ivs": ("5m", "15m"), "kalshi": "KXETH15M", "feed": ("cb", "ETH-USD"), "z_min": 2.0, "minutes": (5, 12)},
    "sol": {"name": "Solana", "prefix": "cpcsol", "ivs": ("5m", "15m"), "kalshi": "KXSOL15M", "feed": ("cb", "SOL-USD"), "z_min": 2.0, "minutes": (5, 12)},
    "xrp": {"name": "XRP", "prefix": "cpcxrp", "ivs": ("5m", "15m"), "kalshi": "KXXRP15M", "feed": ("cb", "XRP-USD"), "z_min": 2.0, "minutes": (5, 12)},
    "gold": {"name": "Gold", "prefix": "cpausp", "ivs": ("15m",), "kalshi": "KXGOLD15M", "feed": ("sq", "XAU"), "z_min": 2.0, "minutes": (5, 12)},
    "silver": {"name": "Silver", "prefix": "cpagsp", "ivs": ("15m",), "kalshi": "KXSILVER15M", "feed": ("sq", "XAG"), "z_min": 2.0, "minutes": (5, 12)},
    "wti": {"name": "Oil (WTI)", "prefix": "cpwtif", "ivs": ("15m",), "kalshi": "KXWTI15M", "feed": ("sq", "OIL"), "z_min": 2.0, "minutes": (5, 12)},
    "natgas": {"name": "Natural gas", "prefix": "cpngf", "ivs": ("15m",), "kalshi": None, "feed": None, "z_min": 2.0, "minutes": (5, 12)},
}

COINS = tuple(MARKETS)
OTHERS = tuple(c for c in COINS if c != "btc")   # the markets coinauto.py may trade; Bitcoin stays with martingale/S2
_PAIRS = "|".join(f"{m['prefix']}-{c}" for c, m in MARKETS.items())
_COIN = "|".join(COINS)
SLUG_RE = re.compile(rf"^(?:{_PAIRS})-updown-(5m|15m)-\d{{4}}-\d{{2}}-\d{{2}}-\d{{4}}z$")
US_SLUG = re.compile(rf"^(?=(?:{_PAIRS})-)[a-z]+-({_COIN})-updown-(5m|15m)-(\d{{4}})-(\d{{2}})-(\d{{2}})-(\d{{2}})(\d{{2}})z$")


def listed(coin, iv):
    m = MARKETS.get(coin)
    return bool(m and iv in m["ivs"])


def slug(coin, iv, start):
    """The exchange's slug for a window: <prefix>-<coin>-updown-<iv>-YYYY-MM-DD-HHMMz (UTC start)."""
    return f"{MARKETS[coin]['prefix']}-{coin}-updown-{iv}-" + time.strftime("%Y-%m-%d-%H%M", time.gmtime(start)) + "z"
