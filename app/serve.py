#!/usr/bin/env python3
"""serve.py — the Polymarket chart in one command. Python 3 standard library only.

    python3 app/serve.py                       # http://127.0.0.1:8080
    python3 app/serve.py --host 0.0.0.0 --port 8080 --cache-dir ~/desk-ui-cache

It does three things:
  1. serves app/ (the page, its JS and the vendored chart library) as static files;
  2. proxies Polymarket's PUBLIC read-only APIs on the same origin, so the browser never hits CORS:
         /api/gamma/*  -> https://gamma-api.polymarket.com/*
         /api/clob/*   -> https://clob.polymarket.com/*
         /api/data/*   -> https://data-api.polymarket.com/*
         /api/web/api/crypto/crypto-price -> https://polymarket.com/api/crypto/crypto-price (price to beat)
         /api/coinbase/products/<COIN>-USD/candles -> https://api.exchange.coinbase.com/... (1-minute
             candles for the window view's volatility; the same feed the paper trader's S1 rule reads)
     GET only, no keys, no orders. The live WebSocket goes from the browser to Polymarket directly.
  3. caches proxied answers on disk so the same request is never sent twice:
         price-history chunks that ENDED more than 2 minutes ago are immutable -> kept forever;
         everything else for a few seconds (live edge, books, trades) or minutes (market metadata).
     Identical requests arriving at the same moment share one upstream call.
/healthz answers "ok" for the service manager.
the owner's own account (the 🔑 key, account.py) adds /api/me/*: positions and balance, and the Buy / Sell
buttons (trade.py): POST /api/me/quote (what a tap would do, nothing sent), POST /api/me/order (a
confirmed order, live switch ON only), GET/POST /api/me/trade-settings.
The trade journal (journal.py): GET /api/journal?book=all|real|paper&days=30 (every bet, stats by day, hour and
strategy), GET /api/journal/today (today's realized P&L per book and the daily loss lock), POST /api/journal/paper
(a paper martingale bet or the page's result for it).
"""
import argparse
import os


def _load_dotenv():
    """KEY=value lines from ../.env (repo root) or ./.env into os.environ; real environment variables win. No dependency."""
    here = os.path.dirname(os.path.abspath(__file__))
    for p in (os.path.join(here, "..", ".env"), os.path.join(here, ".env")):
        if not os.path.isfile(p):
            continue
        with open(p) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv()
import alerts  # phone alerts: model vs app price, Kalshi vs app gaps (alerts.py)
import predlog  # the window view's predictions, recorded and scored (predlog.py)
import account, orderstate  # the owner's Polymarket US positions and balance, read-only (account.py)
import journal  # the trade journal and the daily loss limit (journal.py)
import advisor  # the bet-sizing advisor's paper shadow book (advisor.py)
import xfollow  # follow-the-crossing PAPER test, no orders (xfollow.py)
import wallets  # trader-rating bot, read only (wallets.py)
import coinauto  # the Kalshi rule on the other coins, its own switches, all OFF by default (coinauto.py)
import late99  # late99 on PAPER (late99.py): simulated fills only
import ddown  # double down on PAPER (ddown.py): simulated fills only, never an order
import s2live  # S2 real: the paper S2_flat15 rule at $2 a trade, its own switch and day cap (s2live.py)
import mgauto  # martingale Auto on the server, so it trades with every phone locked (mgauto.py)
import trade  # the Buy / Sell buttons: quote, then a confirmed order (trade.py)
import pbstream  # PolyBolt reference price (Chainlink with the owner's key, else Pyth) for the window view's price line
import chop  # the market's chop score 1-5 and other labels, logged per window (chop.py), info only
import btcwhales  # the real BTC whales: big spot and perp trades on the exchanges, info only (btcwhales.py)
import usstream  # Polymarket US live best bid / ask over the exchange's market socket (usstream.py)
import hashlib
import http.server
import json
import os
import re
import socketserver
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
UPSTREAM = {
    "gamma": "https://gamma-api.polymarket.com",
    "clob": "https://clob.polymarket.com",
    "data": "https://data-api.polymarket.com",
    "web": "https://polymarket.com",
    "coinbase": "https://api.exchange.coinbase.com",
    "us": "https://gateway.polymarket.us",  # Polymarket US (the owner's phone app): target, window end, book
    "kalshi": "https://api.elections.kalshi.com/trade-api/v2",  # 15-minute window view; Kalshi refuses browser origins, so it goes through here
}
# Only the read endpoints the chart uses are proxied.
ALLOWED = {
    "gamma": re.compile(r"^/(markets|events|public-search)$"),
    "clob": re.compile(r"^/(prices-history|book|midpoint|price|spread)$"),
    "data": re.compile(r"^/(v2/)?(trades|holders)$"),  # v1 retired 2026-11-02; the page asks /v2
    "web": re.compile(r"^/api/crypto/crypto-price$"),  # an Up/Down window's price to beat
    "coinbase": re.compile(r"^/products/(BTC|ETH|SOL|XRP)-USD/(candles|ticker)$"),  # 1-minute candles (window view); ticker (live price for the research server, whose candles can lag minutes)
    "us": re.compile(r"^/v1/(market/slug/[a-z0-9-]+|markets/[a-z0-9-]+/book)$"),
    "kalshi": re.compile(r"^/markets$"),  # public market list (series_ticker=KXBTC15M ...): strike, Yes bid/ask, result
}
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8", ".json": "application/json", ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon",
         ".webmanifest": "application/manifest+json"}


def upstream_url(host, path, query, now_ms):
    """The upstream URL for a proxied request. Cloudflare caches the US gateway's /book and /bbo for up to 30 s
    (max-age=30, cf-cache-status HIT, age up to 29; measured from the Mac 2026-11-20), so every US request gets a
    unique query and Cloudflare fetches it live. Our own cache key stays the plain URL."""
    if host == "us":
        query = (query + "&" if query else "") + f"_={now_ms}"
    return UPSTREAM[host] + path + ("?" + query if query else "")


def ttl_for(host, path, query, now):
    """Seconds an answer may be served from cache (None = forever)."""
    if host == "clob" and path == "/prices-history":
        end = query.get("endTs", [None])[0]
        if end and end.isdigit() and int(end) < now - 120:
            return None
        return 20
    if host == "clob":
        return 2
    if host == "kalshi":
        return 2
    if host == "us":
        return 0.5  # the window view polls the US book every second; this only merges phones asking at once
    if host == "coinbase":
        if path.endswith("/ticker"):
            return 1
        return 20  # one new 1-minute candle a minute; the window view asks once a minute
    if host == "web":
        return 3  # null until the window opens, then fixed; the panel asks again until it has it
    if host == "data" and path.endswith("/holders"):
        return 10
    if host == "data":
        # The newest page is polled every few seconds by the whale panel; older pages barely change.
        return 3 if not query.get("cursor") and query.get("offset", ["0"])[0] == "0" else 300
    if any("-updown-" in v for v in query.get("slug", [])):
        return 5  # recurring 5/15-minute windows: the next one appears seconds before it opens
    return 120


class Cache:
    def __init__(self, root):
        self.root = root
        os.makedirs(root, exist_ok=True)
        self.locks = {}
        self.guard = threading.Lock()

    def path(self, key):
        h = hashlib.sha256(key.encode()).hexdigest()
        return os.path.join(self.root, h[:2], h)

    def lock(self, key):
        with self.guard:
            return self.locks.setdefault(key, threading.Lock())

    def get(self, key, ttl):
        p = self.path(key)
        try:
            st = os.stat(p)
        except FileNotFoundError:
            return None
        if ttl is not None and time.time() - st.st_mtime > ttl:
            return None
        with open(p, "rb") as f:
            return f.read()

    def put(self, key, body):
        p = self.path(key)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = f"{p}.{threading.get_ident()}.tmp"
        with open(tmp, "wb") as f:
            f.write(body)
        os.replace(tmp, p)


def fetch(url, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; desk-polychart/1.0)", "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            body = e.read()
            if e.code in (429, 500, 502, 503, 504) and i < tries - 1:
                time.sleep(1.5 * (i + 1)); last = (e.code, body); continue
            return e.code, body
        except Exception as e:  # network error
            last = (502, json.dumps({"error": str(e)}).encode())
            time.sleep(1.0 * (i + 1))
    return last


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "polychart"
    cache = None
    quiet = False
    preds = None
    alerts = None
    pbrelay = None  # pbstream.Feed: PolyBolt prices for /api/refprice (off until ~/.polybot/polybolt.json has a login)
    usrelay = None  # usstream.Relay when a key is saved, else None (the page then polls REST as before)

    def log_message(self, fmt, *args):
        if not self.quiet:
            sys.stderr.write("%s %s\n" % (self.log_date_time_string(), fmt % args))

    def send(self, code, body, ctype="application/json", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        if u.path == "/healthz":
            return self.send(200, b"ok", "text/plain")
        if u.path == "/api/time":  # the box's NTP clock, so a phone whose clock is off can correct its countdown
            return self.send(200, json.dumps({"ms": int(time.time() * 1000)}).encode(), extra={"Cache-Control": "no-store"})
        if u.path == "/api/patterns":
            iv = urllib.parse.parse_qs(u.query).get("iv", ["5m"])[0]
            if iv not in predlog.IVS or not self.preds:
                return self.send(404, b'{"error":"no record"}', extra={"Cache-Control": "no-store"})
            return self.send(200, json.dumps(self.preds.live(iv)).encode(), extra={"Cache-Control": "no-store"})
        if u.path == "/api/preds":
            iv = urllib.parse.parse_qs(u.query).get("iv", ["5m"])[0]
            if iv not in predlog.IVS or not self.preds:
                return self.send(404, b'{"error":"no record"}', extra={"Cache-Control": "no-store"})
            return self.send(200, json.dumps(self.preds.summary(iv)).encode(), extra={"Cache-Control": "no-store"})
        if u.path == "/api/advisor":  # the advisor's paper book beside the real bets and the paper martingale book
            slug = urllib.parse.parse_qs(u.query).get("slug", [None])[0]
            out = advisor.compare()
            out["account"] = advisor.account_state(slug, daily_loss=trade.settings().get("daily_loss") or 0.0)
            out["advisor_auto"] = trade.settings().get("advisor_auto")
            return self.send(200, json.dumps(out).encode(), extra={"Cache-Control": "no-store"})
        if u.path == "/api/journal/today":
            return self.send(200, json.dumps(journal.today(trade.settings().get("daily_loss") or 0.0, hard=trade.settings().get("daily_hard_loss"))).encode(), extra={"Cache-Control": "no-store"})
        if u.path == "/api/journal/fills":  # every fill with the page's snapshot at the tap; ?format=csv for a spreadsheet
            q = urllib.parse.parse_qs(u.query)
            try:
                days = max(1, min(365, int(q.get("days", ["1"])[0])))
            except ValueError:
                days = 1
            rows = journal.fills(days)
            if q.get("format", [""])[0] == "csv":
                import csv, io
                buf = io.StringIO(); w = csv.DictWriter(buf, fieldnames=journal.FILL_COLS); w.writeheader(); w.writerows(rows)
                return self.send(200, buf.getvalue().encode(), "text/csv", {"Cache-Control": "no-store", "Content-Disposition": f"attachment; filename=fills-{days}d.csv"})
            return self.send(200, json.dumps(rows).encode(), extra={"Cache-Control": "no-store"})
        if u.path == "/api/journal":
            q = urllib.parse.parse_qs(u.query)
            book = q.get("book", ["all"])[0]
            try:
                days = max(1, min(365, int(q.get("days", ["30"])[0])))
            except ValueError:
                days = 30
            if book not in ("all", "real", "paper"):
                return self.send(400, b'{"error":"book is all, real or paper"}')
            return self.send(200, json.dumps(journal.summary(book, days, limit=trade.settings().get("daily_loss") or 0.0)).encode(), extra={"Cache-Control": "no-store"})
        if u.path == "/api/alerts":
            if not self.alerts:
                return self.send(404, b'{"error":"alerts off"}', extra={"Cache-Control": "no-store"})
            return self.send(200, json.dumps(self.alerts.summary()).encode(), extra={"Cache-Control": "no-store"})
        if u.path == "/api/refprice":  # PolyBolt BTC price after ?since=ms; 204 = relay off or quiet (the page draws Coinbase)
            if u.query.startswith("status"):
                return self.send(200, json.dumps(self.pbrelay.status() if self.pbrelay else {"state": "off"}).encode(), extra={"Cache-Control": "no-store"})
            try:
                since = int(urllib.parse.parse_qs(u.query).get("since", ["0"])[0])
            except ValueError:
                since = 0
            v = self.pbrelay.since(since) if self.pbrelay else None
            if not v:
                return self.send(204, b"", extra={"Cache-Control": "no-store"})
            return self.send(200, json.dumps(v).encode(), extra={"Cache-Control": "no-store"})
        if u.path == "/api/us/live":  # live US bid/ask from the socket relay; 204 = nothing fresher than 3 s, poll REST
            slug = urllib.parse.parse_qs(u.query).get("slug", [""])[0]
            v = self.usrelay.get(slug) if self.usrelay and trade.SLUG_RE.match(slug) else None
            if not v:
                return self.send(204, b"", extra={"Cache-Control": "no-store"})
            return self.send(200, json.dumps(v).encode(), extra={"Cache-Control": "no-store"})
        if u.path == "/api/btcwhales":  # big BTC trades on the exchanges and each window's flow (info only, Auto does not use it)
            q = urllib.parse.parse_qs(u.query)
            try:
                mn, since = float((q.get("min") or ["250000"])[0]), int(float((q.get("since") or ["0"])[0]))
            except ValueError:
                mn, since = 250000.0, 0
            body = btcwhales.REC.status(min_usd=max(btcwhales.MIN_USD, mn), since_ms=since) if btcwhales.REC else {"off": True}
            return self.send(200, json.dumps(body).encode(), extra={"Cache-Control": "no-store"})
        if u.path == "/api/chop":  # how choppy BTC is (1-5), trend, size of moves, crossings: info only, Auto does not read it
            return self.send(200, json.dumps(chop.status()).encode(), extra={"Cache-Control": "no-store"})
        if u.path == "/api/wallets":  # trader-rating bot: ratings, out-of-sample verdict, top wallets' flow in the live window
            return self.send(200, json.dumps(wallets.status()).encode(), extra={"Cache-Control": "no-store"})
        if u.path == "/api/xfollow":  # follow-the-crossing paper test: crossings, US book lag, paper score by fill delay
            return self.send(200, json.dumps(xfollow.status()).encode(), extra={"Cache-Control": "no-store"})
        if u.path == "/api/coinauto":  # the other coins (Kalshi rule): switches, per-market reason, today's bets and room
            return self.send(200, json.dumps(coinauto.status()).encode(), extra={"Cache-Control": "no-store"})
        if u.path == "/api/ddown":  # double down on paper: on/off, what holds it, its last paper bet
            return self.send(200, json.dumps(ddown.status()).encode(), extra={"Cache-Control": "no-store"})
        if u.path == "/api/s2":  # S2 real: on/off, today's bets and P&L, room left under its day cap, its last order
            return self.send(200, json.dumps(s2live.status()).encode(), extra={"Cache-Control": "no-store"})
        if u.path == "/api/mgauto":  # the server's martingale Auto: on/off, what it is waiting for, its last order
            return self.send(200, json.dumps(mgauto.status()).encode(), extra={"Cache-Control": "no-store"})
        if u.path == "/api/me/status":
            return self.send(200, json.dumps({"configured": account.configured()}).encode(), extra={"Cache-Control": "no-store"})
        if u.path == "/api/me/trade-settings":
            return self.send(200, json.dumps(trade.settings()).encode(), extra={"Cache-Control": "no-store"})
        m = re.match(r"^/api/me/(positions|balance)$", u.path)
        if m:
            return self.me(m.group(1))
        m = re.match(r"^/api/(gamma|clob|data|web|coinbase|us|kalshi)(/.*)$", u.path)
        if m:
            return self.proxy(m.group(1), m.group(2), u.query)
        return self.static(u.path)

    # ---- the owner's account (read-only). The key goes in once and never comes back out. ----
    _me_cache = {}

    def me(self, what):
        if not account.configured():
            return self.send(404, b'{"error":"no key saved"}', extra={"Cache-Control": "no-store"})
        hit = self._me_cache.get(what)
        if hit and time.time() - hit[0] < 2:
            return self.send(hit[1], hit[2], extra={"Cache-Control": "no-store"})
        code, body = account.read(what, stale=True)  # shared with every other reader (account.SHARED)
        Handler._me_cache[what] = (time.time(), code, body)
        return self.send(code, body, extra={"Cache-Control": "no-store"})

    def _same_origin(self):
        # a custom header a cross-site form cannot send without a CORS preflight, which this server never allows
        return self.headers.get("X-Desk") == "1"

    def do_POST(self):
        u = urllib.parse.urlsplit(self.path)
        if u.path == "/api/advisor/paper" and self._same_origin():
            return self.advisor_paper()
        if u.path == "/api/journal/budget-reset" and self._same_origin():  # the Reset budget button
            journal.add_budget_reset()
            return self.send(200, json.dumps(journal.today(trade.settings().get("daily_loss") or 0.0, hard=trade.settings().get("daily_hard_loss"))).encode(), extra={"Cache-Control": "no-store"})
        if u.path == "/api/journal/paper" and self._same_origin():
            return self.paper()
        if u.path in ("/api/me/quote", "/api/me/order", "/api/me/trade-settings") and self._same_origin():
            return self.trade(u.path.rsplit("/", 1)[1])
        if u.path in ("/api/alerts/settings", "/api/alerts/test") and self._same_origin() and self.alerts:
            return self.alert_post(u.path.rsplit("/", 1)[1])
        if u.path == "/api/me/chainlink" and self._same_origin():  # the owner's Chainlink Data Streams username -> ~/.polybot/polybolt.json
            n = int(self.headers.get("Content-Length") or 0)
            try:
                if not 0 < n <= 1024:
                    raise ValueError("bad size")
                pbstream.save_chainlink_key(json.loads(self.rfile.read(n)).get("key"))
            except Exception as e:  # the message never contains the key
                return self.send(400, json.dumps({"error": str(e) if isinstance(e, ValueError) else "could not save"}).encode())
            if self.pbrelay:
                self.pbrelay.reload.set()
            return self.send(200, json.dumps({"ok": True, "login": bool(pbstream.auth_frame(pbstream.load_cfg()))}).encode(), extra={"Cache-Control": "no-store"})
        if u.path != "/api/me/key" or not self._same_origin():
            return self.send(404, b'{"error":"not found"}')
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > 4096:
            return self.send(400, b'{"error":"bad size"}')
        try:
            j = json.loads(self.rfile.read(n))
            account.save_key(j.get("keyId"), j.get("secret"))
        except Exception as e:  # the message never contains the key
            return self.send(400, json.dumps({"error": str(e) if isinstance(e, ValueError) else "could not save"}).encode())
        Handler._me_cache.clear()
        code, _ = account.read("balance")  # prove the key works, without returning anything from it
        return self.send(200, json.dumps({"ok": True, "check": code}).encode(), extra={"Cache-Control": "no-store"})

    def alert_post(self, what):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            j = json.loads(self.rfile.read(n)) if 0 < n <= 1024 else {}
            if not isinstance(j, dict):
                raise ValueError
        except ValueError:
            return self.send(400, b'{"error":"bad body"}')
        if what == "settings":
            return self.send(200, json.dumps(self.alerts.settings() if not j else self.alerts.save_settings(j)).encode(), extra={"Cache-Control": "no-store"})
        r = self.alerts.push("Test from the window view", "If you can read this, alerts reach your phone.", time.time(), tags="bell", prio="3")
        return self.send(200, json.dumps({"push": r}).encode(), extra={"Cache-Control": "no-store"})

    # ---- the Buy / Sell buttons (trade.py). Only a same-origin POST, and every gate is checked again here. ----
    def trade(self, what):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > 4096:
            return self.send(400, b'{"error":"bad size"}')
        try:
            j = json.loads(self.rfile.read(n))
            if not isinstance(j, dict):
                raise trade.Refused("bad request")
            j["hand"] = True  # from the page: the owner's own tap (trade.is_hand), never a server bot, which calls trade in-process
            j.pop("server", None)  # only an in-process bot may say it is the server
            if what == "trade-settings":
                out = trade.save_settings(j)
            elif what == "quote":
                out = trade.quote(j)
            else:
                out = trade.place(j)
                Handler._me_cache.clear()  # the next positions read shows the fill
        except trade.Refused as e:
            return self.send(400, json.dumps({"error": str(e)}).encode(), extra={"Cache-Control": "no-store"})
        except Exception as e:  # never echo anything that could hold the key
            return self.send(502, json.dumps({"error": f"could not reach Polymarket ({type(e).__name__})"}).encode(), extra={"Cache-Control": "no-store"})
        return self.send(200, json.dumps(out).encode(), extra={"Cache-Control": "no-store"})

    # ---- paper martingale bets, journaled here so the daily loss limit can lock them ----
    def advisor_paper(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > 2048:
            return self.send(400, b'{"error":"bad size"}')
        try:
            out = {"ok": True, "bet": advisor.add_bet(json.loads(self.rfile.read(n))), "today": advisor.today()}
        except (journal.Refused, ValueError) as e:
            return self.send(400, json.dumps({"error": str(e)}).encode(), extra={"Cache-Control": "no-store"})
        return self.send(200, json.dumps(out).encode(), extra={"Cache-Control": "no-store"})

    def paper(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > 2048:
            return self.send(400, b'{"error":"bad size"}')
        try:
            j = json.loads(self.rfile.read(n))
            if not isinstance(j, dict):
                raise journal.Refused("bad request")
            if j.get("action") == "result":  # the page's own result, used only when Polymarket US has none
                out = journal.add_result(j.get("slug"), j.get("winner"), src="page", start=j.get("start"), iv=j.get("iv"))
            else:
                lim = trade.settings().get("daily_loss") or 0.0
                journal.check_buy("paper", lim)
                out = journal.add_fill("paper", "martingale", j.get("slug"), j.get("side"), "BUY", j.get("qty"), j.get("avg"), j.get("usd"), j.get("fee"),
                                       model_p=j.get("model_p"), price=j.get("price"), start=j.get("start"), iv=j.get("iv"))
                out = {"ok": True, "bet": out, "today": journal.today(lim)}
        except journal.Refused as e:
            return self.send(400, json.dumps({"error": str(e)}).encode(), extra={"Cache-Control": "no-store"})
        return self.send(200, json.dumps(out).encode(), extra={"Cache-Control": "no-store"})

    def do_DELETE(self):
        u = urllib.parse.urlsplit(self.path)
        if u.path != "/api/me/key" or not self._same_origin():
            return self.send(404, b'{"error":"not found"}')
        account.forget_key(); Handler._me_cache.clear()
        return self.send(200, b'{"ok":true}', extra={"Cache-Control": "no-store"})

    def proxy(self, host, path, query):
        if not ALLOWED[host].match(path):
            return self.send(404, b'{"error":"not proxied"}')
        q = urllib.parse.parse_qs(query)
        key = f"{host}{path}?{query}"
        ttl = ttl_for(host, path, q, time.time())
        body = self.cache.get(key, ttl)
        if body is not None:
            return self.send(200, body, extra={"X-Cache": "hit"})
        with self.cache.lock(key):  # concurrent identical requests share one upstream call
            body = self.cache.get(key, ttl)
            if body is not None:
                return self.send(200, body, extra={"X-Cache": "hit"})
            code, body = fetch(upstream_url(host, path, query, time.time_ns() // 1000000))
            if code == 200:
                self.cache.put(key, body)
        return self.send(code, body, extra={"X-Cache": "miss"})

    def static(self, path):
        if path in ("", "/"):
            path = "/index.html"
        full = os.path.realpath(os.path.join(HERE, urllib.parse.unquote(path).lstrip("/")))
        if not full.startswith(HERE + os.sep) or os.sep + "." in full[len(HERE):] or not os.path.isfile(full):
            return self.send(404, b"not found", "text/plain")
        ext = os.path.splitext(full)[1]
        if ext not in TYPES:
            return self.send(404, b"not found", "text/plain")
        with open(full, "rb") as f:
            return self.send(200, f.read(), TYPES[ext], {"Cache-Control": "no-cache"})


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128  # was the default 5: ~15 page requests a second overflowed it in bursts, and Caddy logged
    # "connection reset by peer" from desk-ui every few seconds (2026-12-12), each one a failed poll or tap on the page


GUARD_WIN, GUARD_MAX = 600, 2


def restart_guard(cache_dir, al=None, now=None):
    """the owner 2026-12-02 10:24Z ("wtf how did you miss that"): desk-ui crashed 1,071 times from 07:57Z and Auto traded in the 3-second
    gaps with its per-window memory wiped. More than GUARD_MAX starts in GUARD_WIN seconds: Auto and S2 switch OFF (he turns them
    back on) and a push goes out. Returns True when it paused them."""
    now = now or time.time()
    p = os.path.join(cache_dir, "starts.json")
    try:
        with open(p) as f:
            starts = [x for x in json.load(f) if isinstance(x, (int, float)) and now - x < GUARD_WIN]
    except (OSError, ValueError, TypeError):
        starts = []
    starts.append(round(now, 1))
    try:
        with open(p, "w") as f:
            json.dump(starts[-50:], f)
    except OSError:
        pass
    if len(starts) <= GUARD_MAX:
        return False
    s = trade.settings()
    if s.get("mg_auto") or s.get("s2_live"):
        trade.save_settings({"mg_auto": False, "s2_live": False})
        msg = f"The trading server restarted {len(starts)} times in {GUARD_WIN // 60} minutes: Auto and S2 are paused. Turn them back on once it is stable."
        sys.stderr.write("restart guard: " + msg + "\n")
        if al:
            try:
                al.push("Auto paused: server restarting", msg, now, tags="warning", prio="5")
            except Exception:
                pass
    return True


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--cache-dir", default=os.path.join(HERE, ".cache"))
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--no-preds", action="store_true", help="do not record the window view's predictions")
    ap.add_argument("--no-coinauto", action="store_true", help="do not run the other-coins loop (it trades only when ca_live and a market switch are on)")
    ap.add_argument("--no-s2", action="store_true", help="do not run the S2 real loop (it trades only when s2_live is on)")
    ap.add_argument("--no-xfollow", action="store_true", help="do not run the follow-the-crossing paper test (it never orders)")
    ap.add_argument("--no-mgauto", action="store_true", help="do not run the martingale Auto loop (it trades only when its switch is on)")
    ap.add_argument("--no-wallets", action="store_true", help="(kept for old unit files; the rating bot is off unless --wallets)")
    ap.add_argument("--wallets", action="store_true", help="run the trader-rating bot in this process (OFF: 2026-12-02 its 14-day load of "
                    "538 MB of wallet files took the trading server past its 512 MB cap 3 s after every start, 07:57-10:30Z)")
    ap.add_argument("--no-chop", action="store_true", help="do not run the chop score / market labels recorder (chop.py, info only)")
    ap.add_argument("--no-btcwhales", action="store_true", help="do not record big BTC trades on the exchanges (btcwhales.py, info only)")
    ap.add_argument("--no-alerts", action="store_true", help="no phone alerts (they need the prediction recorder)")
    a = ap.parse_args(argv)
    Handler.cache = Cache(os.path.expanduser(a.cache_dir))
    trade.ORDER_LOG = os.path.join(os.path.expanduser(a.cache_dir), "orders.jsonl")
    Handler.quiet = a.quiet
    journal.start_thread(os.path.expanduser(a.cache_dir))
    advisor.start_thread(os.path.expanduser(a.cache_dir))
    if not a.no_preds:
        Handler.preds = predlog.start_thread(os.path.expanduser(a.cache_dir))
        if not a.no_alerts:
            Handler.alerts = alerts.start_thread(os.path.expanduser(a.cache_dir), Handler.preds)
    restart_guard(os.path.expanduser(a.cache_dir), getattr(Handler, "alerts", None))
    orderstate.start_thread(os.path.expanduser(a.cache_dir))  # UNKNOWN orders: reconcile, suspend buys, alert (the owner 2026-12-02 12:46Z)
    _al = getattr(Handler, "alerts", None)
    if _al:
        orderstate.notify = lambda t, b: _al.push(t, b, time.time(), tags="warning", prio="5")
    if account.SHADOW:  # paper-only shadow copy: prices come from the real server on this box, no second exchange socket
        import shadowrelay
        Handler.usrelay = shadowrelay.start()
        trade.LIVE_TOP = Handler.usrelay.get
    elif account.configured():  # the markets socket needs the key; without one the relay stays off
        try:
            Handler.usrelay = usstream.start()
            trade.LIVE_TOP = Handler.usrelay.get  # paper fills meet the socket's live price, not only the cached REST book
            trade.WARM = True  # background tick/min-size lookups for the coming windows (order-path speed, 2026-12-08)
        except Exception as e:
            sys.stderr.write(f"usstream not started: {type(e).__name__}\n")
    account.SHARED = True  # one shared positions/balance read for every caller (Polymarket 429s, 2026-12-12)
    try:
        if not account.SHADOW:
            Handler.pbrelay = pbstream.start()  # idles until a PolyBolt login is saved; prices only, never an order
    except Exception as e:
        sys.stderr.write(f"pbstream not started: {type(e).__name__}\n")
    if not a.no_btcwhales:  # the owner, 2026-12-04: "look for the actual whales on the actual btc"; market data only, never an order
        try:
            btcwhales.start(os.path.expanduser(a.cache_dir))
        except Exception as e:
            sys.stderr.write(f"btcwhales not started: {type(e).__name__}\n")
    if not a.no_mgauto:  # the owner, 2026-11-21: "I want this live always": Auto runs here, not in a phone's page
        al = getattr(Handler, "alerts", None)
        mgauto.start_thread(Handler.usrelay, notify=(lambda t, b: al.push(t, b, time.time(), tags="warning", prio="5")) if al else None)
    if not a.no_s2:
        s2live.start_thread(Handler.usrelay, cb=getattr(mgauto.AUTO, "cb", None))
    if not a.no_s2:
        late99.start_thread(Handler.usrelay, cb=getattr(mgauto.AUTO, "cb", None))  # paper only: never sends an order
        ddown.start_thread(Handler.usrelay, cb=getattr(mgauto.AUTO, "cb", None))  # paper only, OFF until dd_paper: never sends an order
    if not a.no_coinauto:
        coinauto.start_thread(Handler.usrelay)
    if not a.no_xfollow:
        xfollow.start_thread(os.path.expanduser(a.cache_dir), Handler.usrelay, cb=getattr(mgauto.AUTO, "cb", None))
    if not a.no_chop:  # the owner, 2026-12-12: "1-5 how choppy it is ... keep note of that for analysis"; market data only
        try:
            chop.start(os.path.expanduser(a.cache_dir), cb=getattr(mgauto.AUTO, "cb", None))
        except Exception as e:
            sys.stderr.write(f"chop not started: {type(e).__name__}\n")
    if a.wallets and not a.no_wallets:
        wallets.start_thread(os.path.expanduser(a.cache_dir))
    srv = Server((a.host, a.port), Handler)
    print(f"Polymarket chart on http://{a.host}:{a.port}/  (cache: {os.path.expanduser(a.cache_dir)})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
