"""usstream.py — Polymarket US live best bid / ask over the exchange's market WebSocket. MARKET DATA ONLY.

Why: the US REST book (/v1/markets/<slug>/book and /bbo) sits behind a 30-second Cloudflare cache, so the
window view's odds could be up to 30 s old (measured 2026-11-20). The markets socket pushes them as they change.

    wss://api.polymarket.us/v1/ws/markets   (docs.polymarket.us/api-reference/websocket/markets)
    handshake headers X-PM-Access-Key / X-PM-Timestamp / X-PM-Signature, signed exactly like account.py's
    REST GETs: base64(Ed25519(secret, f"{ts}GET/v1/ws/markets")). The key never leaves account.py's file
    and is never logged.
    -> {"subscribe": {"requestId", "subscriptionType": "SUBSCRIPTION_TYPE_MARKET_DATA_LITE", "marketSlugs": [...]}}
    <- {"marketDataLite": {"marketSlug", "bestBid": {"value"}, "bestAsk": {"value"}, "lastTradePx", ...}}

Standard library only (the server has no websockets module): a small RFC 6455 client over ssl + socket.
It subscribes to the current and next BTC 5m and 15m windows, re-subscribes as windows roll, keeps the latest
{slug, bid, ask, last, ts_ms, recv_ms} per slug in memory, and reconnects with backoff. There is no order,
cancel or account call anywhere in this file.
"""
import base64
import hashlib
import json
import os
import socket
import ssl
import struct
import sys
import threading
import time
import uuid
from datetime import datetime, timezone

import markets

URL_HOST = os.environ.get("POLYUS_WS_HOST", "api.polymarket.us")
URL_PATH = "/v1/ws/markets"
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
OP_CONT, OP_TEXT, OP_BIN, OP_CLOSE, OP_PING, OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA
IVS = (("5m", 300), ("15m", 900))
COINS = markets.COINS  # every market in markets.py (a subscription is read-only; trading stays behind its switches)
FRESH_MS = 3000  # /api/us/live answers only with data younger than this
# 2026-12-02 (health check): with 8 markets subscribed, every window roll adds ~8 subscriptions to the same connection, and
# the exchange answers "max subscriptions per connection reached" within ~10 minutes. From then on the NEW windows (Bitcoin's
# current 5m window included) had no socket price at all until the connection happened to drop, and Auto quietly fell back to
# the slower REST book (probe 10:40Z: BTC 5m /api/us/live 204 on 65 of 65 polls). Fix: when the exchange says the connection
# is full, a fresh connection starts at once and subscribes the current and next windows; the full one keeps serving the
# windows it has for HANDOVER_S, then closes. Both write the same latest-price table, so there is no gap.
FULL_ERR = "max subscriptions"
FULL = "full"
HANDOVER_S = 15
HANDOVER_MIN_GAP = 60  # a connection that is "full" within a minute of the last hand-over keeps running as it is (no storm)


def log(msg):
    sys.stderr.write(f"usstream: {msg}\n")
    sys.stderr.flush()


# ---------- RFC 6455 frames ----------
def encode_frame(opcode, payload=b"", mask_key=None, fin=True):
    """One client frame. Clients must mask (RFC 6455 5.3); mask_key is for tests."""
    if isinstance(payload, str):
        payload = payload.encode()
    mask_key = os.urandom(4) if mask_key is None else mask_key
    n = len(payload)
    head = bytes([(0x80 if fin else 0) | opcode])
    if n < 126:
        head += bytes([0x80 | n])
    elif n < 1 << 16:
        head += bytes([0x80 | 126]) + struct.pack("!H", n)
    else:
        head += bytes([0x80 | 127]) + struct.pack("!Q", n)
    return head + mask_key + bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))


class FrameDecoder:
    """Bytes in, whole frames out: feed() returns [(opcode, fin, payload)]. Masked frames are unmasked."""

    def __init__(self):
        self.buf = b""

    def feed(self, data):
        self.buf += data
        out = []
        while True:
            b = self.buf
            if len(b) < 2:
                return out
            fin, op, masked, n, i = bool(b[0] & 0x80), b[0] & 0x0F, bool(b[1] & 0x80), b[1] & 0x7F, 2
            if n == 126:
                if len(b) < 4:
                    return out
                n, i = struct.unpack("!H", b[2:4])[0], 4
            elif n == 127:
                if len(b) < 10:
                    return out
                n, i = struct.unpack("!Q", b[2:10])[0], 10
            key = b[i:i + 4] if masked else None
            i += 4 if masked else 0
            if len(b) < i + n:
                return out
            p = b[i:i + n]
            if key:
                p = bytes(x ^ key[j % 4] for j, x in enumerate(p))
            out.append((op, fin, p))
            self.buf = b[i + n:]


class MessageAssembler:
    """Frames -> messages: joins continuation frames; control frames pass straight through (they may interleave)."""

    def __init__(self):
        self.op, self.parts = None, []

    def push(self, op, fin, payload):
        if op >= 0x8:
            return op, payload
        if op != OP_CONT:
            self.op, self.parts = op, []
        if self.op is None:  # a continuation with nothing to continue
            return None
        self.parts.append(payload)
        if not fin:
            return None
        msg, op_ = b"".join(self.parts), self.op
        self.op, self.parts = None, []
        return op_, msg


# ---------- messages ----------
def _num(x):
    if isinstance(x, dict):
        x = x.get("value")
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def _iso_ms(s):
    """'2026-11-20T07:47:00.720303062Z' -> epoch ms (nanoseconds trimmed for fromisoformat)."""
    if not isinstance(s, str) or not s:
        return None
    try:
        s = s.replace("Z", "+00:00")
        if "." in s:
            head, rest = s.split(".", 1)
            frac, tz = (rest.split("+", 1) + [""])[:2] if "+" in rest else (rest, "")
            s = f"{head}.{frac[:6]}" + (f"+{tz}" if tz else "")
        d = datetime.fromisoformat(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return int(d.timestamp() * 1000)
    except ValueError:
        return None


def _g(d, *names):
    for k in names:
        if k in d and d[k] is not None:
            return d[k]
    return None


def parse_message(obj, recv_ms):
    """One decoded JSON message -> [update dicts]. Heartbeats, acks and unknown shapes give []."""
    if not isinstance(obj, dict):
        return []
    out = []
    lite = _g(obj, "marketDataLite", "market_data_lite")
    full = _g(obj, "marketData", "market_data")
    for d, kind in ((lite, "lite"), (full, "full")):
        if not isinstance(d, dict):
            continue
        slug = _g(d, "marketSlug", "market_slug")
        if not slug:
            continue
        if kind == "lite":
            bid, ask = _num(_g(d, "bestBid", "best_bid")), _num(_g(d, "bestAsk", "best_ask"))
        else:
            px = lambda rows: [p for p in (_num((r or {}).get("px")) for r in rows or [] if isinstance(r, dict)) if p is not None]
            bids, asks = px(d.get("bids")), px(_g(d, "offers", "asks"))
            bid, ask = (max(bids) if bids else None), (min(asks) if asks else None)
        stats = d.get("stats") if isinstance(d.get("stats"), dict) else {}
        last = _num(_g(d, "lastTradePx", "last_trade_px")) or _num(_g(stats, "lastTradePx", "last_trade_px")) or _num(_g(d, "currentPx", "current_px"))
        ts = _iso_ms(_g(d, "transactTime", "transact_time")) or _iso_ms((_g(d, "lastPriceSample", "last_price_sample") or {}).get("ts") if isinstance(_g(d, "lastPriceSample", "last_price_sample"), dict) else None)
        out.append({"slug": slug, "bid": bid, "ask": ask, "last": last, "ts_ms": ts or recv_ms, "recv_ms": recv_ms})
    return out


def window_slugs(now_s=None):
    """Current and next window slugs for every coin and interval, the same format as api.js usSlug()."""
    now_s = time.time() if now_s is None else now_s
    out = []
    for coin in COINS:
        for iv, sec in IVS:
            if not markets.listed(coin, iv):
                continue
            start = int(now_s // sec) * sec
            for t in (start, start + sec):
                out.append(markets.slug(coin, iv, t))  # each market has its own prefix (cpceth-eth, cpausp-gold, ...)
    return out


# ---------- the relay ----------
class Relay:
    def __init__(self, signer=None, host=URL_HOST):
        self.host, self.signer = host, signer
        self.latest, self.lock = {}, threading.Lock()
        self.raw_logged, self.unknown_logged = 0, 0
        self.stop = threading.Event()
        self.sock = None
        self.full_logged = 0
        self.handovers = 0
        self.last_handover = 0.0

    def get(self, slug, max_age_ms=FRESH_MS, now_ms=None):
        now_ms = int(time.time() * 1000) if now_ms is None else now_ms
        with self.lock:
            v = self.latest.get(slug)
        return dict(v) if v and now_ms - v["recv_ms"] <= max_age_ms else None

    def on_text(self, text, recv_ms=None):
        recv_ms = int(time.time() * 1000) if recv_ms is None else recv_ms
        if self.raw_logged < 5:  # the first messages, so the real field names can be checked in the journal
            self.raw_logged += 1
            log(f"raw {text[:500]}")
        try:
            obj = json.loads(text)
        except ValueError:
            return self._unknown("not JSON")
        if isinstance(obj, dict) and obj.get("error"):
            err = str(obj.get("error"))
            if FULL_ERR in err.lower():  # the exchange's per-connection cap: rate-limit the log, the session hands over
                self.full_logged += 1
                if self.full_logged <= 3 or self.full_logged % 50 == 0:
                    log(f"error from exchange: {err[:200]} (x{self.full_logged}); handing over to a fresh connection")
                return FULL
            return log(f"error from exchange: {err[:200]}")
        ups = parse_message(obj, recv_ms)
        if not ups and not (isinstance(obj, dict) and (set(obj) & {"heartbeat", "requestId", "request_id"})):
            self._unknown(f"shape {sorted(obj)[:6] if isinstance(obj, dict) else type(obj).__name__}")
        with self.lock:
            for u in ups:
                self.latest[u["slug"]] = u
            if len(self.latest) > 64:  # drop windows long gone
                for k in sorted(self.latest, key=lambda k: self.latest[k]["recv_ms"])[:-32]:
                    del self.latest[k]
        return ups

    def _unknown(self, what):
        if self.unknown_logged < 20:
            self.unknown_logged += 1
            log(f"skipped message: {what}")

    # -- network --
    def _headers(self):
        key_id, sign = self.signer()
        ts = str(int(time.time() * 1000))
        return {"X-PM-Access-Key": key_id, "X-PM-Timestamp": ts, "X-PM-Signature": sign(f"{ts}GET{URL_PATH}")}

    def _connect(self):
        raw = socket.create_connection((self.host, 443), timeout=10)
        s = ssl.create_default_context().wrap_socket(raw, server_hostname=self.host)
        key = base64.b64encode(os.urandom(16)).decode()
        hdr = {"Host": self.host, "Upgrade": "websocket", "Connection": "Upgrade", "Sec-WebSocket-Key": key,
               "Sec-WebSocket-Version": "13", "User-Agent": "desk-polychart/1.0", **self._headers()}
        s.sendall((f"GET {URL_PATH} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in hdr.items()) + "\r\n").encode())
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
            raise ConnectionError(f"handshake refused: {lines[0][:80]}")
        h = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:])}
        want = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
        if h.get("sec-websocket-accept") != want:
            raise ConnectionError("bad Sec-WebSocket-Accept")
        return s, rest

    def _send(self, op, payload=b"", sock=None):
        (sock or self.sock).sendall(encode_frame(op, payload))

    def _subscribe(self, slugs, sock=None):
        self._send(OP_TEXT, json.dumps({"subscribe": {"requestId": str(uuid.uuid4()), "subscriptionType": "SUBSCRIPTION_TYPE_MARKET_DATA_LITE",
                                                      "marketSlugs": slugs}}), sock)

    def _session(self, state=None):
        """One connection. Returns "handed" when the exchange said it is full and a successor took over."""
        state = {} if state is None else state
        sock, rest = self._connect()
        self.sock = sock
        log("connected")
        try:
            return self._loop(sock, rest, state)
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def _loop(self, sock, rest, state):
        full_at = None
        dec, asm = FrameDecoder(), MessageAssembler()
        subbed = set()
        last_rx = last_ping = last_roll = 0.0
        sock.settimeout(1.0)
        data = rest
        while not self.stop.is_set():
            now = time.time()
            if full_at is not None and now - full_at >= HANDOVER_S:
                return "handed"
            if full_at is None and now - last_roll >= 5:  # windows roll: subscribe to the new ones (old ones simply go quiet)
                last_roll = now
                new = [s for s in window_slugs(now) if s not in subbed]
                if new:
                    # one subscribe per coin, Bitcoin first: a coin the exchange does not list ("bad slug") must never take
                    # Bitcoin's subscription down with it (2026-12-01, the other coins joined the list)
                    for coin in COINS:
                        mine = [x for x in new if x.startswith(f"{markets.MARKETS[coin]['prefix']}-{coin}-")]
                        if mine:
                            self._subscribe(mine, sock)
                    subbed.update(new)
                    if len(subbed) > 200:
                        subbed = set(window_slugs(now))
            if now - last_ping >= 20:  # our own keep-alive
                last_ping = now
                self._send(OP_PING, b"k", sock)
            if last_rx and now - last_rx > 60:
                raise ConnectionError("no data for 60 s")
            if data:
                last_rx = now
                for op, fin, p in dec.feed(data):
                    m = asm.push(op, fin, p)
                    if not m:
                        continue
                    op_, msg = m
                    if op_ == OP_PING:
                        self._send(OP_PONG, msg, sock)
                    elif op_ == OP_CLOSE:
                        code = struct.unpack("!H", msg[:2])[0] if len(msg) >= 2 else None
                        try:
                            self._send(OP_CLOSE, msg[:2], sock)
                        except OSError:
                            pass
                        raise ConnectionError(f"server closed ({code})")
                    elif op_ == OP_TEXT:
                        if self.on_text(msg.decode("utf-8", "replace")) == FULL and full_at is None and self.handover():
                            full_at = time.time()
                            state["handed"] = True
            try:
                data = sock.recv(65536)
                if not data:
                    raise ConnectionError("socket closed")
            except socket.timeout:
                data = b""
            if not last_rx:
                last_rx = time.time()

    def handover(self, now=None, start=True):
        """Start a successor connection now (it subscribes the current and next windows on connect). False = too soon after
        the last one (then this connection simply carries on, as before the fix)."""
        now = time.time() if now is None else now
        if now - self.last_handover < HANDOVER_MIN_GAP:
            return False
        self.last_handover = now
        self.handovers += 1
        if start:
            threading.Thread(target=self.run, name="usstream", daemon=True).start()
        return True

    def run(self):
        delay = 1.0
        while not self.stop.is_set():
            t0 = time.time()
            r, state = None, {}
            try:
                r = self._session(state)
            except Exception as e:  # never the key: only the error type and its short text
                log(f"disconnected: {type(e).__name__}: {str(e)[:120]}")
            if r == "handed" or state.get("handed"):
                return  # the successor (started by handover) owns the feed now
            delay = 1.0 if time.time() - t0 > 60 else min(delay * 2, 30.0)
            self.stop.wait(delay)


def account_signer():
    """(key_id, sign(msg) -> base64) from account.py's key file, read fresh on each connect."""
    import account
    key_id, seed = account._load()
    return key_id, lambda msg: base64.b64encode(account.sign(seed, msg.encode())).decode()


def start(signer=account_signer):
    r = Relay(signer)
    threading.Thread(target=r.run, name="usstream", daemon=True).start()
    return r


if __name__ == "__main__":  # a manual check on the server: python3 usstream.py  (prints bid/ask, never the key)
    rl = start()
    try:
        while True:
            time.sleep(2)
            for s in window_slugs()[:1] + window_slugs()[2:3]:
                print(s, rl.get(s, 10_000))
    except KeyboardInterrupt:
        pass
