#!/usr/bin/env python3
"""poly5m_ticks.py — TICK-BY-TICK recorder for Polymarket's 5-minute BTC Up/Down market (the owner, 2026-11-02: "like all the graphs
and everything correct tick by tick", "make it possible"). PUBLIC feeds only: no key is read, nothing is ever sent to a venue
except a subscribe message. It records three streams, every message as the venue pushes it:

  poly       Polymarket CLOB market channel (wss://ws-subscriptions-clob.polymarket.com/ws/market) for the live window
             btc-updown-5m-<start> and the next one: every book snapshot, every price-level change (with best bid / ask),
             every trade (last_trade_price). One socket per window, opened 60 s before it starts and closed 30 s after it
             ends, so the roll to the next window never leaves a gap and no token is recorded twice.
  coinbase   Coinbase BTC-USD `ticker` channel: every trade, with best bid / ask (a BRTI constituent).
  chainlink  Polymarket's live-data socket (wss://ws-live-data.polymarket.com), topic crypto_prices_chainlink btc/usd: the
             Chainlink BTC/USD feed the 5-minute market SETTLES on.
  windows    one row per window: slug, start, token ids, and later the winner from Gamma (checked from 2 min after the end).

Files: cache/poly5m_ticks/<UTC date>/<HH>_<stream>.jsonl (full, server only, bulky), gzipped once the hour is closed.
`--export` writes the thin timeline cache/poly5m_ticks/export/<date>/<HH>.jsonl.gz (best bid/ask changes, trades, BTC price
changes, Chainlink) that deploy/server/poly5m_ticks_push.sh publishes to the git branch `poly5m-ticks`, so a cloud thread can
read it. Row formats are in research/poly5m_ticks/README.md.

    python3 paper/poly5m_ticks.py --run                    # forever (unit desk-poly5m-ticks via recorders.sh)
    python3 paper/poly5m_ticks.py --status                 # <= 10 lines: last message age and count per stream
    python3 paper/poly5m_ticks.py --compact --export       # gzip closed hours, build the thin export (the push script runs it)
    python3 paper/poly5m_ticks.py --window 1793617500 [--dir D] [--csv F]   # one window tick by tick, from full or export files

NOT VERIFIED LIVE from the cloud (it cannot reach Polymarket): the message shapes follow the CLOB docs and app/js/ws.js;
the Chainlink topic follows Polymarket's RTDS docs. --status names a stream that is silent, so the first hour on the server is the
check. Tests: tests/test_poly5m_ticks.py (mocked feeds).
"""
import argparse, asyncio, datetime as dt, glob, gzip, json, os, shutil, sys, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.dirname(HERE)
OUT = os.path.join(ROOT, "cache", "poly5m_ticks")
GAMMA = "https://gamma-api.polymarket.com"
CLOB_WS = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
RTDS_WS = "wss://ws-live-data.polymarket.com"
# NO server-side filter (measured on desk-server 2026-11-19, job 20261119-1545-rtds-chainlink-probe): with
# filters '{"symbol":"btc/usd"}' the feed sends ONE history snapshot and then nothing for 20 s, so the recorder and the paper
# trader saw zero Chainlink rows. Unfiltered it streams ~1 update/s per symbol; parse_chainlink keeps btc/usd only.
CHAINLINK_SUB = {"action": "subscribe", "subscriptions": [{"topic": "crypto_prices_chainlink", "type": "*"}]}
CB_WS = "wss://ws-feed.exchange.coinbase.com"
UA = {"User-Agent": "Mozilla/5.0 (desk research; poly5m_ticks.py)"}
SILENCE_S = 60                         # an open feed with no useful row for this long is reopened
STEP, PRE, POST = 300, 60, 30          # window length; open the window's socket PRE s early, keep it POST s after the end
MIN_FREE = 3_000_000_000               # stop writing (and say so) below 3 GB free
STREAMS = ("poly", "coinbase", "chainlink", "windows")


def now_ms():
    return int(time.time() * 1000)


def ms_of(v):
    """A venue timestamp (s, ms, or ISO string) -> ms, or None."""
    if v is None or v == "":
        return None
    if isinstance(v, str) and not v.replace(".", "", 1).isdigit():
        try:
            return int(dt.datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp() * 1000)
        except ValueError:
            return None
    x = float(v)
    return int(x if x > 1e11 else x * 1000)


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def slug(start):
    return f"btc-updown-5m-{int(start)}"


# ---------------------------------------------------------------- parsers: raw message -> rows
def parse_poly(raw, tokens, recv):
    """CLOB market message -> rows [recv_ms, srv_ms, start, outcome, kind, ...]. tokens = {token_id: (start, outcome)}.
    kind 'b' book:   + [bids [[p,s],..], asks [[p,s],..]]
    kind 'c' change: + [side, price, size (new total at the level), best_bid, best_ask]
    kind 't' trade:  + [side (taker), price, size]
    kind 'k' tick size change: + [old, new]"""
    if raw in ("PONG", "") or not isinstance(raw, str):
        return []
    try:
        m = json.loads(raw)
    except ValueError:
        return []
    rows = []
    for e in (m if isinstance(m, list) else [m]):
        if not isinstance(e, dict):
            continue
        srv, kind = ms_of(e.get("timestamp")), e.get("event_type")

        def head(asset):
            w = tokens.get(str(asset))
            return [recv, srv, w[0], w[1]] if w else None
        if kind == "book":
            h = head(e.get("asset_id"))
            if h:
                lv = lambda xs: [[num(x.get("price")), num(x.get("size"))] for x in (xs or []) if isinstance(x, dict)]
                rows.append(h + ["b", lv(e.get("bids") or e.get("buys")), lv(e.get("asks") or e.get("sells"))])
        elif kind == "price_change":
            for c in e.get("price_changes") or []:
                h = head(c.get("asset_id"))
                if h:
                    rows.append(h + ["c", c.get("side"), num(c.get("price")), num(c.get("size")), num(c.get("best_bid")), num(c.get("best_ask"))])
            for c in e.get("changes") or []:            # older shape: asset on the event, no best bid / ask
                h = head(e.get("asset_id"))
                if h:
                    rows.append(h + ["c", c.get("side"), num(c.get("price")), num(c.get("size")), None, None])
        elif kind == "last_trade_price":
            h = head(e.get("asset_id"))
            if h:
                rows.append(h + ["t", e.get("side"), num(e.get("price")), num(e.get("size"))])
        elif kind == "tick_size_change":
            h = head(e.get("asset_id"))
            if h:
                rows.append(h + ["k", num(e.get("old_tick_size")), num(e.get("new_tick_size"))])
    return rows


def parse_coinbase(raw, recv):
    """Coinbase ticker -> [recv_ms, exch_ms, price, size, taker side, best_bid, best_ask, trade_id] or None."""
    try:
        m = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(m, dict) or m.get("type") != "ticker" or m.get("product_id", "BTC-USD") != "BTC-USD":
        return None
    p = num(m.get("price"))
    if p is None:
        return None
    return [recv, ms_of(m.get("time")), p, num(m.get("last_size")), m.get("side"), num(m.get("best_bid")), num(m.get("best_ask")),
            m.get("trade_id")]


def parse_chainlink(raw, recv):
    """RTDS crypto_prices_chainlink message -> list of [recv_ms, src_ms, price]. Accepts one update or a batch in payload.data."""
    try:
        m = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(m, dict) or "chainlink" not in str(m.get("topic", "")):
        return []
    p = m.get("payload") or {}
    if str(p.get("symbol", "")).lower() != "btc/usd":     # unfiltered feed: every coin arrives, a frame without a symbol is not ours
        return []
    pts = p.get("data") if isinstance(p.get("data"), list) else [p]
    out = []
    for x in pts:
        v = num(x.get("value", x.get("price")))
        if v is not None:
            out.append([recv, ms_of(x.get("timestamp")), v])
    return out


# ---------------------------------------------------------------- storage
class Store:
    """Append-only JSONL per (UTC hour, stream). Rows are buffered and flushed every second. Writes stop below MIN_FREE."""

    def __init__(self, root=OUT, min_free=MIN_FREE, clock=time.time):
        self.root, self.min_free, self.clock = root, min_free, clock
        self.buf = {s: [] for s in STREAMS}
        self.count = {s: 0 for s in STREAMS}; self.last = {s: None for s in STREAMS}
        self.full, self.started = False, clock()

    def add(self, stream, row):
        self.buf[stream].append(row); self.count[stream] += 1; self.last[stream] = self.clock()

    def path(self, stream, t):
        d = dt.datetime.fromtimestamp(t, dt.timezone.utc)
        return os.path.join(self.root, f"{d:%Y-%m-%d}", f"{d:%H}_{stream}.jsonl")

    def flush(self):
        os.makedirs(self.root, exist_ok=True)
        self.full = shutil.disk_usage(self.root).free < self.min_free
        for s, rows in self.buf.items():
            if not rows:
                continue
            self.buf[s] = []
            if self.full:
                continue
            by = {}
            for r in rows:                              # a row goes in the hour of its receipt time
                by.setdefault(self.path(s, (r[0] if isinstance(r, list) else r["recv"]) / 1000), []).append(r)
            for p, rs in by.items():
                os.makedirs(os.path.dirname(p), exist_ok=True)
                with open(p, "a") as f:
                    f.write("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rs))
        st = {"at": dt.datetime.now(dt.timezone.utc).isoformat()[:19] + "Z", "up_s": int(self.clock() - self.started),
              "disk_full": self.full, "streams": {s: {"rows": self.count[s], "last_age_s": None if self.last[s] is None
                                                       else round(self.clock() - self.last[s], 1)} for s in STREAMS}}
        tmp = os.path.join(self.root, "status.json.tmp")
        with open(tmp, "w") as f:
            json.dump(st, f)
        os.replace(tmp, os.path.join(self.root, "status.json"))


# ---------------------------------------------------------------- Gamma
def http_get(url, timeout=10):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        return json.loads(r.read())


def lookup(start, get=http_get):
    """Gamma event for the window -> {slug, start, tokens {outcome: token}, winner (1 Up / 0 Down / None)} or None."""
    ev = get(f"{GAMMA}/events?slug={slug(start)}")
    if not (isinstance(ev, list) and ev):
        return None
    m = (ev[0].get("markets") or [{}])[0]
    try:
        outs = json.loads(m.get("outcomes") or "[]"); toks = json.loads(m.get("clobTokenIds") or "[]")
        prices = json.loads(m.get("outcomePrices") or "[]")
    except (TypeError, ValueError):
        return None
    if not outs or len(outs) != len(toks):
        return None
    tokens = {str(o): str(t) for o, t in zip(outs, toks)}
    winner = None
    if (m.get("closed") or m.get("umaResolutionStatus") == "resolved") and len(prices) == len(outs):
        px = {str(o): num(p) for o, p in zip(outs, prices)}
        if px.get("Up") == 1.0:
            winner = 1
        elif px.get("Down") == 1.0:
            winner = 0
    return {"slug": slug(start), "start": int(start), "tokens": tokens, "winner": winner}


def wanted(now):
    """Window starts whose socket should be open at time `now`: [start-PRE, start+STEP+POST)."""
    cur = int(now) // STEP * STEP
    return [w for w in (cur - STEP, cur, cur + STEP) if w - PRE <= now < w + STEP + POST]


# ---------------------------------------------------------------- the feeds
def ws_connect(url):
    try:
        from websockets.asyncio.client import connect  # websockets >= 13
    except ImportError:
        from websockets import connect  # older
    return connect(url, open_timeout=15, ping_interval=20, max_size=2 ** 23)


async def pinger(ws, every, text="PING"):
    while True:
        await asyncio.sleep(every)
        await ws.send(text)


async def feed(name, url, sub, on_msg, log, ping_text=None, ping_every=10, stop=None, max_silence=None, last_ok=None):
    """Keep one socket open (reconnect with backoff), send `sub` on connect, hand every text message to on_msg.
    max_silence (s) + last_ok (-> ms of the last USEFUL row, or None): a socket that stays open but stops delivering what we
    subscribed to is closed and reopened. WHY (2026-11-30 13:45Z): the Chainlink feed went quiet without an error, the socket
    never dropped, and the paper trader's S1/S2 books saw no signal for three days."""
    backoff = 1
    while not (stop and stop()):
        try:
            async with ws_connect(url) as ws:
                await ws.send(json.dumps(sub)); log(f"{name}: connected"); backoff = 1
                since = now_ms()
                pt = asyncio.create_task(pinger(ws, ping_every, ping_text)) if ping_text else None
                try:
                    while not (stop and stop()):
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=min(5, max_silence or 5))
                        except asyncio.TimeoutError:
                            raw = None
                        if raw is not None:
                            if isinstance(raw, bytes):
                                raw = raw.decode("utf-8", "replace")
                            on_msg(raw, now_ms())
                        if max_silence:
                            ref = max(since, (last_ok() if last_ok else None) or 0)
                            if now_ms() - ref > max_silence * 1000:
                                log(f"{name}: no data for {max_silence} s on an open socket; reconnecting")
                                break
                finally:
                    if pt:
                        pt.cancel()
            if stop and stop():
                return
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — log, back off, reconnect
            log(f"{name}: {type(e).__name__}: {str(e)[:160]}")
        await asyncio.sleep(backoff); backoff = min(backoff * 2, 30)


async def window_task(start, store, log, get=http_get):
    """Find the window's tokens (retry every 5 s), then record its CLOB channel until start+STEP+POST."""
    info = None
    while info is None and time.time() < start + STEP:
        try:
            info = await asyncio.to_thread(lookup, start, get)
        except Exception as e:  # noqa: BLE001
            log(f"gamma {slug(start)}: {type(e).__name__}: {str(e)[:120]}")
        if info is None:
            await asyncio.sleep(5)
    if info is None:
        log(f"{slug(start)}: Gamma never listed it; window not recorded"); return
    store.add("windows", {"recv": now_ms(), "slug": info["slug"], "start": start, "tokens": info["tokens"], "winner": None})
    tokens = {t: (start, o[0].upper()) for o, t in info["tokens"].items()}    # outcome 'U' / 'D'
    end = start + STEP + POST
    on = lambda raw, recv: [store.add("poly", r) for r in parse_poly(raw, tokens, recv)]
    await feed(f"poly {start}", CLOB_WS, {"assets_ids": list(tokens), "type": "market"}, on, log, ping_text="PING", ping_every=10,
               stop=lambda: time.time() >= end)


async def resolve_task(start, store, log, get=http_get):
    """From 2 min after the end, ask Gamma for the winner every 60 s, for up to an hour."""
    await asyncio.sleep(max(0, start + STEP + 120 - time.time()))
    for _ in range(60):
        try:
            info = await asyncio.to_thread(lookup, start, get)
            if info and info["winner"] is not None:
                store.add("windows", {"recv": now_ms(), "slug": info["slug"], "start": start, "tokens": info["tokens"],
                                      "winner": info["winner"]})
                return
        except Exception as e:  # noqa: BLE001
            log(f"resolve {slug(start)}: {type(e).__name__}")
        await asyncio.sleep(60)
    log(f"{slug(start)}: no winner after an hour")


async def run(log=print, root=OUT):
    store = Store(root)
    tasks = [
        asyncio.create_task(feed("coinbase", CB_WS, {"type": "subscribe", "product_ids": ["BTC-USD"], "channels": ["ticker", "heartbeat"]},
                                 lambda raw, recv: (r := parse_coinbase(raw, recv)) and store.add("coinbase", r), log)),
        asyncio.create_task(feed("chainlink", RTDS_WS, CHAINLINK_SUB,
            lambda raw, recv: [store.add("chainlink", r) for r in parse_chainlink(raw, recv)], log, ping_text="PING", ping_every=5,
            max_silence=SILENCE_S, last_ok=lambda: store.last["chainlink"] and store.last["chainlink"] * 1000)),
    ]
    windows, resolving, last_warn = {}, set(), 0
    while True:
        t = time.time()
        for w in wanted(t):
            if w not in windows:
                windows[w] = asyncio.create_task(window_task(w, store, log))
            if w not in resolving:
                resolving.add(w); tasks.append(asyncio.create_task(resolve_task(w, store, log)))
        for w in [w for w, k in windows.items() if k.done() and t >= w + STEP + POST]:
            del windows[w]
        tasks = [k for k in tasks if not k.done()]
        resolving = {w for w in resolving if t < w + STEP + 3900}
        store.flush()
        if store.full and t - last_warn > 600:
            log(f"disk below {MIN_FREE / 1e9:.0f} GB free: NOT writing"); last_warn = t
        await asyncio.sleep(1)


# ---------------------------------------------------------------- compaction, export, reading
def compact(root=OUT, now=None):
    """gzip every hour file older than the current UTC hour. Returns the files gzipped."""
    cur = dt.datetime.fromtimestamp(now or time.time(), dt.timezone.utc).strftime("%Y-%m-%d/%H")
    done = []
    for p in sorted(glob.glob(os.path.join(root, "????-??-??", "??_*.jsonl"))):
        key = os.path.basename(os.path.dirname(p)) + "/" + os.path.basename(p)[:2]
        if key >= cur:
            continue
        with open(p, "rb") as f, gzip.open(p + ".gz.tmp", "wb", compresslevel=6) as g:
            shutil.copyfileobj(f, g)
        os.replace(p + ".gz.tmp", p + ".gz"); os.remove(p); done.append(p + ".gz")
    return done


def read_rows(path):
    op = gzip.open if path.endswith(".gz") else open
    with op(path, "rt") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    yield json.loads(line)
                except ValueError:
                    continue                              # a torn last line from a crash


def thin(hour_files):
    """Full rows of one hour -> the thin timeline, sorted by receipt time. Rows:
       [ms, 'q', start, outcome, best_bid, best_ask]   Polymarket top of book changed (from 'c' or 'b')
       [ms, 't', start, outcome, side, price, size]   Polymarket trade
       [ms, 'cb', price]                              Coinbase BTC-USD trade price changed
       [ms, 'cl', price, src_ms]                       Chainlink BTC/USD update
       [ms, 'w', slug, start, tokens, winner]          window listed / resolved"""
    out, bbo, lastcb = [], {}, None
    for stream, path in sorted(hour_files, key=lambda x: x[0]):
        for r in read_rows(path):
            if stream == "poly":
                ms, _, start, o, kind = r[:5]
                if kind == "t":
                    out.append([ms, "t", start, o, r[5], r[6], r[7]])
                    continue
                if kind == "b":
                    bids = [p for p, s in r[5] if p is not None and s]; asks = [p for p, s in r[6] if p is not None and s]
                    q = (max(bids) if bids else None, min(asks) if asks else None)
                elif kind == "c" and (r[8] is not None or r[9] is not None):
                    q = (r[8], r[9])
                else:
                    continue
                if bbo.get((start, o)) != q:
                    bbo[(start, o)] = q; out.append([ms, "q", start, o, q[0], q[1]])
            elif stream == "coinbase":
                if r[2] != lastcb:
                    lastcb = r[2]; out.append([r[0], "cb", r[2]])
            elif stream == "chainlink":
                out.append([r[0], "cl", r[2], r[1]])
            elif stream == "windows":
                out.append([r["recv"], "w", r["slug"], r["start"], r["tokens"], r["winner"]])
    out.sort(key=lambda x: (x[0], x[1] != "w"))          # a window row before its own quotes at the same ms
    return out


def export(root=OUT, now=None):
    """Thin export of every CLOSED hour that has no export yet: root/export/<date>/<HH>.jsonl.gz. Returns paths written."""
    compact(root, now)
    hours = {}
    for p in glob.glob(os.path.join(root, "????-??-??", "??_*.jsonl.gz")):
        d, b = os.path.basename(os.path.dirname(p)), os.path.basename(p)
        hours.setdefault((d, b[:2]), []).append((b[3:].split(".")[0], p))
    wrote = []
    for (d, h), files in sorted(hours.items()):
        dst = os.path.join(root, "export", d, f"{h}.jsonl.gz")
        if os.path.exists(dst):
            continue
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with gzip.open(dst + ".tmp", "wt", compresslevel=9) as g:
            for r in thin(files):
                g.write(json.dumps(r, separators=(",", ":")) + "\n")
        os.replace(dst + ".tmp", dst); wrote.append(dst)
    return wrote


def window_timeline(start, dirs):
    """Every thin row touching window `start` (its quotes and trades, plus BTC and Chainlink over [start-60, end+30])."""
    lo, hi = (start - PRE) * 1000, (start + STEP + POST) * 1000
    files = []                                       # per hour: the thin export if one exists, else the full hour files
    for t in range(start - 3600, start + STEP + 3600, 3600):
        d = dt.datetime.fromtimestamp(t, dt.timezone.utc)
        for base in dirs:
            ex = glob.glob(os.path.join(base, "export", f"{d:%Y-%m-%d}", f"{d:%H}.jsonl.gz")) \
                or glob.glob(os.path.join(base, f"{d:%Y-%m-%d}", f"{d:%H}.jsonl.gz"))       # a git checkout: data/<date>/<HH>
            full = sorted(glob.glob(os.path.join(base, f"{d:%Y-%m-%d}", f"{d:%H}_*.jsonl*")))
            files += ex or ([tuple(full)] if full else [])
    rows = []
    for f in files:
        src = thin([(os.path.basename(p)[3:].split(".")[0], p) for p in f]) if isinstance(f, tuple) else read_rows(f)
        for r in src:
            if r[1] in ("q", "t"):
                if r[2] == start:
                    rows.append(r)
            elif r[1] == "w":
                if r[3] == start:
                    rows.append(r)
            elif lo <= r[0] < hi:
                rows.append(r)
    seen, uniq = set(), []
    for r in sorted(rows, key=lambda x: x[0]):
        k = json.dumps(r)
        if k not in seen:
            seen.add(k); uniq.append(r)
    return uniq


def to_csv(rows, path):
    """Wide CSV, one line per event, carrying the latest of every series forward: what the chart showed at that instant."""
    import csv
    state = {"up_bid": None, "up_ask": None, "down_bid": None, "down_ask": None, "coinbase": None, "chainlink": None}
    with open(path, "w", newline="") as f:
        w = csv.writer(f); w.writerow(["ms", "utc", "event", *state, "trade_side", "trade_price", "trade_size", "trade_outcome"])
        for r in rows:
            tr = ["", "", "", ""]
            if r[1] == "q":
                k = "up" if r[3] == "U" else "down"; state[k + "_bid"], state[k + "_ask"] = r[4], r[5]
            elif r[1] == "t":
                tr = [r[4], r[5], r[6], r[3]]
            elif r[1] == "cb":
                state["coinbase"] = r[2]
            elif r[1] == "cl":
                state["chainlink"] = r[2]
            else:
                continue
            utc = dt.datetime.fromtimestamp(r[0] / 1000, dt.timezone.utc).strftime("%H:%M:%S.%f")[:-3]
            w.writerow([r[0], utc, r[1], *("" if v is None else v for v in state.values()), *tr])


def status(root=OUT):
    p = os.path.join(root, "status.json")
    if not os.path.exists(p):
        return [f"no status file at {p}: the recorder has not run here"]
    st = json.load(open(p)); age = time.time() - os.path.getmtime(p)
    lines = [f"status {st['at']} ({age:.0f} s ago), up {st['up_s']} s, disk_full={st['disk_full']}"
             + ("  <- RECORDER NOT RUNNING (status older than 30 s)" if age > 30 else "")]
    for s, v in st["streams"].items():
        a = v["last_age_s"]
        flag = "" if s == "windows" else ("  <- SILENT" if a is None or a > 60 else "")
        lines.append(f"  {s:9s} rows {v['rows']:>10,}  last {('never' if a is None else f'{a:.0f} s ago'):>12}{flag}")
    return lines


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--run", action="store_true"); ap.add_argument("--status", action="store_true")
    ap.add_argument("--compact", action="store_true"); ap.add_argument("--export", action="store_true")
    ap.add_argument("--window", type=int, help="window start (unix s); prints its timeline"); ap.add_argument("--csv")
    ap.add_argument("--dir", action="append", help="data dir(s) to read (default cache/poly5m_ticks)")
    ap.add_argument("--root", default=OUT)
    a = ap.parse_args(argv)
    if a.run:
        asyncio.run(run(log=lambda s: print(f"{dt.datetime.now(dt.timezone.utc):%FT%TZ} {s}", flush=True), root=a.root))
    if a.compact and not a.export:
        print(f"gzipped {len(compact(a.root))} hour files")
    if a.export:
        print(f"exported {len(export(a.root))} hours")
    if a.status:
        print("\n".join(status(a.root)))
    if a.window:
        rows = window_timeline(a.window - a.window % STEP, a.dir or [a.root])
        if a.csv:
            to_csv(rows, a.csv); print(f"{len(rows)} events -> {a.csv}")
        else:
            kinds = {}
            for r in rows:
                kinds[r[1]] = kinds.get(r[1], 0) + 1
            print(f"{slug(a.window - a.window % STEP)}: {len(rows)} events {kinds}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
