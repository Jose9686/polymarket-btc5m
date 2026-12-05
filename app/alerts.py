"""Phone alerts for the window view (the owner, 2026-11-19: ideas 4 and 5, "go ahead").

Two alerts, both on Polymarket US (the market the owner's phone app trades), both pushed through ntfy (free, no account:
install the ntfy app, subscribe to the topic the Record tab shows):

  EDGE  the page's model P(Up) and Polymarket US's ask disagree by EDGE_PTS (5) points or more on one side, on two
        checks in a row (about 6 s), with 20 s to go at the least. The model is predlog.model_pup on the US target
        (its own 60 s BRTI average) with Coinbase moved onto that level by the gap measured over the minute before the
        open. 5m and 15m windows.
  GAP   15m only. Kalshi and Polymarket US settle on the same 60 s BRTI average with the same strike (checked to the
        cent 2026-11-19), so Up on one plus Down on the other pays $1 whatever happens. When buying both costs less
        than $1 after both venues' taker fees by GAP_MIN (1 cent) or more, that is a locked profit on paper.

Every alert is written to <cache>/alerts/alerts.jsonl whether it was pushed or not, and scored once the window
settles: EDGE as profit per $1 staked at the ask after the fee, GAP as the pair's real payout from both venues'
results. summary() is the Record tab's Alerts card. Public data only: nothing here can place an order.

Fees are estimates, stated so they can be checked against a real fill: Polymarket US ~0.06 x p x (1-p) per share
(trade.FEE_COEF), Kalshi 0.07 x p x (1-p) per contract (its published taker formula; it rounds up to the cent per
order, so a 1-contract order pays more).
"""
import json
import os
import secrets
import threading
import time
import urllib.parse
import urllib.request

import predlog

US = "https://gateway.polymarket.us"
NTFY = os.environ.get("POLYCHART_NTFY_SERVER", "https://ntfy.sh")
PAGE = os.environ.get("POLYCHART_PAGE", "http://127.0.0.1:8080/btc.html")
IVS = predlog.IVS
EDGE_PTS = 5.0
GAP_MIN = 0.01
FEE_US = 0.06
FEE_KALSHI = 0.07
MIN_LEFT = 20       # no alert in a window's last 20 s: the price is all but set and nobody can act in time
MIN_IN = 20         # nor its first 20 s: the target is not out yet
PX_LO, PX_HI = 0.03, 0.97  # a 1c or 99c side is a tail; its "edge" is a rounding of the model
PUSH_CAP = 90       # pushes a day (UTC); ntfy.sh's free limit is ~250 a day per address, and the desk's other topic was refused at 61
DEFAULTS = {"edge_on": True, "gap_on": True, "edge_pts": EDGE_PTS, "gap_cents": round(GAP_MIN * 100, 1)}


def fee_us(p):
    return FEE_US * p * (1 - p)


def fee_kalshi(p):
    return FEE_KALSHI * p * (1 - p)


def us_slug(coin, start, iv):
    import markets
    return markets.slug(coin, iv, start)


def _num(x):
    if isinstance(x, dict):
        x = x.get("value", x.get("px"))
    try:
        v = float(x)
        return v if v == v else None
    except (TypeError, ValueError):
        return None


def parse_us(j):
    """Polymarket US /v1/market/slug -> {target, settle, status, bid, ask} (Up side), or None."""
    m = (j or {}).get("market") or {}
    a = m.get("assetPriceTerms") or {}
    if not m:
        return None
    bb, ba = m.get("bestBidQuote"), m.get("bestAskQuote")
    return {"target": _num(a.get("priceToBeat")), "settle": _num(a.get("settlementPrice")), "status": m.get("status"),
            "bid": _num(bb.get("px") if isinstance(bb, dict) else bb), "ask": _num(ba.get("px") if isinstance(ba, dict) else ba)}


def edges(p_up, bid, ask):
    """Points by which the model beats the price you would pay, per side: Up at the Up ask, Down at 1 - Up bid."""
    out = {}
    if p_up is None:
        return out
    if ask is not None and PX_LO <= ask <= PX_HI:
        out["Up"] = ((p_up - ask) * 100, ask)
    if bid is not None and PX_LO <= 1 - bid <= PX_HI:
        out["Down"] = ((1 - p_up - (1 - bid)) * 100, round(1 - bid, 4))
    return out


def gaps(k_bid, k_ask, u_bid, u_ask):
    """Both ways of buying Up on one venue and Down on the other. Per $1 pair: cost, fees, profit if both settle alike."""
    out = []
    if k_ask is not None and u_bid is not None:  # Kalshi Yes (Up) + US Down
        a, b = k_ask, round(1 - u_bid, 4)
        out.append({"up_on": "kalshi", "up_px": a, "down_on": "us", "down_px": b, "fees": round(fee_kalshi(a) + fee_us(b), 4)})
    if u_ask is not None and k_bid is not None:  # US Up + Kalshi No (Down)
        a, b = u_ask, round(1 - k_bid, 4)
        out.append({"up_on": "us", "up_px": a, "down_on": "kalshi", "down_px": b, "fees": round(fee_us(a) + fee_kalshi(b), 4)})
    for g in out:
        g["cost"] = round(g["up_px"] + g["down_px"], 4)
        g["profit"] = round(1 - g["cost"] - g["fees"], 4)
    return out


def score_edge(a, winner):
    px = a["px"]
    won = a["side"] == winner
    return {"won": won, "pnl_per_1": round(((1 - px) / px - FEE_US * (1 - px)) if won else -1.0, 4)}


def score_gap(a, us_winner, k_winner):
    pay = (1 if k_winner == "Up" else 0) if a["up_on"] == "kalshi" else (1 if us_winner == "Up" else 0)
    pay += (1 if us_winner == "Down" else 0) if a["down_on"] == "us" else (1 if k_winner == "Down" else 0)
    return {"same": us_winner == k_winner, "pnl_pair": round(pay - a["cost"] - a["fees"], 4)}


def ntfy_post(url, body, headers, timeout=6):
    req = urllib.request.Request(url, data=body.encode(), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status


class Alerts:
    def __init__(self, root, pl, fetch=predlog.http_json, post=ntfy_post, clock=time.time, coin="btc"):
        self.dir = os.path.join(root, "alerts")
        os.makedirs(self.dir, exist_ok=True)
        self.pl, self.fetch, self.post, self.clock, self.coin = pl, fetch, post, clock, coin
        self.lock = threading.Lock()
        self.win = {}      # (iv, start) -> {"us": last US market, "basis", "streak": {side: n}, "sent": set()}
        self.pending = []  # alerts waiting for their window's result
        self.pushes = {}   # UTC day -> pushes sent
        self.last_err = None
        self.settled_at = 0
        self.topic = self._topic()
        self._load_pending()

    # ---------- files ----------
    def _p(self, name):
        return os.path.join(self.dir, name)

    def _topic(self):
        t = os.environ.get("POLYCHART_NTFY_TOPIC")
        if t:
            return t
        try:
            with open(self._p("topic.txt")) as f:
                t = f.read().strip()
            if t:
                return t
        except OSError:
            pass
        t = "desk-btc-" + secrets.token_urlsafe(12).replace("_", "x").replace("-", "y").lower()
        fd = os.open(self._p("topic.txt"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(t + "\n")
        return t

    def settings(self):
        s = dict(DEFAULTS)
        try:
            with open(self._p("settings.json")) as f:
                s.update({k: v for k, v in json.load(f).items() if k in DEFAULTS})
        except (OSError, ValueError):
            pass
        return s

    def save_settings(self, new):
        s = self.settings()
        for k in ("edge_on", "gap_on"):
            if k in new:
                s[k] = bool(new[k])
        if "edge_pts" in new:
            s["edge_pts"] = min(max(float(new["edge_pts"]), 2.0), 30.0)
        if "gap_cents" in new:
            s["gap_cents"] = min(max(float(new["gap_cents"]), 0.0), 10.0)
        with open(self._p("settings.json"), "w") as f:
            json.dump(s, f)
        return s

    def _load_pending(self):
        try:
            with open(self._p("pending.json")) as f:
                self.pending = json.load(f)
        except (OSError, ValueError):
            self.pending = []

    def _save_pending(self):
        tmp = self._p("pending.json.tmp")
        with open(tmp, "w") as f:
            json.dump(self.pending, f)
        os.replace(tmp, self._p("pending.json"))

    def _append(self, rec):
        with open(self._p("alerts.jsonl"), "a") as f:
            f.write(json.dumps(rec, separators=(",", ":")) + "\n")

    def _get(self, url):
        try:
            return self.fetch(url)
        except Exception as e:
            self.last_err = f"{type(e).__name__}: {url.split('?')[0]}"
            return None

    # ---------- pushing ----------
    def push(self, title, body, now, tags="chart_with_upwards_trend", prio="4", click=None):
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        n = self.pushes.get(day, 0)
        if n >= PUSH_CAP:
            return "cap"
        self.pushes = {day: n + 1}
        h = {"Title": title, "Tags": tags, "Priority": prio, "Click": click or PAGE}
        try:
            self.post(f"{NTFY}/{self.topic}", body, h)
            return "sent"
        except Exception as e:
            self.last_err = f"ntfy {type(e).__name__}"
            return f"failed: {type(e).__name__}"

    # ---------- the live check ----------
    def _window(self, iv, st, now):
        w = self.win.setdefault((iv, st), {"us": None, "us_at": 0, "basis": None, "streak": {}, "sent": set()})
        if now - w["us_at"] >= 3:
            w["us_at"] = now
            u = parse_us(self._get(f"{US}/v1/market/slug/{urllib.parse.quote(us_slug(self.coin, st, iv))}"))
            if u:
                w["us"] = u
        if w["basis"] is None and w["us"] and w["us"].get("target"):
            pre = self.pl._avg(st - 60, st)
            if pre and pre[1] >= 5:
                w["basis"] = w["us"]["target"] - pre[0]
        return w

    def model(self, iv, st, w, now):
        sec = IVS[iv]
        left = st + sec - now
        cb = self.pl.cb
        if w["basis"] is None or not cb or now - cb[-1][0] > 10:
            return None
        price = cb[-1][1] + w["basis"]
        so_far = None
        if left <= predlog.AVG_SEC:
            a = self.pl._avg(st + sec - predlog.AVG_SEC, now)
            so_far = (a[0] * a[1] + w["basis"] * a[1], a[1]) if a else None
        return predlog.model_pup(price, w["us"]["target"], self.pl.sig, left, so_far)

    def check(self, now):
        s = self.settings()
        kal = None
        for iv, sec in IVS.items():
            st = int(now // sec * sec)
            left = st + sec - now
            w = self._window(iv, st, now)
            u = w["us"]
            if not u or not u.get("target") or now - st < MIN_IN or left < MIN_LEFT:
                continue
            p = self.model(iv, st, w, now)
            for side, (pts, px) in edges(p, u.get("bid"), u.get("ask")).items():
                k = f"edge:{side}"
                w["streak"][side] = w["streak"].get(side, 0) + 1 if pts >= s["edge_pts"] else 0
                if w["streak"][side] >= 2 and k not in w["sent"] and s["edge_on"]:
                    w["sent"].add(k)
                    fee = fee_us(px)
                    rec = {"type": "edge", "iv": iv, "start": st, "at": int(now - st), "left": int(left), "side": side, "px": px,
                           "pUp": round(p, 4), "fair": round(p if side == "Up" else 1 - p, 4), "pts": round(pts, 1),
                           "fee": round(fee, 4), "target": u["target"], "bid": u.get("bid"), "ask": u.get("ask"), "t": int(now)}
                    m, ss = divmod(int(left), 60)
                    rec["push"] = self.push(f"BTC {iv}: BUY {side.upper()} edge {pts:.0f} pts",
                                            f"Model {rec['fair'] * 100:.0f}% vs app ask {px * 100:.0f}c ({m}:{ss:02d} left). "
                                            f"Fee ~{fee * 100:.1f}c a share. Target ${u['target']:,.2f}.", now,
                                            tags="green_circle" if side == "Up" else "red_circle",
                                            click=PAGE + ("?iv=15m" if iv == "15m" else ""))
                    self.pending.append(rec)
                    self._save_pending()
            if iv != "15m" or not s["gap_on"]:
                continue
            if kal is None:
                kal = self._kalshi(st, open_=True) or {}
            if not kal or abs((kal.get("floor_strike") or 0) - u["target"]) > 0.01:
                continue  # never pair two markets whose strikes differ: then the pair is not locked
            kb, ka = _num(kal.get("yes_bid_dollars")), _num(kal.get("yes_ask_dollars"))
            for g in gaps(kb if kb else None, ka if ka and ka < 1 else None, u.get("bid"), u.get("ask")):
                k = f"gap:{g['up_on']}"
                if g["profit"] >= s["gap_cents"] / 100 and k not in w["sent"]:
                    w["sent"].add(k)
                    rec = {"type": "gap", "iv": iv, "start": st, "at": int(now - st), "left": int(left), **g,
                           "kalshi_bid": kb, "kalshi_ask": ka, "us_bid": u.get("bid"), "us_ask": u.get("ask"), "target": u["target"], "t": int(now)}
                    up = "Kalshi" if g["up_on"] == "kalshi" else "app"
                    dn = "app" if g["up_on"] == "kalshi" else "Kalshi"
                    rec["push"] = self.push(f"BTC 15m gap: {g['profit'] * 100:.1f}c locked per $1",
                                            f"Buy UP on {up} at {g['up_px'] * 100:.0f}c and DOWN on {dn} at {g['down_px'] * 100:.0f}c. "
                                            f"Cost {g['cost'] * 100:.0f}c + fees ~{g['fees'] * 100:.1f}c, pays $1. Same strike ${u['target']:,.2f}.",
                                            now, tags="scales", prio="5", click=PAGE + "?iv=15m")
                    self.pending.append(rec)
                    self._save_pending()
        for key in [k for k in self.win if now - k[1] > IVS[k[0]] + 60]:
            del self.win[key]

    def _kalshi(self, st, open_=True):
        j = self._get(f"{predlog.KALSHI}/markets?series_ticker=KX{self.coin.upper()}15M&status={'open' if open_ else 'settled'}&limit=8")
        for m in (j or {}).get("markets") or []:
            if m.get("open_time") == predlog.iso(st):
                return m
        return None

    # ---------- scoring ----------
    def settle(self, now):
        if not self.pending:
            return
        keep, changed, results = [], False, {}
        for a in self.pending:
            end = a["start"] + IVS[a["iv"]]
            if now < end + 30:
                keep.append(a)
                continue
            key = (a["iv"], a["start"])
            if key not in results:
                u = parse_us(self._get(f"{US}/v1/market/slug/{urllib.parse.quote(us_slug(self.coin, a['start'], a['iv']))}")) or {}
                us_w = ("Up" if u["settle"] >= u["target"] else "Down") if u.get("settle") and u.get("target") else None
                k_w = None
                if a["iv"] == "15m":
                    k = self._kalshi(a["start"], open_=False)
                    if k and k.get("result") in ("yes", "no"):
                        k_w = "Up" if k["result"] == "yes" else "Down"
                results[key] = (us_w, k_w, u.get("settle"))
            us_w, k_w, close = results[key]
            ready = us_w and (a["type"] == "edge" or k_w)
            if not ready:
                if now > end + predlog.RESOLVE_GIVE_UP:
                    a.update({"winner": None, "unscored": "no result after 3 h"})
                    self._append(a)
                    changed = True
                else:
                    keep.append(a)
                continue
            a.update({"winner": us_w, "close": close})
            if a["type"] == "edge":
                a.update(score_edge(a, us_w))
            else:
                a.update({"kalshi_winner": k_w, **score_gap(a, us_w, k_w)})
            self._append(a)
            changed = True
        if changed:
            self.pending = keep
            self._save_pending()

    def tick(self, now=None):
        now = self.clock() if now is None else now
        with self.lock:
            self.check(now)
            if now - self.settled_at >= 30:
                self.settled_at = now
                self.settle(now)

    def run(self, stop=None):
        time.sleep(5)  # let predlog collect a few Coinbase samples first
        while not (stop and stop.is_set()):
            t0 = self.clock()
            try:
                self.tick(t0)
            except Exception as e:
                self.last_err = f"tick {type(e).__name__}: {e}"
            time.sleep(max(0.5, 3 - (self.clock() - t0)))

    # ---------- reading it back ----------
    def rows(self, since=None):
        out = []
        try:
            with open(self._p("alerts.jsonl")) as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if since is None or r.get("start", 0) >= since:
                        out.append(r)
        except FileNotFoundError:
            pass
        return out

    def summary(self, now=None, days=7):
        now = self.clock() if now is None else now
        rows = self.rows(since=now - days * 86400)
        out = {"topic": self.topic, "subscribe": f"{NTFY}/{self.topic}", "settings": self.settings(), "days": days,
               "pending": len(self.pending), "pushed_today": self.pushes.get(time.strftime("%Y-%m-%d", time.gmtime(now)), 0),
               "push_cap": PUSH_CAP, "last_err": self.last_err}
        for t in ("edge", "gap"):
            for iv in IVS:
                xs = [r for r in rows if r["type"] == t and r["iv"] == iv and r.get("winner")]
                if t == "gap" and iv == "5m":
                    continue
                if t == "edge":
                    pn = [r["pnl_per_1"] for r in xs]
                    out[f"{t}_{iv}"] = {"n": len(xs), "won": sum(r["won"] for r in xs),
                                        "avg_pnl_per_1": round(sum(pn) / len(pn), 4) if pn else None, "sum_pnl_per_1": round(sum(pn), 2)}
                else:
                    pn = [r["pnl_pair"] for r in xs]
                    out[f"{t}_{iv}"] = {"n": len(xs), "same": sum(r["same"] for r in xs),
                                        "avg_pnl_pair": round(sum(pn) / len(pn), 4) if pn else None, "sum_pnl_pair": round(sum(pn), 2)}
        recent = sorted(rows + self.pending, key=lambda r: -r.get("t", 0))[:40]
        out["recent"] = recent
        return out


def start_thread(root, pl):
    a = Alerts(root, pl)
    t = threading.Thread(target=a.run, name="alerts", daemon=True)
    t.start()
    return a
