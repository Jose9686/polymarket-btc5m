"""The other coins: the Kalshi trader's rule, through our Polymarket US order path (the owner, 2026-12-01: "integrate the kalshi
trading code ... hybrid, majority of our stuff and just the kalshi code to help us do the rest of the coins and commodities").

WHAT COMES FROM THE KALSHI TRADER (scripts/kalshi_trade.py, the rule it runs live on KXETH15M, KXSOL15M, KXXRP15M ...):
  - the entry: the favourite in a 15-minute window, priced MIN_PRICE-MAX_ENTRY (92-97c), in minutes 5-12 (ENTRY_DEFAULT),
    the coin at least MIN_DIST_PCT (0.03%) from the line, and at least z_min volatility steps from it (cushion_block):
        z = (lead as a fraction of the line) / (1-minute volatility x sqrt(minutes left))
    z_min 2.0 is the Kalshi trader's rule when its volatility-floor reference is missing (floored_sigma's fallback), which is
    the case here; volatility = the last hour of Coinbase 1-minute candles (coinbase_sigma), the source it was measured on.
  - one bet per market per window, held to the result (its mid-window stop is off: STOP_ENABLED False).

WHAT COMES FROM US (everything else): Polymarket US windows and the app's target (priceToBeat), the live bid/ask socket
(usstream), trade.quote()/trade.place() with every server gate (live switch, the day's loss lock, Max per order, one order a
second), the journal (strategy "coinauto", its own rows, never counted in martingale's window maths), the reasons log.

ITS OWN LIMITS:
  ca_live      master switch and kill switch, OFF by default.
  ca_markets   one switch per market (markets.OTHERS), every one OFF by default. Bitcoin is never traded here.
  ca_stake     dollars a bet (default $2, at most $20).
  ca_cap       the most coinauto may lose in a day across all its markets (default $10): realized losses today + every open
               coinauto bet at full cost + this order. 3 losing coinauto bets in a day stop it until midnight Chicago.
"""
import json
import math
import os
import re
import threading
import time
import urllib.request

import journal
import markets
import mgauto
import trade

RULE = {"iv": "15m", "sec": 900, "lo": 0.92, "hi": 0.97, "min_dist_pct": 0.03, "halt": 3}
STAKE_MAX, CAP_MAX = 20.0, 100.0
EPS = 1e-9
COINBASE = mgauto.COINBASE


def fin(x):
    return mgauto.fin(x)


def slug_for(coin, start):
    return markets.slug(coin, "15m", start)


def sigma_1m(closes):
    """Standard deviation of 1-minute log returns (kalshi_trade.coinbase_sigma), or None under 20 returns."""
    rets = [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]
    if len(rets) < 20:
        return None
    mu = sum(rets) / len(rets)
    return math.sqrt(sum((x - mu) ** 2 for x in rets) / len(rets))


def signal(coin, t, price, strike, sigma, ask_up, ask_down):
    """-> (side or None, why, z). The Kalshi rule for one 15-minute window, t seconds in."""
    m = markets.MARKETS[coin]
    lo_m, hi_m = m["minutes"]
    minute = int(t // 60) + 1 if fin(t) else None
    if minute is None or not lo_m <= minute <= hi_m:
        return None, (f"enters in minutes {lo_m}-{hi_m}" if minute is None or minute < lo_m else "ended for this window"), None
    if not (fin(price) and fin(strike) and strike > 0):
        return None, "no price vs target yet", None
    lead = price / strike - 1
    if lead == 0:
        return None, "on the line", None
    side = "Up" if lead > 0 else "Down"
    if abs(lead) * 100 < RULE["min_dist_pct"] - EPS:
        return None, f"{side} only {abs(lead) * 100:.3f}% from the line, needs {RULE['min_dist_pct']}%", None
    if not (fin(sigma) and sigma > 0):
        return None, "no volatility yet (needs 20 one-minute candles)", None
    left = max(RULE["sec"] - t, 1.0)
    z = abs(lead) / (sigma * math.sqrt(left / 60))
    if z < m["z_min"] - EPS:
        return None, f"close call: {side} {z:.2f} volatility steps from the line, needs {m['z_min']}", round(z, 2)
    a = ask_up if side == "Up" else ask_down
    if not fin(a):
        return None, f"{side}: no live ask", round(z, 2)
    if not RULE["lo"] - EPS <= a <= RULE["hi"] + EPS:
        return None, f"{side} ask {a * 100:.0f}c, needs {RULE['lo'] * 100:.0f}-{RULE['hi'] * 100:.0f}c", round(z, 2)
    return side, f"{side} {z:.2f} steps clear at {a * 100:.0f}c", round(z, 2)


def stake_of(s):
    v = s.get("ca_stake")
    return float(v) if fin(v) and 1.0 <= v <= STAKE_MAX else 2.0


def cap_of(s):
    v = s.get("ca_cap")
    return float(v) if fin(v) and 1.0 <= v <= CAP_MAX else 10.0


def enabled(s, coin):
    return bool(s.get("ca_live")) and coin in markets.OTHERS and (s.get("ca_markets") or {}).get(coin) is True


def book_of(s):
    """The journal book coinauto trades in: "paper" while its own Paper switch (ca_paper) is on, else "real"."""
    return "paper" if (s or {}).get("ca_paper") is True else "real"


def day_state(now=None, rows=None, book="real"):
    now = now or time.time()
    rows = rows if rows is not None else journal.bets(now=now)
    d = journal.day_of(now)
    mine = [b for b in rows if b["book"] == book and b.get("strategy") == "coinauto"]
    closed = [b for b in mine if b["pnl"] is not None and b["closed_at"] and journal.day_of(b["closed_at"]) == d]
    open_ = [b for b in mine if b["pnl"] is None]
    return {"day": d, "pnl": round(sum(b["pnl"] for b in closed), 2), "n": len(closed),
            "won": sum(1 for b in closed if b["pnl"] > 0), "lost": sum(1 for b in closed if b["pnl"] <= 0),
            "open_usd": round(sum((b["buy_usd"] or 0) + (b["fee"] or 0) for b in open_), 2), "open_n": len(open_)}


def room(s, now=None, rows=None):
    st = day_state(now, rows, book_of(s))
    return round(cap_of(s) + min(0.0, st["pnl"]) - st["open_usd"], 2), st


def has_bet(slug, events=None, book="real"):
    return any(e.get("ev") == "fill" and e.get("book") == book and e.get("slug") == slug and e.get("strategy") == "coinauto"
               and e.get("action") == "BUY" for e in (events if events is not None else journal._events()))


def check_order(req, s, qty, limit, slug, now):
    """trade.check's gate for strategy "coinauto": its switches, 15-minute windows of a listed non-BTC market, the entry
    minutes, the price band, the stake, one bet a window, the day cap and the 3-loss halt."""
    if req.get("server") is not True:
        raise trade.Refused("coinauto orders come from the server only")
    w = journal.window_of(slug)
    if not w or w[2] != RULE["iv"] or w[3] not in markets.OTHERS:
        raise trade.Refused("coinauto trades 15-minute windows of the other coins only")
    if not s.get("ca_live"):
        raise trade.Refused("coinauto is OFF")
    if not enabled(s, w[3]):
        raise trade.Refused(f"coinauto is OFF for {markets.MARKETS[w[3]]['name']}")
    lo_m, hi_m = markets.MARKETS[w[3]]["minutes"]
    if not w[0] + (lo_m - 1) * 60 <= now <= w[0] + hi_m * 60:
        raise trade.Refused(f"coinauto enters in minutes {lo_m}-{hi_m} only")
    if limit > RULE["hi"] + EPS:
        raise trade.Refused(f"coinauto never pays over {RULE['hi'] * 100:.0f}c")
    if qty * limit > stake_of(s) + 0.01:
        raise trade.Refused(f"coinauto order ${qty * limit:.2f} is over its ${stake_of(s):.2f} stake")
    if has_bet(slug, book=book_of(s)):
        raise trade.Refused("coinauto already bought this window")
    left, st = room(s, now)
    if st["lost"] >= RULE["halt"]:
        raise trade.Refused(f"coinauto lost {st['lost']} today: stopped until midnight Chicago")
    cost = qty * limit + trade.FEE_COEF * qty * limit * (1 - limit)
    if cost > left + 0.005:
        raise trade.Refused(f"coinauto day cap: ${max(0.0, left):.2f} of ${cap_of(s):.0f} left")


def _get(url, timeout=4):
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "desk-polychart/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


SQ_FEED = "https://forex-data-feed.swissquote.com/public-quotes/bboquotes/instrument/{base}/USD"  # pyth_minutes.FEED
SQ_STALE_S = 180   # pyth_minutes.STALE_S: an older quote is no price (markets closed, weekend)


class Feed:
    """One market's live price and last hour of 1-minute closes, while its switch is on.
    ("cb", product): Coinbase ticker once a second + Coinbase 1-minute candles (kalshi_trade.coinbase_sigma).
    ("sq", base): Swissquote's public quote every 2 s (the Kalshi trader's gold/silver/WTI feed, pyth_minutes); it has no candles,
    so the minute closes are this feed's own last quote of each minute, and volatility needs 20 of them first."""

    def __init__(self, src, clock=time.time, get=_get):
        self.kind, self.sym = src if src else (None, None)
        self.clock, self.get = clock, get
        self.ticks, self.closes, self.closes_at, self.tick_at = [], [], 0.0, 0.0
        self.minutes = {}  # "sq": minute start -> last quote in it

    def _quote(self, now):
        if self.kind == "cb":
            return float(self.get(f"{COINBASE}/products/{self.sym}/ticker").get("price"))
        if self.kind == "sq":
            d = self.get(SQ_FEED.format(base=self.sym))
            prof = (d[0].get("spreadProfilePrices") or [])[0]
            ts = float(d[0].get("ts", now * 1000)) / 1000
            if now - ts > SQ_STALE_S:
                return None
            return (float(prof["bid"]) + float(prof["ask"])) / 2
        return None

    def update(self):
        now = self.clock()
        if self.kind is None:
            return
        if now - self.tick_at >= (1.0 if self.kind == "cb" else 2.0):
            self.tick_at = now
            try:
                px = self._quote(now)
                if px and px > 0 and math.isfinite(px):
                    self.ticks.append((int(now * 1000), px))
                    if self.kind == "sq":
                        self.minutes[int(now // 60 * 60)] = px
            except Exception:
                pass
            cut = int(now * 1000) - 120000
            self.ticks = [x for x in self.ticks if x[0] >= cut]
        if self.kind == "sq":
            cur = int(now // 60 * 60)
            self.minutes = {k: v for k, v in self.minutes.items() if k >= cur - 3700}
            done = sorted(k for k in self.minutes if k < cur)
            # a gap (missed minutes) breaks the run: volatility comes only from consecutive recorded minutes
            run = []
            for k in done:
                if run and k - run[-1] != 60:
                    run = []
                run.append(k)
            self.closes = [self.minutes[k] for k in run][-61:] if run and run[-1] == cur - 60 else []
            return
        if now - self.closes_at >= 30:
            try:
                rows = self.get(f"{COINBASE}/products/{self.sym}/candles?granularity=60")
                rows = sorted(rows, key=lambda r: r[0])[:-1]  # drop the still-forming minute
                self.closes, self.closes_at = [float(r[4]) for r in rows][-61:], now
            except Exception:
                pass

    def last(self, max_age_ms=5000):
        if self.ticks and self.clock() * 1000 - self.ticks[-1][0] < max_age_ms:
            return self.ticks[-1][1]
        return None


class Runner:
    def __init__(self, relay=None, clock=time.time, get=_get):
        self.relay, self.clock, self.get = relay, clock, get
        self.feeds = {c: Feed(markets.MARKETS[c]["feed"], clock, get) for c in markets.OTHERS}
        self.basis = {}    # (coin, start) -> Coinbase vs the app's target at the open
        self.targets = {}  # slug -> (target, fetched_at)
        self.done = set()
        self.next_at = 0.0
        self.lock = threading.Lock()
        self.status = {"on": False, "why": "starting", "at": None, "markets": {}}
        self.last_kind = {}

    def say(self, coin, why, **kw):
        with self.lock:
            self.status["markets"][coin] = {"why": why, "at": round(self.clock(), 1), **kw}
            self.status["at"] = round(self.clock(), 1)
        self.log_why(coin, why, kw.get("z"))
        return None

    def log_why(self, coin, why, z=None):
        if not trade.ORDER_LOG:
            return
        now = self.clock()
        start = int(now // RULE["sec"] * RULE["sec"])
        kind = re.sub(r"[-+]?\d+(\.\d+)?", "#", why)
        if self.last_kind.get(coin) == (start, kind):
            return
        self.last_kind[coin] = (start, kind)
        try:
            with open(os.path.join(os.path.dirname(trade.ORDER_LOG), "coinauto_reasons.jsonl"), "a") as f:
                f.write(json.dumps({"at": round(now, 1), "slug": slug_for(coin, start), "t": round(now - start, 1), "why": why, "z": z}) + "\n")
        except OSError:
            pass

    def target(self, slug):
        hit = self.targets.get(slug)
        if hit and (hit[0] or self.clock() - hit[1] < 3):
            return hit[0]
        v = None
        try:
            m = (self.get(f"{trade.GATEWAY}/v1/market/slug/{slug}") or {}).get("market") or {}
            a = m.get("assetPriceTerms") or {}
            ptb = a.get("priceToBeat")
            v = trade._num(ptb.get("value") if isinstance(ptb, dict) else ptb)
        except Exception:
            pass
        self.targets = {k: x for k, x in self.targets.items() if self.clock() - x[1] < 1800}
        self.targets[slug] = (v, self.clock())
        return v

    def top(self, slug):
        v = self.relay.get(slug) if self.relay else None
        if v and (fin(v.get("bid")) or fin(v.get("ask"))):
            return v.get("bid"), v.get("ask")
        return trade.fetch_top(slug)

    def step_coin(self, coin, s, now):
        start = int(now // RULE["sec"] * RULE["sec"])
        t = now - start
        slug = slug_for(coin, start)
        f = self.feeds[coin]
        if f.kind is None:
            self.done.add(slug)
            return self.say(coin, "no live price feed for this market: listed, never traded")
        f.update()
        tgt = self.target(slug) if t >= 1 else None
        if (coin, start) not in self.basis and tgt and f.ticks:
            b = mgauto.app_basis(f.ticks, start * 1000, tgt)
            if b is not None and abs(b) <= 0.005 * tgt:  # mgauto's $100 cap is for Bitcoin; here 0.5% of the line
                self.basis = {k: v for k, v in self.basis.items() if k[1] >= start - 1800}
                self.basis[(coin, start)] = b
        if slug in self.done:
            return None
        spot = f.last()
        price = spot + self.basis.get((coin, start), 0.0) if spot is not None else None
        lo_m = markets.MARKETS[coin]["minutes"][0]
        if t < (lo_m - 1) * 60:
            return self.say(coin, f"waiting for minute {lo_m}")
        bid, ask = self.top(slug)
        side, why, z = signal(coin, t, price, tgt, sigma_1m(f.closes), ask, 1 - bid if fin(bid) else None)
        if not side:
            return self.say(coin, why, z=z)
        left, st = room(s, now)
        if st["lost"] >= RULE["halt"]:
            self.done.add(slug)
            return self.say(coin, f"coinauto lost {st['lost']} today: stopped until midnight Chicago")
        stake = min(stake_of(s), left)
        if stake < 1.0:
            self.done.add(slug)
            return self.say(coin, f"day cap reached (${cap_of(s):.0f})")
        self.next_at = now + 1.1
        q = trade.quote({"slug": slug, "side": side, "action": "BUY", "usd": stake, "market": True, "server": True, "strategy": "coinauto", "fast": True})
        plan, tick, mq = q.get("plan") or {}, q.get("tick") or 0.01, q.get("min_qty") or 1.0
        if not (q.get("live") or s.get("ca_paper") is True) or not (plan.get("qty") or 0) > 0:
            return self.say(coin, f"{side}: no order, {plan.get('why_none') or 'nothing to buy at the price'}", z=z)
        limit = min(plan["limit"], trade.floor_to(RULE["hi"] + EPS, tick))
        qty = min(plan["qty"], trade.floor_to(stake / limit + EPS, mq))
        if (plan.get("best") or 0) > RULE["hi"] + EPS or qty <= 0:
            return self.say(coin, f"{side}: best offer {(plan.get('best') or 0) * 100:.0f}c is over {RULE['hi'] * 100:.0f}c", z=z)
        r = trade.place({"rule": "coinauto", "slug": slug, "side": side, "action": "BUY", "qty": qty, "limit": limit,
                         "nonce": f"ca-{os.urandom(6).hex()}", "strategy": "coinauto", "auto": True, "server": True,
                         "price": plan.get("best"), "ctx": {"z": z, "t": round(t, 1), "coin": coin}})
        if r.get("http") == -1 or r.get("filled"):  # filled, or no answer (it MAY have filled): never a second order here
            self.done.add(slug)
        if r.get("filled"):
            return self.say(coin, f"{'PAPER ' if r.get('paper') else ''}bought {r['filled']:.2f} {side} at {r['avg'] * 100:.0f}c = ${r['usd']:.2f}", z=z)
        return self.say(coin, f"{side}: not filled, {r.get('error') or 'the price moved'}", z=z)

    def step(self):
        now = self.clock()
        s = trade.settings()
        import account
        paper = s.get("ca_paper") is True  # paper needs no key and no live switch: nothing is ever sent
        on = bool(s.get("ca_live") and (paper or (s.get("live") and account.configured())))
        with self.lock:
            self.status["on"], self.status["paper"] = on, paper
            self.status["stake"], self.status["cap"] = stake_of(s), cap_of(s)
        for coin in markets.OTHERS:
            if not on or not enabled(s, coin):
                self.say(coin, "OFF" if on else "coinauto is OFF" if not s.get("ca_live") else "trading is OFF" if not s.get("live") else "no key saved")
                continue
            if now < self.next_at:
                continue
            self.step_coin(coin, s, now)
        self.done = {x for x in self.done if (journal.window_of(x) or (0,))[0] >= now - 3600}

    def run(self, period=0.5):
        while True:
            t0 = self.clock()
            try:
                self.step()
            except trade.Refused as e:
                with self.lock:
                    self.status["why"] = f"refused: {e}"
                self.next_at = self.clock() + (1.1 if "one order a second" in str(e) else 30)
            except Exception as e:  # never echo anything that could hold the key
                with self.lock:
                    self.status["why"] = f"error: {type(e).__name__}"
                self.next_at = self.clock() + 5
            time.sleep(max(0.2, period - (self.clock() - t0)))


RUNNER = None


def start_thread(relay=None):
    global RUNNER
    RUNNER = Runner(relay)
    threading.Thread(target=RUNNER.run, name="coinauto", daemon=True).start()
    return RUNNER


def status(now=None):
    out = {"running": bool(RUNNER)}
    if RUNNER:
        with RUNNER.lock:
            out.update(json.loads(json.dumps(RUNNER.status)))
    try:
        s = trade.settings()
        left, st = room(s, now)
        out.update({"today": st, "room": left, "ca_paper": s.get("ca_paper") is True, "book": book_of(s), "stake": stake_of(s), "cap": cap_of(s), "ca_live": bool(s.get("ca_live")),
                    "ca_markets": s.get("ca_markets"), "list": {c: markets.MARKETS[c]["name"] for c in markets.OTHERS}})
    except Exception as e:
        out["today_error"] = type(e).__name__
    return out
