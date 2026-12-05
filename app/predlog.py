"""The window view's predictions, written down and scored (the owner, 2026-11-19: "track your predictions and how it
turns over by window by hour and by 6 and by day ... for both").

Runs inside serve.py as one background thread, so the record keeps going when no phone has the page open.
For BTC 5-minute and 15-minute Up/Down windows on polymarket.com it records, at 20/40/60/80% of each window:
  - the page's model P(Up): the same random walk as js/window_model.js model() (60-second average finish,
    carry-over 0), with the strike from polymarket.com (Chainlink TWAP, crypto-price) and the price from
    Coinbase moved onto Chainlink's level by the gap measured over the minute before the open;
  - Polymarket's own Up price (CLOB midpoint): the market's prediction, to compare against;
  - on 15-minute windows, Kalshi's Up (Yes) mid and strike.
Each window is scored on Polymarket's winner (Gamma events: outcomePrices once resolved). Kalshi's result is
kept beside it. Public data only: no key, no order, nothing that can trade.

Records: <cache-dir>/preds/<5m|15m>.jsonl, one line per finished window. summary() buckets them by hour, 6 hours
and day (UTC).
"""
import json
import math
import os
import threading
import time
import urllib.request

import patterns

IVS = {"5m": 300, "15m": 900}
CPS = (0.2, 0.4, 0.6, 0.8)  # checkpoints, fraction of the window
AVG_SEC = 60
GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
WEB = "https://polymarket.com"
COINBASE = "https://api.exchange.coinbase.com"
KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
RESOLVE_GIVE_UP = 3 * 3600
# Next-window forecast (the owner, 2026-11-20: "predict the next window as well"). The next window's strike is this window's
# close, so it starts at 50/50 by construction; the only measured lean is a small reversal. Measured on 52,645 BTC
# 5-minute windows, 2026-04-30..10-30 (research/btc5m_data, Polymarket winners): the result repeated the previous one
# 49.54% of the time; after 2 the same in a row 49.25% (n 26,078), after 3+ 48.89% (n 12,842). Standard error ~0.3-0.45
# points, so this is a coin flip with a lean, and the page says so. 15-minute windows have no such measurement: 50%.
PERSIST = {"5m": {1: 0.4954, 2: 0.4925, 3: 0.4889}}
PERSIST_N = {"5m": {1: 52645, 2: 26078, 3: 12842}}


def http_json(url, timeout=8):
    req = urllib.request.Request(url, headers={"User-Agent": "desk-polychart-predlog/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


# ---------------- the model (same as js/window_model.js) ----------------
def ncdf(x):
    if not math.isfinite(x):
        return 1.0 if x > 0 else 0.0
    t = 1 / (1 + 0.2316419 * abs(x))
    d = 0.3989423 * math.exp(-x * x / 2)
    p = d * t * (0.3193815 + t * (-0.3565638 + t * (1.781478 + t * (-1.821256 + t * 1.330274))))
    return 1 - p if x >= 0 else p


def sigma5m_bps(closes):
    r = [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]
    if len(r) < 30:
        return None
    m = sum(r) / len(r)
    return math.sqrt(sum((x - m) ** 2 for x in r) / len(r)) * math.sqrt(5) * 1e4


def model_pup(price, strike, sig5, left, so_far=None, avg=AVG_SEC):
    if not (price > 0 and strike > 0 and sig5 and sig5 > 0):
        return None
    left = max(0.0, left)
    sd1 = price * sig5 / 1e4 / math.sqrt(300)
    if left <= avg:
        n = so_far[1] if so_far and so_far[1] > 0 else 0
        k = min(n, avg - left) if n else avg - left
        done = so_far[0] / so_far[1] if n else price
        proj = (k * done + left * price) / ((k + left) or 1)
        exp = (left / ((k + left) or 1)) * sd1 * math.sqrt(max(left, 1e-9) / 3)
    else:
        proj = price
        exp = sd1 * math.sqrt(left - avg + avg / 3)
    if exp <= 1e-9:
        return 1.0 if proj > strike else 0.0 if proj < strike else 0.5
    return ncdf((proj - strike) / exp)


# ---------------- the recorder ----------------
class PredLog:
    def __init__(self, root, fetch=http_json, clock=time.time, coin="btc"):
        self.dir = os.path.join(root, "preds")
        os.makedirs(self.dir, exist_ok=True)
        self.fetch, self.clock, self.coin = fetch, clock, coin
        self.cb = []  # (ts, price) Coinbase samples, last 10 minutes
        self.sig, self.sig_at = None, 0
        self.open = {}  # (iv, start) -> record in progress
        self.lock = threading.Lock()
        self.last_err = None
        self.last_bar, self.live_pats, self._w, self._w_at, self._fc = None, [], {}, {}, {}
        self._saved_at = 0
        self.recent = {}  # iv -> {start: winner} of the last few scored windows
        self._restore()

    # windows in progress survive a restart of serve.py (a deploy used to drop them)
    def _state_path(self):
        return os.path.join(self.dir, "open.json")

    def _restore(self):
        try:
            with open(self._state_path()) as f:
                recs = json.load(f)
            now = self.clock()
            for r in recs:
                if now - r["start"] < RESOLVE_GIVE_UP + 900:
                    r.setdefault("pats", [])
                    self.open[(r["iv"], r["start"])] = r
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def _save(self, now):
        if now - self._saved_at < 10:
            return
        self._saved_at = now
        tmp = self._state_path() + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(list(self.open.values()), f)
            os.replace(tmp, self._state_path())
        except OSError:
            pass

    def path(self, iv):
        return os.path.join(self.dir, f"{iv}.jsonl")

    def _get(self, url):
        try:
            return self.fetch(url)
        except Exception as e:  # network blips are normal; the next tick tries again
            self.last_err = f"{type(e).__name__}: {url.split('?')[0]}"
            return None

    def sample(self, now):
        j = self._get(f"{COINBASE}/products/{self.coin.upper()}-USD/ticker")
        try:
            p = float(j["price"])
        except Exception:
            return
        self.cb.append((now, p))
        self.cb = [x for x in self.cb if x[0] >= now - 600]
        if now - self.sig_at >= 60:
            rows = self._get(f"{COINBASE}/products/{self.coin.upper()}-USD/candles?granularity=60")
            if isinstance(rows, list) and rows:
                cut = now // 60 * 60
                closes = [float(r[4]) for r in sorted((r for r in rows if r[0] < cut), key=lambda r: r[0])[-61:]]
                self.sig, self.sig_at = sigma5m_bps(closes), now

    def _avg(self, a, b):
        xs = [p for t, p in self.cb if a <= t <= b]
        return (sum(xs) / len(xs), len(xs)) if xs else None

    def _strike(self, rec):
        iv, st = rec["iv"], rec["start"]
        variant = "fiveminute" if iv == "5m" else "fifteen"
        j = self._get(f"{WEB}/api/crypto/crypto-price?symbol={self.coin.upper()}&eventStartTime={iso(st)}&variant={variant}"
                      f"&endDate={iso(st + IVS[iv])}&twapEnabled=true&twapLookbackSeconds=60")
        v = (j or {}).get("openPrice")
        if isinstance(v, (int, float)) and v > 0:
            rec["strike"] = round(float(v), 2)

    def _tokens(self, rec):
        j = self._get(f"{GAMMA}/events?slug={self.coin}-updown-{rec['iv']}-{rec['start']}")
        try:
            m = j[0]["markets"][0]
            outs, toks = json.loads(m["outcomes"]), json.loads(m["clobTokenIds"])
            rec["up_token"] = toks[outs.index("Up")]
        except Exception:
            pass

    def _poly_mid(self, rec):
        if not rec.get("up_token"):
            self._tokens(rec)
        if not rec.get("up_token"):
            return None
        j = self._get(f"{CLOB}/midpoint?token_id={rec['up_token']}")
        try:
            return round(float(j["mid"]), 4)
        except Exception:
            return None

    def _kalshi(self, start, settled=False):
        j = self._get(f"{KALSHI}/markets?series_ticker=KX{self.coin.upper()}15M&status={'settled' if settled else 'open'}&limit=8")
        for m in (j or {}).get("markets") or []:
            if m.get("open_time") == iso(start):
                return m
        return None

    def model_now(self, rec, now):
        """(P(Up), price at Chainlink level) for this window right now, or (None, None)."""
        sec = IVS[rec["iv"]]
        left = rec["start"] + sec - now
        basis = rec.get("basis")
        if basis is None and rec.get("strike"):
            pre = self._avg(rec["start"] - 60, rec["start"])
            if pre and pre[1] >= 5:
                basis = rec["basis"] = round(rec["strike"] - pre[0], 2)
        last = self.cb[-1][1] if self.cb and now - self.cb[-1][0] < 10 else None
        price = last + (basis or 0) if last else None
        so_far = None
        if left <= AVG_SEC:
            a = self._avg(rec["start"] + sec - AVG_SEC, now)
            so_far = (a[0] * a[1] + (basis or 0) * a[1], a[1]) if a else None
        p = model_pup(price, rec.get("strike"), self.sig, left, so_far) if rec.get("strike") else None
        return p, price

    def _result(self, iv, st, now):
        """A window's result: Polymarket's once scored, else the model's side right now (the settlement lags 5-8 min)."""
        if iv not in self.recent:
            self.recent[iv] = {r["start"]: r.get("winner") for r in self.rows(iv)[-6:]}
        rec = self.open.get((iv, st))
        if rec and rec.get("winner") in ("Up", "Down"):
            return rec["winner"], 1.0
        w = self.recent[iv].get(st)
        if w in ("Up", "Down"):
            return w, 1.0
        if rec and rec.get("strike"):
            p, _ = self.model_now(rec, now)
            if p is not None:
                return ("Up" if p >= 0.5 else "Down"), max(p, 1 - p)
        return None, None

    def next_forecast(self, iv, cur, now):
        """P(Up) for the window after the one starting at cur: the measured reversal lean, weighted by how sure the
        current window's side is. {start, pUp, k (same results in a row, current included), same, n}."""
        sec = IVS[iv]
        side, conf = self._result(iv, cur, now)
        table = PERSIST.get(iv)
        if side is None or not table:
            return {"start": cur + sec, "pUp": 0.5, "k": 0, "same": None, "n": 0, "side": side}
        k = 1
        while k < 3:
            s2, _ = self._result(iv, cur - k * sec, now)
            if s2 != side:
                break
            k += 1
        same = table[k]
        p_same = 0.5 + (same - 0.5) * (2 * conf - 1)
        p_up = p_same if side == "Up" else 1 - p_same
        return {"start": cur + sec, "pUp": round(p_up, 4), "k": k, "same": same, "n": PERSIST_N[iv][k], "side": side}

    def on_patterns(self, now):
        """Check the newest finished 15 s bar for chart patterns; log each one once per window it falls in."""
        bars = patterns.bars_from(self.cb, now)
        if not bars or bars[-1]["t"] == self.last_bar:
            return
        self.last_bar = bars[-1]["t"]
        found = patterns.detect(bars, self.sig)
        for name in found:
            d = patterns.NAMES[name]
            shown = None
            for (iv, st), rec in self.open.items():
                sec = IVS[iv]
                if not (st <= now < st + sec - 30) or any(x["name"] == name for x in rec["pats"]):
                    continue
                pu, price = self.model_now(rec, now)
                rec["pats"].append({"name": name, "dir": d, "at": int(now - st), "pUp": round(pu, 4) if pu is not None else None, "poly": self._poly_mid(rec)})
                if iv == "5m":
                    shown = price
            self.live_pats.append({"t": int(self.last_bar + patterns.BAR), "name": name, "label": patterns.LABEL[name], "dir": d,
                                   "price": round(shown if shown else bars[-1]["c"], 2)})
        self.live_pats = [x for x in self.live_pats if x["t"] >= now - 3600][-60:]

    def live(self, iv, now=None):
        """For the page: patterns of the last hour, and the weights that are allowed to move the Likely %."""
        now = self.clock() if now is None else now
        if now - self._w_at.get(iv, 0) > 120:
            rows = self.rows(iv, since=now - 14 * 86400)
            self._w[iv] = pattern_stats(rows)
            self._fc[iv] = forecast_stats(rows)
            self._w_at[iv] = now
        st = self._w[iv]
        sec = IVS[iv]
        cur = int(now // sec * sec)
        with self.lock:
            nxt = self.next_forecast(iv, cur, now)
            rec = self.open.get((iv, cur)) or {}
            opened = rec.get("open")
            pre = rec.get("pre")
        return {"iv": iv, "patterns": self.live_pats, "weights": {k: v["w"] for k, v in st.items() if v["active"]},
                "n": {k: v["n"] for k, v in st.items()}, "min_n": patterns.MIN_N,
                "next": nxt, "open": opened, "pre": pre, "forecasts": self._fc.get(iv)}

    def checkpoint(self, rec, i, now):
        sec = IVS[rec["iv"]]
        left = rec["start"] + sec - now
        basis = rec.get("basis")
        if basis is None and rec.get("strike"):
            pre = self._avg(rec["start"] - 60, rec["start"])
            if pre and pre[1] >= 5:
                basis = rec["basis"] = round(rec["strike"] - pre[0], 2)
        last = self.cb[-1][1] if self.cb and now - self.cb[-1][0] < 10 else None
        price = last + (basis or 0) if last else None
        so_far = None
        if left <= AVG_SEC:
            a = self._avg(rec["start"] + sec - AVG_SEC, now)
            so_far = (a[0] * a[1] + (basis or 0) * a[1], a[1]) if a else None
        p = model_pup(price, rec.get("strike"), self.sig, left, so_far) if rec.get("strike") else None
        cp = {"at": int(round(CPS[i] * sec)), "pUp": round(p, 4) if p is not None else None,
              "price": round(price, 2) if price else None, "poly": self._poly_mid(rec), "sig": round(self.sig, 2) if self.sig else None}
        if rec["iv"] == "15m":
            k = self._kalshi(rec["start"])
            if k:
                try:
                    cp["kalshi"] = round((float(k["yes_bid_dollars"]) + float(k["yes_ask_dollars"])) / 2, 4)
                except Exception:
                    pass
                rec["kalshi_strike"] = k.get("floor_strike")
        rec["cps"][i] = cp

    def resolve(self, rec, now):
        j = self._get(f"{GAMMA}/events?slug={self.coin}-updown-{rec['iv']}-{rec['start']}")
        try:
            ev = j[0]
            m = ev["markets"][0]
            prices, outs = json.loads(m["outcomePrices"]), json.loads(m["outcomes"])
            meta = ev.get("eventMetadata") or {}
            if ev.get("closed") or m.get("closed"):
                hi = max(range(len(prices)), key=lambda k: float(prices[k]))
                if float(prices[hi]) >= 0.99:
                    rec["winner"] = outs[hi]
                    rec["winner_src"] = "polymarket"
                    if meta.get("priceToBeat"):
                        rec["strike"] = round(float(meta["priceToBeat"]), 2)
                    if meta.get("finalPrice"):
                        rec["close"] = round(float(meta["finalPrice"]), 2)
        except Exception:
            pass
        if rec["iv"] == "15m" and "kalshi_result" not in rec:
            k = self._kalshi(rec["start"], settled=True)
            if k and k.get("result") in ("yes", "no"):
                rec["kalshi_result"] = "Up" if k["result"] == "yes" else "Down"
                rec["kalshi_strike"] = k.get("floor_strike")
                try:
                    rec["kalshi_close"] = float(k.get("expiration_value"))
                except (TypeError, ValueError):
                    pass
        return bool(rec.get("winner"))

    def write(self, rec):
        out = {k: v for k, v in rec.items() if k not in ("up_token", "basis_n", "tried")}
        with open(self.path(rec["iv"]), "a") as f:
            f.write(json.dumps(out, separators=(",", ":")) + "\n")
        r = self.recent.setdefault(rec["iv"], {})
        r[rec["start"]] = rec.get("winner")
        for k in sorted(r)[:-6]:
            del r[k]

    def tick(self, now=None):
        now = self.clock() if now is None else now
        self.sample(now)
        with self.lock:
            for iv, sec in IVS.items():
                st = int(now // sec * sec)
                if (iv, st) not in self.open:
                    rec = {"iv": iv, "start": st, "cps": [None] * len(CPS), "pats": [], "tried": 0}
                    if (iv, st - sec) in self.open and now - st < 30:  # the forecast made before this window opened
                        f = self.next_forecast(iv, st - sec, now)
                        if f.get("side"):
                            rec["pre"] = {"pUp": f["pUp"], "k": f["k"]}
                    self.open[(iv, st)] = rec
            self.on_patterns(now)
            for key, rec in list(self.open.items()):
                iv, st = key
                sec = IVS[iv]
                if not rec.get("strike") and now >= st + 2 and now - rec["tried"] >= 5 and now < st + sec:
                    rec["tried"] = now
                    self._strike(rec)
                if rec.get("strike") and "open" not in rec and st + 2 <= now < st + 30:
                    p, price = self.model_now(rec, now)  # the whole-window forecast, made at the open
                    if p is not None:
                        rec["open"] = {"at": int(now - st), "pUp": round(p, 4), "price": round(price, 2) if price else None,
                                       "sig": round(self.sig, 2) if self.sig else None}
                for i, f in enumerate(CPS):
                    t = st + f * sec
                    if rec["cps"][i] is None and t <= now < t + 30:
                        self.checkpoint(rec, i, now)
                if now >= st + sec + 20 and now - rec.get("res_at", 0) >= 30:
                    rec["res_at"] = now
                    done = self.resolve(rec, now)
                    if done and (iv == "5m" or "kalshi_result" in rec or now >= st + sec + 600):
                        if any(rec["cps"]):  # a window the server joined late has no prediction to score
                            self.write(rec)
                        del self.open[key]
                    elif now >= st + sec + RESOLVE_GIVE_UP:
                        rec["winner"] = None
                        if any(rec["cps"]):
                            self.write(rec)
                        del self.open[key]

    def tick_and_save(self, now):
        self.tick(now)
        with self.lock:
            self._save(now)

    def run(self, stop=None):
        while not (stop and stop.is_set()):
            t0 = self.clock()
            try:
                self.tick_and_save(t0)
            except Exception as e:
                self.last_err = f"tick {type(e).__name__}: {e}"
            time.sleep(max(0.2, 2 - (self.clock() - t0)))

    # ---------------- reading it back ----------------
    def rows(self, iv, since=None):
        out = []
        try:
            with open(self.path(iv)) as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if since is None or r["start"] >= since:
                        out.append(r)
        except FileNotFoundError:
            pass
        return out

    def summary(self, iv, now=None, days=7, recent=96):
        now = self.clock() if now is None else now
        rows = [r for r in self.rows(iv, since=now - days * 86400) if r.get("winner") in ("Up", "Down")]
        return summarize(rows, iv, recent=recent)


def _blank():
    return {"n": 0, "model": [[0, 0] for _ in CPS], "poly": [[0, 0] for _ in CPS], "brier": [[0.0, 0] for _ in CPS], "kalshi_same": [0, 0]}


def _add(b, r):
    b["n"] += 1
    for i, cp in enumerate(r.get("cps") or []):
        if not cp:
            continue
        p = cp.get("pUp")
        if p is not None and p != 0.5:
            b["model"][i][1] += 1
            b["model"][i][0] += ("Up" if p > 0.5 else "Down") == r["winner"]
            b["brier"][i][0] += (p - (1 if r["winner"] == "Up" else 0)) ** 2
            b["brier"][i][1] += 1
        q = cp.get("poly")
        if q is not None and q != 0.5:
            b["poly"][i][1] += 1
            b["poly"][i][0] += ("Up" if q > 0.5 else "Down") == r["winner"]
    if r.get("kalshi_result"):
        b["kalshi_same"][1] += 1
        b["kalshi_same"][0] += r["kalshi_result"] == r["winner"]


def _fin(b, start):
    pct = lambda h: round(100 * h[0] / h[1], 1) if h[1] else None
    return {"start": start, "n": b["n"], "model": [pct(h) for h in b["model"]], "model_n": [h[1] for h in b["model"]],
            "poly": [pct(h) for h in b["poly"]], "brier": [round(x / n, 4) if n else None for x, n in b["brier"]],
            "kalshi_same": b["kalshi_same"]}


def summarize(rows, iv, recent=96):
    sec = IVS[iv]
    groups = {"hour": 3600, "six": 6 * 3600, "day": 86400}
    out = {"iv": iv, "checkpoints": [int(round(f * sec)) for f in CPS], "n": len(rows)}
    for name, span in groups.items():
        bs = {}
        for r in rows:
            k = r["start"] // span * span
            _add(bs.setdefault(k, _blank()), r)
        out[name] = [_fin(bs[k], k) for k in sorted(bs, reverse=True)][:72]
    tot = _blank()
    for r in rows:
        _add(tot, r)
    out["all"] = _fin(tot, rows[0]["start"] if rows else None)
    out["patterns"] = pattern_stats(rows)
    out["forecasts"] = forecast_stats(rows)
    out["windows"] = [{"start": r["start"], "strike": r.get("strike"), "close": r.get("close"), "winner": r["winner"],
                       "kalshi": r.get("kalshi_result"), "kalshi_strike": r.get("kalshi_strike"), "kalshi_close": r.get("kalshi_close"),
                       "pUp": [cp.get("pUp") if cp else None for cp in r.get("cps") or []],
                       "pre": (r.get("pre") or {}).get("pUp"), "open": (r.get("open") or {}).get("pUp"),
                       "poly": [cp.get("poly") if cp else None for cp in r.get("cps") or []],
                       "pats": [f"{patterns.LABEL[x['name']]} {'↑' if x['dir'] == 'Up' else '↓'} {x['at'] // 60}:{x['at'] % 60:02d}" for x in r.get("pats") or []]}
                      for r in sorted(rows, key=lambda r: -r["start"])[:recent]]
    return out


def pattern_stats(rows):
    """Per pattern: detections, how often its side won, how often the model's side (at the same moment) and
    Polymarket's favourite won, the fitted log-odds weight and whether it has earned the right to move the %."""
    by = {}
    for r in rows:
        if r.get("winner") not in ("Up", "Down"):
            continue
        for x in r.get("pats") or []:
            by.setdefault(x["name"], []).append((x, r["winner"]))
    out = {}
    for name in patterns.NAMES:
        xs = by.get(name, [])
        n = len(xs)
        hit = sum(x["dir"] == w for x, w in xs)
        mm = [(x["pUp"] > 0.5) == (w == "Up") for x, w in xs if x.get("pUp") is not None and x["pUp"] != 0.5]
        pm = [(x["poly"] > 0.5) == (w == "Up") for x, w in xs if x.get("poly") is not None and x["poly"] != 0.5]
        w, gain = patterns.weight([(x.get("pUp"), x["dir"], win) for x, win in xs])
        out[name] = {"label": patterns.LABEL[name], "dir": patterns.NAMES[name], "n": n, "hit": round(100 * hit / n, 1) if n else None,
                     "model": round(100 * sum(mm) / len(mm), 1) if mm else None, "poly": round(100 * sum(pm) / len(pm), 1) if pm else None,
                     "w": w, "gain": gain, "active": n >= patterns.MIN_N and gain >= patterns.MIN_GAIN and w > 0}
    return out


def forecast_stats(rows):
    """The two whole-window forecasts, scored: 'pre' = made before the window opened (the next-window forecast),
    'open' = made in its first 30 s. Hit = picked the winner (50/50 calls skipped); Brier against a coin flip's 0.25."""
    out = {}
    for key in ("pre", "open"):
        ps = [((r.get(key) or {}).get("pUp"), r["winner"]) for r in rows if r.get("winner") in ("Up", "Down")]
        ps = [(p, w) for p, w in ps if p is not None]
        called = [(p, w) for p, w in ps if p != 0.5]
        out[key] = {"n": len(ps), "called": len(called),
                    "hit": round(100 * sum((p > 0.5) == (w == "Up") for p, w in called) / len(called), 1) if called else None,
                    "brier": round(sum((p - (w == "Up")) ** 2 for p, w in ps) / len(ps), 4) if ps else None}
    return out


def start_thread(root):
    pl = PredLog(root)
    t = threading.Thread(target=pl.run, name="predlog", daemon=True)
    t.start()
    return pl
