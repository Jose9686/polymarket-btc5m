"""btcwhales.py — the real Bitcoin whales: big BTC trades on the exchanges, live. MARKET DATA ONLY, no key, no order.

the owner, 2026-12-04: "look for the actual whales on the actual btc", "add that to the system as well". The whale page already shows
polymarket.com's big bettors; this is the other kind: big buys and sells of Bitcoin itself, spot and perpetual futures.

Every venue is a public websocket, one thread each, standard library only (frame code from usstream.py):
    coinbase      spot BTC-USD        ws-feed.exchange.coinbase.com          matches     (side = MAKER side: taker is the other)
    kraken        spot BTC/USD        ws.kraken.com/v2                       trade       (side = taker)
    binance       spot BTCUSDT        stream.binance.com:9443                aggTrade    (m = buyer was maker -> taker sold)
    binance_perp  perp BTCUSDT        fstream.binance.com                    aggTrade
    bybit_perp    perp BTCUSDT        stream.bybit.com/v5/public/linear      publicTrade (S = taker side)
    okx_perp      perp BTC-USDT-SWAP  ws.okx.com:8443/ws/v5/public           trades      (sz in contracts of 0.01 BTC)
    deribit_perp  perp BTC-PERPETUAL  www.deribit.com/ws/api/v2              trades      (amount in USD)
Some exchanges refuse US addresses. A venue that cannot connect is NAMED in /api/btcwhales with its error, never a silent zero.
USDT is counted as USD (it trades within a few tenths of a percent of it).

What counts:
    print       fills on one venue by the same taker side within MERGE_MS are one trade (one order fills as many pieces)
    whale       a print of MIN_USD ($100K) or more; the page and the window view filter higher ($250K by default)
    flow        every trade, whale or not, summed per 5-minute window and venue: taker buy $ and taker sell $
A taker BUY lifts the offer (pushes the price up); a taker SELL hits the bid.

Files (in the cache dir, one per UTC day, last KEEP_DAYS kept; cloud ops exports them with the day's data):
    btcwhales_<day>.jsonl           one line per whale print: {"ts" ms, "venue", "side", "usd", "px", "btc"}
    btcwhales_windows_<day>.jsonl   one line per settled 5-minute window: {"start", per-venue flow and whale $, BTC open/close}

FOR AUTO: flow(start, upto_ms, min_usd) gives the whale and total flow of a window so far. Auto does NOT use it for any
decision: the 2026-12-01 study found polymarket.com whales had no edge, and these have not been tested yet. It becomes an input
only if the "learn from the owner's manual trading" work shows it helps inside the whole system, and the owner turns it on.
"""
import base64
import hashlib
import json
import os
import socket
import ssl
import sys
import threading
import time
from collections import deque

from usstream import GUID, OP_CLOSE, OP_PING, OP_PONG, OP_TEXT, FrameDecoder, MessageAssembler, encode_frame

MIN_USD = 100_000
MERGE_MS = 200
SEC = 300
KEEP_MS = 6 * 3600 * 1000  # whale prints held in memory (the page shows the last 2 hours)
KEEP_WINDOWS = 300  # ~25 hours of window totals in memory
KEEP_DAYS = 30
MAX_PRINTS = 60_000

VENUES = {
    "coinbase": {"kind": "spot", "host": "ws-feed.exchange.coinbase.com", "port": 443, "path": "/",
                 "sub": {"type": "subscribe", "product_ids": ["BTC-USD"], "channels": ["matches", "heartbeat"]}},
    "kraken": {"kind": "spot", "host": "ws.kraken.com", "port": 443, "path": "/v2",
               "sub": {"method": "subscribe", "params": {"channel": "trade", "symbol": ["BTC/USD"], "snapshot": False}}},
    "binance": {"kind": "spot", "host": "stream.binance.com", "port": 9443, "path": "/ws/btcusdt@aggTrade", "sub": None},
    "binance_perp": {"kind": "perp", "host": "fstream.binance.com", "port": 443, "path": "/ws/btcusdt@aggTrade", "sub": None},
    "bybit_perp": {"kind": "perp", "host": "stream.bybit.com", "port": 443, "path": "/v5/public/linear",
                   "sub": {"op": "subscribe", "args": ["publicTrade.BTCUSDT"]}, "ping": (20, '{"op":"ping"}')},
    "okx_perp": {"kind": "perp", "host": "ws.okx.com", "port": 8443, "path": "/ws/v5/public",
                 "sub": {"op": "subscribe", "args": [{"channel": "trades", "instId": "BTC-USDT-SWAP"}]}, "ping": (20, "ping")},
    "deribit_perp": {"kind": "perp", "host": "www.deribit.com", "port": 443, "path": "/ws/api/v2",
                     "sub": {"jsonrpc": "2.0", "id": 1, "method": "public/subscribe", "params": {"channels": ["trades.BTC-PERPETUAL.raw"]}},
                     "ping": (20, '{"jsonrpc":"2.0","id":2,"method":"public/test","params":{}}')},
}
OKX_CT_BTC = 0.01
# Rolling views (the owner, 2026-12-12: "15 min", "30 and hour and day"): per-minute sums kept 25 h, one pair per whale size.
ROLL_SIZES = (100_000, 250_000, 500_000, 1_000_000)
ROLL_SPANS = (("15m", 900), ("30m", 1800), ("1h", 3600), ("1d", 86400))
ROLL_KEEP_S = 25 * 3600


def log(msg):
    sys.stderr.write(f"btcwhales: {msg}\n")
    sys.stderr.flush()


def _f(x):
    try:
        v = float(x)
        return v if v == v and v > 0 else None
    except (TypeError, ValueError):
        return None


def _iso(s):
    from datetime import datetime
    try:
        s = s.replace("Z", "+00:00")
        if "." in s:
            head, rest = s.split(".", 1)
            frac, tz = (rest.split("+", 1) + [""])[:2]
            s = f"{head}.{frac[:6]}" + (f"+{tz}" if tz else "")
        return int(datetime.fromisoformat(s).timestamp() * 1000)
    except (AttributeError, ValueError):
        return None


def parse(venue, text, recv_ms):
    """Trades in one message: [(ts_ms, taker 'buy'|'sell', usd, price, btc)]. Unknown or control messages -> []."""
    try:
        m = json.loads(text)
    except ValueError:
        return []
    out = []

    def add(ts, side, px, btc=None, usd=None):
        px = _f(px)
        if not px or side not in ("buy", "sell"):
            return
        if usd is None:
            btc = _f(btc)
            if not btc:
                return
            usd = btc * px
        else:
            usd = _f(usd)
            if not usd:
                return
            btc = usd / px
        ts = ts if isinstance(ts, (int, float)) and abs(ts - recv_ms) < 120_000 else recv_ms
        out.append((int(ts), side, usd, px, btc))

    if not isinstance(m, dict):
        return out
    if venue == "coinbase":
        if m.get("type") == "match":  # 'last_match' is the one trade before we subscribed: skip
            add(_iso(m.get("time")), "sell" if m.get("side") == "buy" else "buy", m.get("price"), m.get("size"))
    elif venue == "kraken":
        if m.get("channel") == "trade" and m.get("type") == "update":
            for d in m.get("data") or []:
                add(_iso(d.get("timestamp")), d.get("side"), d.get("price"), d.get("qty"))
    elif venue in ("binance", "binance_perp"):
        if m.get("e") == "aggTrade":
            add(m.get("T"), "sell" if m.get("m") else "buy", m.get("p"), m.get("q"))
    elif venue == "bybit_perp":
        if str(m.get("topic", "")).startswith("publicTrade"):
            for d in m.get("data") or []:
                add(d.get("T"), str(d.get("S", "")).lower(), d.get("p"), d.get("v"))
    elif venue == "okx_perp":
        if (m.get("arg") or {}).get("channel") == "trades":
            for d in m.get("data") or []:
                sz = _f(d.get("sz"))
                add(int(d["ts"]) if str(d.get("ts", "")).isdigit() else None, d.get("side"), d.get("px"), sz * OKX_CT_BTC if sz else None)
    elif venue == "deribit_perp":
        p = m.get("params") or {}
        if m.get("method") == "subscription" and str(p.get("channel", "")).startswith("trades."):
            for d in p.get("data") or []:
                add(d.get("timestamp"), d.get("direction"), d.get("price"), usd=d.get("amount"))
    return out


def _empty_flow():
    return {"buy": 0.0, "sell": 0.0, "wbuy": 0.0, "wsell": 0.0, "wn": 0}


class Book:
    """Whale prints and per-window flow from every venue. Thread-safe; small (prints >= MIN_USD only, window sums)."""

    def __init__(self, cache_dir=None, min_usd=MIN_USD):
        self.min_usd, self.dir = min_usd, cache_dir
        self.lock = threading.Lock()
        self.prints = deque()  # dicts, oldest first
        self.cur = {}  # venue -> print still being merged
        self.windows = {}  # start -> {"venues": {venue: flow}, "open": px, "close": px}
        self.flushed = set()
        self.unwritten = []  # closed prints not yet in the day file (closed in add() or tick())
        self.minutes = {}  # minute start (s) -> {"buy", "sell", "w": [[buy, sell] per ROLL_SIZES]}

    def _minute(self, ts_ms):
        m = ts_ms // 60000 * 60
        b = self.minutes.get(m)
        if b is None:
            b = self.minutes[m] = {"buy": 0.0, "sell": 0.0, "w": [[0.0, 0.0] for _ in ROLL_SIZES]}
        return b

    def _roll_whale(self, p):
        b, i = self._minute(p["ts"]), 0 if p["side"] == "buy" else 1
        for k, size in enumerate(ROLL_SIZES):
            if p["usd"] >= size:
                b["w"][k][i] += p["usd"]

    def load_history(self, now=None):
        """Refill the rolling sums from the day files after a restart: whale orders from btcwhales_<day>.jsonl, all-trade flow from
        btcwhales_windows_<day>.jsonl (each settled window's flow is put on its first minute). Today and yesterday only."""
        if not self.dir:
            return 0
        now = now or time.time()
        cut = (now - ROLL_KEEP_S) * 1000
        n = 0
        for d in (now - 86400, now):
            day = time.strftime("%Y-%m-%d", time.gmtime(d))
            for name in ("btcwhales", "btcwhales_windows"):
                try:
                    f = open(os.path.join(self.dir, f"{name}_{day}.jsonl"))
                except OSError:
                    continue
                with f, self.lock:
                    for ln in f:
                        try:
                            r = json.loads(ln)
                            if name == "btcwhales":
                                if r["ts"] >= cut:
                                    self._roll_whale(r); n += 1
                            elif r["start"] * 1000 >= cut:
                                b = self._minute(r["start"] * 1000)
                                for fl in r["venues"].values():
                                    b["buy"] += fl.get("buy", 0); b["sell"] += fl.get("sell", 0)
                        except (ValueError, KeyError, TypeError):
                            continue
        return n

    def rolling(self, now_ms, min_usd):
        """{span: {wbuy, wsell, buy, sell}} over the last 15 min, 30 min, 1 h and 1 day (by minute; the current minute counts).
        Whale sums use the biggest of ROLL_SIZES that is <= min_usd."""
        k = max([i for i, s in enumerate(ROLL_SIZES) if s <= min_usd] or [0])
        out = {}
        with self.lock:
            items = list(self.minutes.items())
        for name, span in ROLL_SPANS:
            lo = (now_ms // 60000 * 60) - span + 60
            xs = [b for m, b in items if m >= lo]
            out[name] = {"wbuy": round(sum(b["w"][k][0] for b in xs)), "wsell": round(sum(b["w"][k][1] for b in xs)),
                         "buy": round(sum(b["buy"] for b in xs)), "sell": round(sum(b["sell"] for b in xs))}
        out["size"] = ROLL_SIZES[k]
        return out

    def add(self, venue, trades):
        done = []
        with self.lock:
            for ts, side, usd, px, btc in trades:
                start = ts // 1000 // SEC * SEC
                w = self.windows.get(start)
                if w is None:
                    w = self.windows[start] = {"venues": {}, "open": None, "close": None}
                fl = w["venues"].setdefault(venue, _empty_flow())
                fl[side] += usd
                self._minute(ts)[side] += usd
                if venue == "coinbase":
                    w["open"] = w["open"] or px
                    w["close"] = px
                c = self.cur.get(venue)
                if c and c["side"] == side and ts - c["last"] <= MERGE_MS and ts // 1000 // SEC * SEC == c["start"]:
                    c["usd"] += usd; c["btc"] += btc; c["last"] = ts; c["px"] = px
                    continue
                if c:
                    done.append(self._close(venue))
                self.cur[venue] = {"ts": ts, "last": ts, "venue": venue, "side": side, "usd": usd, "btc": btc, "px0": px, "px": px,
                                   "start": ts // 1000 // SEC * SEC}
        return [d for d in done if d]

    def _close(self, venue):
        c = self.cur.pop(venue, None)
        if not c or c["usd"] < self.min_usd:
            return None
        p = {"ts": c["ts"], "venue": venue, "kind": VENUES.get(venue, {}).get("kind", ""), "side": c["side"], "usd": round(c["usd"]),
             "btc": round(c["btc"], 4), "px": round(c["usd"] / c["btc"], 1) if c["btc"] else c["px"]}
        fl = self.windows.get(c["start"], {}).get("venues", {}).get(venue)
        if fl is not None:
            fl["w" + c["side"]] += c["usd"]
            fl["wn"] += 1
        self.prints.append(p)
        self.unwritten.append(p)
        self._roll_whale(p)
        while len(self.prints) > MAX_PRINTS or (self.prints and self.prints[0]["ts"] < p["ts"] - KEEP_MS):
            self.prints.popleft()
        return p

    def tick(self, now_ms):
        """Close prints idle for MERGE_MS, write them and every window that ended 5+ s ago. Called once a second."""
        out, wins = [], []
        with self.lock:
            for v in list(self.cur):
                if now_ms - self.cur[v]["last"] > MERGE_MS:
                    p = self._close(v)
                    if p:
                        out.append(p)
            for s in sorted(self.windows):
                if s + SEC + 5 <= now_ms / 1000 and s not in self.flushed:
                    self.flushed.add(s)
                    wins.append(self._window_row(s))
            cut = now_ms // 1000 - ROLL_KEEP_S
            for m in [m for m in self.minutes if m < cut]:
                del self.minutes[m]
            for s in sorted(self.windows)[:-KEEP_WINDOWS]:
                del self.windows[s]
                self.flushed.discard(s)
            todo, self.unwritten = self.unwritten, []
        self._write(todo, wins)
        return out

    def _window_row(self, s):
        w = self.windows[s]
        return {"start": s, "open": w["open"], "close": w["close"], "min_usd": self.min_usd,
                "venues": {v: {k: (round(x) if isinstance(x, float) else x) for k, x in fl.items()} for v, fl in w["venues"].items()}}

    def _write(self, prints, wins):
        if not self.dir or not (prints or wins):
            return
        try:
            for name, rows, key in (("btcwhales", prints, "ts"), ("btcwhales_windows", wins, "start")):
                by = {}
                for r in rows:
                    t = r[key] / 1000 if key == "ts" else r[key]
                    by.setdefault(time.strftime("%Y-%m-%d", time.gmtime(t)), []).append(r)
                for day, rs in by.items():
                    with open(os.path.join(self.dir, f"{name}_{day}.jsonl"), "a") as f:
                        f.write("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rs))
        except OSError as e:
            log(f"write failed: {e}")

    def prune_files(self, now=None):
        if not self.dir:
            return
        cut = time.strftime("%Y-%m-%d", time.gmtime((now or time.time()) - KEEP_DAYS * 86400))
        for fn in os.listdir(self.dir):
            if fn.startswith("btcwhales") and fn.endswith(".jsonl"):
                day = fn.rsplit("_", 1)[-1][:-6]
                if len(day) == 10 and day < cut:
                    try:
                        os.remove(os.path.join(self.dir, fn))
                    except OSError:
                        pass

    def flow(self, start, upto_ms=None, min_usd=None):
        """A window's flow so far, all venues: {buy, sell, wbuy, wsell, wn, by_venue}. Whale sums at min_usd (default MIN_USD)."""
        min_usd = self.min_usd if min_usd is None else min_usd
        with self.lock:
            w = self.windows.get(start)
            vs = {v: dict(fl) for v, fl in (w or {}).get("venues", {}).items()}
            ps = [p for p in self.prints if start * 1000 <= p["ts"] < (start + SEC) * 1000 and (upto_ms is None or p["ts"] <= upto_ms)]
        tot = {"buy": sum(f["buy"] for f in vs.values()), "sell": sum(f["sell"] for f in vs.values())}
        big = [p for p in ps if p["usd"] >= min_usd]
        tot.update(wbuy=sum(p["usd"] for p in big if p["side"] == "buy"), wsell=sum(p["usd"] for p in big if p["side"] == "sell"), wn=len(big))
        tot["by_venue"] = vs
        return tot

    def recent(self, since_ms, min_usd):
        with self.lock:
            return [p for p in self.prints if p["ts"] >= since_ms and p["usd"] >= min_usd]


class VenueFeed:
    def __init__(self, name, book):
        self.name, self.cfg, self.book = name, VENUES[name], book
        self.stop = threading.Event()
        self.sock = None
        self.state = {"connected": False, "since_ms": None, "last_ms": None, "error": None, "trades": 0, "whales": 0, "connects": 0}

    def _connect(self):
        host, port, path = self.cfg["host"], self.cfg["port"], self.cfg["path"]
        raw = socket.create_connection((host, port), timeout=10)
        s = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
        key = base64.b64encode(os.urandom(16)).decode()
        hp = host if port == 443 else f"{host}:{port}"
        s.sendall((f"GET {path} HTTP/1.1\r\nHost: {hp}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                   f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\nUser-Agent: desk-polychart/1.0\r\n\r\n").encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = s.recv(4096)
            if not chunk:
                raise ConnectionError("closed during handshake")
            resp += chunk
            if len(resp) > 16384:
                raise ConnectionError("handshake too long")
        head, rest = resp.split(b"\r\n\r\n", 1)
        lines = head.decode("latin-1").split("\r\n")
        if " 101 " not in lines[0] + " ":
            raise ConnectionError(f"refused: {lines[0][:80]}")
        h = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:])}
        if h.get("sec-websocket-accept") != base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode():
            raise ConnectionError("bad Sec-WebSocket-Accept")
        return s, rest

    def _session(self):
        self.sock, data = self._connect()
        if self.cfg.get("sub"):
            self.sock.sendall(encode_frame(OP_TEXT, json.dumps(self.cfg["sub"])))
        self.state.update(connected=True, since_ms=int(time.time() * 1000), error=None)
        self.state["connects"] += 1
        log(f"{self.name} connected")
        dec, asm = FrameDecoder(), MessageAssembler()
        self.sock.settimeout(1.0)
        last_rx = last_ping = time.time()
        ping = self.cfg.get("ping")
        while not self.stop.is_set():
            if data:
                last_rx = time.time()
                for op, fin, p in dec.feed(data):
                    m = asm.push(op, fin, p)
                    if not m:
                        continue
                    op_, msg = m
                    if op_ == OP_PING:
                        self.sock.sendall(encode_frame(OP_PONG, msg))
                    elif op_ == OP_CLOSE:
                        raise ConnectionError("server closed")
                    elif op_ == OP_TEXT:
                        now = int(time.time() * 1000)
                        tr = parse(self.name, msg.decode("utf-8", "replace"), now)
                        if tr:
                            self.state["trades"] += len(tr)
                            self.state["last_ms"] = now
                            self.state["whales"] += len(self.book.add(self.name, tr))
            if ping and time.time() - last_ping > ping[0]:
                self.sock.sendall(encode_frame(OP_TEXT, ping[1]))
                last_ping = time.time()
            if time.time() - last_rx > 60:
                raise ConnectionError("no data for 60 s")
            try:
                data = self.sock.recv(65536)
                if not data:
                    raise ConnectionError("socket closed")
            except socket.timeout:
                data = b""

    def run(self):
        delay = 2.0
        while not self.stop.is_set():
            t0 = time.time()
            try:
                self._session()
            except Exception as e:
                self.state["error"] = f"{type(e).__name__}: {str(e)[:120]}"
                log(f"{self.name} disconnected: {self.state['error']}")
            finally:
                self.state["connected"] = False
                try:
                    self.sock and self.sock.close()
                except OSError:
                    pass
            delay = 2.0 if time.time() - t0 > 60 else min(delay * 2, 300.0)  # a venue that refuses us is retried every 5 min
            self.stop.wait(delay)


class Recorder:
    def __init__(self, cache_dir=None, venues=None):
        self.book = Book(cache_dir)
        try:
            log(f"rolling sums refilled from {self.book.load_history()} saved whale orders")
        except Exception as e:  # never stop the recorder over old files
            log(f"history not loaded: {type(e).__name__}: {e}")
        self.feeds = {n: VenueFeed(n, self.book) for n in (venues or VENUES)}

    def start(self):
        for n, f in self.feeds.items():
            threading.Thread(target=f.run, name=f"btcwhales-{n}", daemon=True).start()
        threading.Thread(target=self._ticker, name="btcwhales-tick", daemon=True).start()
        return self

    def _ticker(self):
        n = 0
        while True:
            try:
                self.book.tick(int(time.time() * 1000))
                n += 1
                if n % 3600 == 1:
                    self.book.prune_files()
            except Exception as e:
                log(f"tick: {type(e).__name__}: {e}")
            time.sleep(1)

    def status(self, min_usd=250_000, since_ms=None, windows=13):
        now = int(time.time() * 1000)
        since_ms = max(since_ms or 0, now - 2 * 3600 * 1000)
        cur = now // 1000 // SEC * SEC
        wins = []
        for i in range(windows):
            s = cur - i * SEC
            f = self.book.flow(s, min_usd=min_usd)
            with self.book.lock:
                w = self.book.windows.get(s) or {}
            wins.append({"start": s, "open": w.get("open"), "close": w.get("close"), **f})
        venues = {}
        for n, f in self.feeds.items():
            st = dict(f.state)
            st["kind"] = VENUES[n]["kind"]
            st["live"] = bool(st["connected"] and st["last_ms"] and now - st["last_ms"] < 120_000)
            venues[n] = st
        return {"now_ms": now, "sec": SEC, "min_usd": min_usd, "rolling": self.book.rolling(now, min_usd), "history_from": min(self.book.minutes) if self.book.minutes else None, "record_min_usd": self.book.min_usd, "venues": venues,
                "prints": self.book.recent(since_ms, min_usd)[-2000:], "windows": wins,
                "note": "Information only. Auto does not use this for any decision (untested)."}


REC = None


def start(cache_dir=None):
    global REC
    REC = Recorder(cache_dir).start()
    return REC


def flow(start, upto_ms=None, min_usd=None):
    """For Auto and the research threads: a window's exchange whale and total flow so far, or None if the recorder is off."""
    return REC.book.flow(start, upto_ms, min_usd) if REC else None


if __name__ == "__main__":  # manual check: python3 btcwhales.py  (venue status and whale prints every 10 s)
    r = start()
    while True:
        time.sleep(10)
        st = r.status(min_usd=MIN_USD)
        print({n: (v["live"], v["trades"], v["error"]) for n, v in st["venues"].items()})
        for p in st["prints"][-5:]:
            print(p)
