"""cbstream.py — every Coinbase BTC-USD trade, live, for the server's Auto (mgauto.py). MARKET DATA ONLY.

Why (the owner, 2026-11-21: "i need analysis to be faster and more precise"): mgauto asked Coinbase's REST ticker once a
second, so its price was up to ~1.3 s old (one loop plus the request), and the app-basis (the target minus Coinbase's
average over the minute before the start) was an average of ~60 samples taken a second apart. The public Coinbase
feed pushes every trade within ~0.1 s; the browser page already uses it (js/btcview.js openCoinbase).

    wss://ws-feed.exchange.coinbase.com   -> {"type": "subscribe", "product_ids": ["BTC-USD"], "channels": ["ticker", "heartbeat"]}
                                          <- {"type": "ticker", "price": "...", "time": "2026-11-21T12:00:00.123456Z", ...}

No key, no account, no order anywhere. Standard library only: the RFC 6455 frame code is usstream.py's.
"""
import base64
import hashlib
import json
import os
import socket
import ssl
import threading
import time
from collections import deque

from usstream import GUID, OP_CLOSE, OP_PING, OP_PONG, OP_TEXT, FrameDecoder, MessageAssembler, _iso_ms, encode_frame

HOST = os.environ.get("COINBASE_WS_HOST", "ws-feed.exchange.coinbase.com")
KEEP_MS = 200_000  # the last ~3 minutes: the minute before the start plus a full window of drift


def log(msg):
    import sys
    sys.stderr.write(f"cbstream: {msg}\n")
    sys.stderr.flush()


def parse(text, recv_ms):
    """(ts_ms, price) from one feed message, or None. ts is the exchange's trade time, else when we received it."""
    try:
        m = json.loads(text)
    except ValueError:
        return None
    if not isinstance(m, dict) or m.get("type") != "ticker":
        return None
    try:
        px = float(m.get("price"))
    except (TypeError, ValueError):
        return None
    if not px > 0:
        return None
    ts = _iso_ms(m.get("time")) if m.get("time") else None
    return (ts if isinstance(ts, int) and abs(ts - recv_ms) < 60_000 else recv_ms, px)


class Feed:
    def __init__(self, product="BTC-USD", host=HOST):
        self.product, self.host = product, host
        self.ticks = deque()  # (ts_ms, price), oldest first
        self.recv_ms = 0  # when the last trade arrived, by our clock
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.sock = None

    def push(self, tick, recv_ms):
        with self.lock:
            if self.ticks and tick[0] < self.ticks[-1][0]:
                tick = (self.ticks[-1][0], tick[1])  # never out of order (the averages assume it)
            self.ticks.append(tick)
            self.recv_ms = recv_ms
            cut = recv_ms - KEEP_MS
            while self.ticks and self.ticks[0][0] < cut:
                self.ticks.popleft()

    def snapshot(self, max_quiet_ms=5000, now_ms=None):
        """The kept trades as a list, or None when the feed has said nothing for max_quiet_ms (the caller falls back)."""
        now_ms = int(time.time() * 1000) if now_ms is None else now_ms
        with self.lock:
            if not self.ticks or now_ms - self.recv_ms > max_quiet_ms:
                return None
            return list(self.ticks)

    def on_text(self, text, recv_ms=None):
        recv_ms = int(time.time() * 1000) if recv_ms is None else recv_ms
        t = parse(text, recv_ms)
        if t:
            self.push(t, recv_ms)

    def _connect(self):
        raw = socket.create_connection((self.host, 443), timeout=10)
        s = ssl.create_default_context().wrap_socket(raw, server_hostname=self.host)
        key = base64.b64encode(os.urandom(16)).decode()
        s.sendall((f"GET / HTTP/1.1\r\nHost: {self.host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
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
            raise ConnectionError(f"handshake refused: {lines[0][:80]}")
        h = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:])}
        if h.get("sec-websocket-accept") != base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode():
            raise ConnectionError("bad Sec-WebSocket-Accept")
        return s, rest

    def _session(self):
        self.sock, data = self._connect()
        self.sock.sendall(encode_frame(OP_TEXT, json.dumps({"type": "subscribe", "product_ids": [self.product], "channels": ["ticker", "heartbeat"]})))
        log("connected")
        dec, asm = FrameDecoder(), MessageAssembler()
        self.sock.settimeout(1.0)
        last_rx = time.time()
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
                        self.on_text(msg.decode("utf-8", "replace"))
            if time.time() - last_rx > 8:  # heartbeats come every second: 8 s of silence is a dead socket
                raise ConnectionError("no data for 8 s")
            try:
                data = self.sock.recv(65536)
                if not data:
                    raise ConnectionError("socket closed")
            except socket.timeout:
                data = b""

    def run(self):
        delay = 1.0
        while not self.stop.is_set():
            t0 = time.time()
            try:
                self._session()
            except Exception as e:
                log(f"disconnected: {type(e).__name__}: {str(e)[:120]}")
            finally:
                try:
                    self.sock and self.sock.close()
                except OSError:
                    pass
            delay = 1.0 if time.time() - t0 > 60 else min(delay * 2, 30.0)
            self.stop.wait(delay)


def start(product="BTC-USD"):
    f = Feed(product)
    threading.Thread(target=f.run, name="cbstream", daemon=True).start()
    return f


if __name__ == "__main__":  # manual check: python3 cbstream.py  (prints trades per second and the last price)
    fd = start()
    while True:
        time.sleep(2)
        s = fd.snapshot() or []
        print(len(s), "trades kept; last", s[-1] if s else None)
