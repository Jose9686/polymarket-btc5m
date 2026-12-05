"""wallets.py — the trader-rating bot (the owner, 2026-12-01: "could we rate the traders and how accurate they been based on the
past windows", "this has to be routinely done so make a python bot for that"). READ ONLY: it never imports trade.py and never
places, sizes or cancels anything. Auto does not read it until the out-of-sample test below says PASS and the owner turns a switch on.

What it does, inside serve.py on the server (a daemon thread, like xfollow.py):
  1. Every 30 minutes, downloads every settled polymarket.com BTC 5-minute window of the last DAYS days that it does not have
     yet: Gamma /events?slug=btc-updown-5m-<start> (result, conditionId) and Data API v2 /v2/trades?condition=<cid>&taker_only=true
     (every taker trade, with the wallet). Cache: <cache>/wallets/w/<start>.json, windows older than KEEP_DAYS are deleted.
  2. Once a day (and at start if the last rating is older than a day), re-rates every wallet and re-runs the test:
       TRAIN = the first 60% of the days, TEST = the rest. A wallet is rated on TRAIN by the t-stat of its dollar-weighted
       profit per $ after the US fee (every trade held to the result), at least MIN_WIN windows (see rate()). Then on TEST:
       - follow: copy the first trade a top-25 wallet makes (0:00-4:30) at its price + 1c, US fee 0.085, hold;
       - boost (the owner: "use it as another to increase the position"): the favourite's result minus its price minus the fee, in
         windows where the top 25 are on the favourite's side so far, at 1:00 / 2:00 / 3:00 / 4:00.
       verdict PASS only when the boost's 'agree' result is above zero by two standard errors at 2 or more of those seconds.
     Then the top wallets are re-rated on ALL days for live use. Written to <cache>/wallets/ratings.json.
  3. While the live window is open, every LIVE_EVERY s, reads that window's newest trades and adds up what the top 25 wallets
     have bought for each side so far: GET /api/wallets -> {"live": {"up", "down", "lean", "lag_s"}, "rating": {...}}.
     lag_s is how many seconds behind the Data API was, measured on every poll, because a signal is only as good as its delay.

Why polymarket.com: Polymarket US's market feed carries prices only, no trader id. The two venues settle on different prices
(Chainlink vs BRTI), so a wallet's skill here is a proxy for the app.
"""
import json
import math
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

GAMMA, DATA = "https://gamma-api.polymarket.com", "https://data-api.polymarket.com"
UA = {"User-Agent": "Mozilla/5.0 (desk research; wallets.py)"}
DAYS, KEEP_DAYS, MIN_WIN, TOP_N, LAST_SEC, TRAIN_FRAC = 14, 21, 50, 25, 270, 0.6
FEE, SLIP, CHECKS = 0.085, 0.01, (60, 120, 180, 240)
MAX_PX = 0.95  # rating ignores trades whose side cost over 95c
FETCH_EVERY, RATE_EVERY, LIVE_EVERY = 1800, 86400, 5
DIR = None
STATE = {"rating": None, "live": None, "fetch": None, "error": None}
LOCK = threading.Lock()


def _get(url, tries=3):
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=15) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code in (400, 404):
                return None
        except Exception:
            pass
        time.sleep(1.5 * (i + 1))
    return None


def favours(side, outcome):
    return outcome if side == "BUY" else ("Down" if outcome == "Up" else "Up")


def favour_usd(side, price, size):
    """What the position costs: BUY k at p = p x s; SELL k at p = buying the other side at 1 - p."""
    return price * size if side == "BUY" else (1 - price) * size


def trade_row(t, outs=("Up", "Down")):
    """A Data API trade -> [ts, wallet, side, outcome, price, size]. v2 (v1 retired 2026-11) is snake_case; v1 names still read."""
    out = t.get("outcome")
    oi = t.get("outcome_index", t.get("outcomeIndex"))
    if out not in ("Up", "Down") and oi is not None and str(oi).isdigit() and int(oi) < len(outs):
        out = outs[int(oi)]
    wal = t.get("proxy_wallet") or t.get("proxyWallet") or ""
    return [int(float(t["timestamp"])), str(wal).lower(), str(t.get("side", "")).upper(), out, float(t["price"]), float(t["size"])]


def trades_page(cid, cursor=None, limit=500, tries=3):
    """One page of Data API v2 /trades for a market, newest first -> (rows, next_cursor or None), or (None, None) on failure."""
    q = f"{DATA}/v2/trades?condition={cid}&taker_only=true&limit={limit}"
    if cursor:
        q += "&cursor=" + urllib.parse.quote(str(cursor))
    r = _get(q, tries=tries)
    if r is None:
        return None, None
    data = r if isinstance(r, list) else (r.get("data") or [])
    pg = {} if isinstance(r, list) else (r.get("pagination") or {})
    nxt = None if pg.get("has_more") is False else pg.get("next_cursor")
    return data, nxt


def market_of(start):
    ev = _get(f"{GAMMA}/events?slug=btc-updown-5m-{start}")
    m = ((ev or [{}])[0].get("markets") or [None])[0] if ev else None
    return m


def fetch_window(start, path):
    m = market_of(start)
    if not m or not m.get("closed"):
        return False
    outs = json.loads(m.get("outcomes") or "[]")
    prices = [float(x) for x in json.loads(m.get("outcomePrices") or "[]")]
    if len(outs) != 2 or sorted(prices) != [0.0, 1.0]:
        return False
    rows, cursor, pages = [], None, 0
    while pages < 40:
        page, cursor = trades_page(m["conditionId"], cursor)
        if page is None:
            return False  # API failure: do not cache an empty window, try again next pass
        rows += [trade_row(t, outs) for t in page]
        pages += 1
        if not cursor or not page:
            break
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"start": start, "winner": outs[prices.index(1.0)], "capped": bool(cursor), "trades": rows}, f)
    os.replace(tmp, path)
    return True


def fetch_new(wdir, now=None, days=DAYS, limit=None):
    now = now or time.time()
    os.makedirs(wdir, exist_ok=True)
    end = int(now) // 300 * 300 - 600
    have = set(os.listdir(wdir))
    got = 0
    for s in range(end - int(days * 86400) // 300 * 300, end, 300):
        if f"{s}.json" not in have and fetch_window(s, os.path.join(wdir, f"{s}.json")):
            got += 1
            if limit and got >= limit:
                break
    for f in have:  # prune
        if f.endswith(".json") and f[:-5].isdigit() and int(f[:-5]) < now - KEEP_DAYS * 86400:
            os.remove(os.path.join(wdir, f))
    return got


def load(wdir, now=None, days=DAYS):
    now = now or time.time()
    W = []
    for f in os.listdir(wdir):
        if f.endswith(".json") and f[:-5].isdigit() and int(f[:-5]) >= now - days * 86400 - 600:
            try:
                w = json.load(open(os.path.join(wdir, f)))
            except Exception:
                continue
            if w.get("trades"):
                W.append(w)
    W.sort(key=lambda w: w["start"])
    return W


# ---------------- rating and the out-of-sample test ----------------
def per_wallet(W):
    """{wallet: [(pnl, usd, fee, px_usd), ...]}, one entry per window: profit held to the result, dollars in, the US fee on
    those trades, and dollars x entry price (for the dollar-weighted average entry). Trades whose side cost over MAX_PX are left out."""
    per = {}
    for w in W:
        agg = {}
        for ts, wal, side, out, p, s in (r[:6] for r in w["trades"]):
            if out not in ("Up", "Down") or side not in ("BUY", "SELL"):
                continue
            q = p if side == "BUY" else 1 - p
            if q > MAX_PX:
                continue  # near-certain buys (99c in the last seconds) win ~100% at ~+1c and swamped the table (first run, 12-02)
            won = 1.0 if out == w["winner"] else 0.0
            usd = favour_usd(side, p, s)
            a = agg.setdefault(wal, [0.0, 0.0, 0.0, 0.0])
            a[0] += s * (won - p) if side == "BUY" else s * (p - won)
            a[1] += usd
            a[2] += FEE * s * p * (1 - p)
            a[3] += q * usd
        for wal, a in agg.items():
            if a[1] > 0:
                per.setdefault(wal, []).append(tuple(a))
    return per


def rate(W):
    """Score = t-stat of the wallet's DOLLAR-weighted profit per $1 AFTER the US fee (2026-12-02, the owner's check of the table:
    the old equal-weight score ranked wallets that won many small windows and lost on their big ones, and 20-window 93c
    buyers with 100% wins). mu = sum(profit - fee) / sum($); its standard error comes from the windows' residuals, and is never
    smaller than the spread a bet at the wallet's own average entry q must have, sqrt((1-q)/q) per $1, over the effective
    number of windows. So 20 straight wins at 94c score about 1, not 7."""
    out = []
    for wal, xs in per_wallet(W).items():
        if len(xs) < MIN_WIN:
            continue
        P = sum(x[0] for x in xs); U = sum(x[1] for x in xs); F = sum(x[2] for x in xs); Q = sum(x[3] for x in xs) / U
        mu = (P - F) / U
        resid = math.sqrt(sum(((p - f) - mu * u) ** 2 for p, u, f, _ in xs)) / U
        n_eff = U * U / sum(u * u for _, u, _, _ in xs)
        floor = math.sqrt(max(1e-6, (1 - Q) / Q)) / math.sqrt(n_eff)
        se = max(resid, floor)
        out.append({"wallet": wal, "n": len(xs), "win_rate": round(sum(1 for x in xs if x[0] > 0) / len(xs), 3),
                    "pnl": round(P, 2), "fee": round(F, 2), "usd": round(U, 2), "entry": round(Q, 3),
                    "per_usd": round(mu, 4), "t": round(mu / se, 2)})
    out.sort(key=lambda d: -d["t"])
    return out


def mean_se(xs):
    if len(xs) < 2:
        return {"n": len(xs), "mean": None, "se": None}
    mu = sum(xs) / len(xs)
    sd = math.sqrt(sum((x - mu) ** 2 for x in xs) / (len(xs) - 1))
    return {"n": len(xs), "mean": round(mu, 4), "se": round(sd / math.sqrt(len(xs)), 4)}


def follow(W, wallets):
    res = []
    for w in W:
        for ts, wal, side, out, p, s in sorted(r[:6] for r in w["trades"]):
            if wal in wallets and out in ("Up", "Down") and side in ("BUY", "SELL") and 0 <= ts - w["start"] <= LAST_SEC:
                px = (p if side == "BUY" else 1 - p) + SLIP
                if 0.02 < px < 0.99:
                    res.append((1.0 if favours(side, out) == w["winner"] else 0.0) / px - 1 - FEE * (1 - px))
                break
    return res


def boost(W, wallets, t):
    """{agree|none|oppose: [won - favourite price - fee per $ of shares]} at second t, by the top wallets' net flow so far."""
    out = {"agree": [], "none": [], "oppose": []}
    for w in W:
        up_px, net = None, 0.0
        for ts, wal, side, o, p, s in sorted(r[:6] for r in w["trades"]):
            if ts - w["start"] >= t:
                break
            if o not in ("Up", "Down") or side not in ("BUY", "SELL"):
                continue
            up_px = p if o == "Up" else 1 - p
            if wal in wallets and ts >= w["start"]:
                usd = favour_usd(side, p, s)
                net += usd if favours(side, o) == "Up" else -usd
        if up_px is None or not 0.03 < up_px < 0.97:
            continue
        fav = "Up" if up_px >= 0.5 else "Down"
        fp = up_px if fav == "Up" else 1 - up_px
        rel = net if fav == "Up" else -net
        out["agree" if rel > 0 else "oppose" if rel < 0 else "none"].append((1.0 if w["winner"] == fav else 0.0) - fp - FEE * fp * (1 - fp))
    return out


def evaluate(W, now=None):
    days = sorted({w["start"] // 86400 for w in W})
    if len(days) < 3 or len(W) < 300:
        return {"updated": now or time.time(), "verdict": "TOO EARLY", "windows": len(W), "days": len(days), "top": []}
    cut = days[int(len(days) * TRAIN_FRAC)]
    tr = [w for w in W if w["start"] // 86400 < cut]
    te = [w for w in W if w["start"] // 86400 >= cut]
    rated = rate(tr)
    top = {d["wallet"] for d in rated[:TOP_N]}
    b = {t: {k: mean_se(v) for k, v in boost(te, top, t).items()} for t in CHECKS}
    passes = sum(1 for t in CHECKS if b[t]["agree"]["mean"] is not None and b[t]["agree"]["mean"] - 2 * b[t]["agree"]["se"] > 0)
    return {"updated": now or time.time(), "windows": len(W), "days": len(days), "train_windows": len(tr), "test_windows": len(te),
            "rated_wallets": len(rated), "follow_test": mean_se(follow(te, top)), "follow_train": mean_se(follow(tr, top)),
            "boost_test": b, "boost_checks_passed": passes, "verdict": "PASS" if passes >= 2 else "FAIL",
            "top": rate(W)[:TOP_N]}  # live use: rated on every day we have


# ---------------- live: what the top wallets are doing in the open window ----------------
def live_flow(trades, start, wallets, now):
    up = down = 0.0
    newest = None
    for ts, wal, side, out, p, s in (r[:6] for r in trades):
        newest = ts if newest is None or ts > newest else newest
        if wal in wallets and ts >= start and out in ("Up", "Down") and side in ("BUY", "SELL"):
            usd = favour_usd(side, p, s)
            if favours(side, out) == "Up":
                up += usd
            else:
                down += usd
    lean = "Up" if up > down else "Down" if down > up else None
    return {"start": start, "up": round(up, 2), "down": round(down, 2), "lean": lean,
            "lag_s": round(now - newest, 1) if newest else None, "at": now}


def _live_loop():
    cid_of = {}
    while True:
        try:
            now = time.time()
            start = int(now) // 300 * 300
            r = STATE.get("rating") or {}
            top = {d["wallet"] for d in r.get("top", [])}
            if top:
                if start not in cid_of:
                    m = market_of(start)
                    cid_of = {start: m.get("conditionId") if m else None}
                cid = cid_of.get(start)
                page = trades_page(cid, tries=1)[0] if cid else None
                if page is not None:
                    with LOCK:
                        STATE["live"] = live_flow([trade_row(t) for t in page], start, top, time.time())
        except Exception as e:
            STATE["error"] = f"live: {type(e).__name__}"
        time.sleep(LIVE_EVERY)


def _main_loop():
    wdir = os.path.join(DIR, "w")
    path = os.path.join(DIR, "ratings.json")
    try:
        STATE["rating"] = json.load(open(path))
    except Exception:
        pass
    last_fetch = 0
    while True:
        try:
            now = time.time()
            if now - last_fetch >= FETCH_EVERY:
                got = fetch_new(wdir, now)
                last_fetch = now
                STATE["fetch"] = {"at": now, "new_windows": got}
            r = STATE.get("rating")
            if not r or now - r.get("updated", 0) >= RATE_EVERY:
                r = evaluate(load(wdir, now), now)
                tmp = path + ".tmp"
                with open(tmp, "w") as f:
                    json.dump(r, f)
                os.replace(tmp, path)
                with LOCK:
                    STATE["rating"] = r
            STATE["error"] = None
        except Exception as e:
            STATE["error"] = f"{type(e).__name__}: {e}"[:200]
        time.sleep(60)


def start_thread(cache_dir):
    global DIR
    DIR = os.path.join(cache_dir, "wallets")
    os.makedirs(os.path.join(DIR, "w"), exist_ok=True)
    threading.Thread(target=_main_loop, name="wallets", daemon=True).start()
    threading.Thread(target=_live_loop, name="wallets-live", daemon=True).start()


def status():
    with LOCK:
        r = STATE.get("rating") or {}
        return {"rating": {k: v for k, v in r.items() if k != "top"}, "top": r.get("top", [])[:10], "live": STATE.get("live"),
                "fetch": STATE.get("fetch"), "error": STATE.get("error"), "auto_uses_it": False}
