"""pbstream.py — the BTC reference price from Polymarket's PolyBolt socket, relayed to the window view. MARKET DATA ONLY.

Why (the owner, 2026-12-04 10:39Z: "i dont see the chart"): Polymarket retired the public RTDS price topics on 2026-11-30. The page's
Chainlink socket (wss://ws-live-data.polymarket.com) now answers "Price topics moved to PolyBolt" and nothing else. PolyBolt
(docs.polymarket.com/api-reference/live-data/overview) needs CLOB API credentials, and Chainlink prices also need the user's
Chainlink Data Streams "Username" as chainlink_api_key. A web page can't hold those, so this server holds them and the page
polls GET /api/refprice.

    wss://ws-live-v2.polymarket.com/ws
      -> {"op":"auth","rid":"a1","auth":{"apiKey","secret","passphrase"},"chainlink_api_key":"..."}   (key only when saved)
      <- {"op":"authed","rid":"a1"}
      -> {"op":"subscribe","rid":"s1","subscriptions":[{"channel":"price.crypto","filter":{"symbol":"btcusd","provider":"chainlink"}}]}
      <- {"op":"subscribed",...}, then a snapshot {"v":1,"channel":"price.crypto","seq":1,"snapshot":true,"payload":{"symbol",
         "source","data":[{"timestamp","value","full_accuracy_value"},...]}} and updates {"payload":{"symbol","value",
         "full_accuracy_value","timestamp","source"}}

Credentials: ~/.polybot/polybolt.json (mode 600) {"clob": {"apiKey","secret","passphrase"}, "chainlink_api_key": "..."}. No file or
no "clob" = the relay stays off. Without chainlink_api_key it asks for Pyth (no key needed) so the chart still has a Polymarket
reference price; the page says which source it is drawing. Nothing here logs or returns a credential. Standard library only.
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

from usstream import GUID, OP_CLOSE, OP_PING, OP_PONG, OP_TEXT, FrameDecoder, MessageAssembler, encode_frame

HOST = os.environ.get("POLYBOLT_HOST", "ws-live-v2.polymarket.com")
PATH = "/ws"
CFG = os.path.expanduser(os.environ.get("POLYBOLT_FILE", "~/.polybot/polybolt.json"))
KEEP_MS = 20 * 60 * 1000


def log(msg):
    import sys
    sys.stderr.write(f"pbstream: {msg}\n")
    sys.stderr.flush()


def load_cfg(path=None):
    try:
        with open(path or CFG) as f:
            j = json.load(f)
        return j if isinstance(j, dict) else {}
    except (OSError, ValueError):
        return {}


def save_chainlink_key(key, path=None):
    """Merge the Chainlink Data Streams username into the credentials file (mode 600). Raises ValueError on a bad key."""
    key = (key or "").strip()
    if not (8 <= len(key) <= 200) or any(c.isspace() for c in key):
        raise ValueError("that does not look like a Chainlink key (no spaces, 8-200 characters)")
    path = path or CFG
    cfg = load_cfg(path)
    cfg["chainlink_api_key"] = key
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(cfg, f)
    os.replace(tmp, path)


def auth_frame(cfg):
    c = cfg.get("clob") or {}
    if not all(isinstance(c.get(k), str) and c.get(k) for k in ("apiKey", "secret", "passphrase")):
        return None
    fr = {"op": "auth", "rid": "a1", "auth": {"apiKey": c["apiKey"], "secret": c["secret"], "passphrase": c["passphrase"]}}
    if cfg.get("chainlink_api_key"):
        fr["chainlink_api_key"] = cfg["chainlink_api_key"]
    return fr


def sub_frame(provider, symbol="btcusd"):
    return {"op": "subscribe", "rid": "s1", "subscriptions": [{"channel": "price.crypto", "filter": {"symbol": symbol, "provider": provider}}]}


def parse(text):
    """One PolyBolt message -> ("ack", dict) | ("ticks", source, [(ts_ms, price), ...]) | None."""
    try:
        m = json.loads(text)
    except ValueError:
        return None
    if not isinstance(m, dict):
        return None
    if "op" in m:
        return ("ack", m)
    if m.get("channel") != "price.crypto":
        return None
    p = m.get("payload") or {}
    src = p.get("source")
    pts = p.get("data") if isinstance(p.get("data"), list) else [p]
    out = []
    for x in pts:
        try:
            px = float(x.get("full_accuracy_value") or x.get("value"))
            ts = int(x.get("timestamp"))
        except (TypeError, ValueError, AttributeError):
            continue
        if px > 0:
            out.append((ts if ts > 1e11 else ts * 1000, px))
    out.sort()
    return ("ticks", src, out) if out else None


class Feed:
    def __init__(self, symbol="btcusd", host=HOST, cfg_path=None):
        self.symbol, self.host, self.cfg_path = symbol, host, cfg_path
        self.ticks = deque()  # (ts_ms, price), oldest first
        self.source = None  # "chainlink" / "pyth" as the payloads name it
        self.state = "off"  # off (no credentials) | connecting | open | error: <code>
        self.recv_ms = 0
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.reload = threading.Event()  # a new key was saved: reconnect with it
        self.sock = None

    def push(self, src, ticks, recv_ms):
        with self.lock:
            if src and src != self.source:
                self.ticks.clear()  # never mix two sources in one line
                self.source = src
            for t in ticks:
                if not self.ticks or t[0] > self.ticks[-1][0]:
                    self.ticks.append(t)
            self.recv_ms = recv_ms
            while self.ticks and self.ticks[0][0] < recv_ms - KEEP_MS:
                self.ticks.popleft()

    def since(self, ms, max_quiet_ms=10000, now_ms=None):
        """{"source","state","ticks"} with the ticks after ms, or None when the relay is off or quiet."""
        now_ms = int(time.time() * 1000) if now_ms is None else now_ms
        with self.lock:
            if not self.ticks or now_ms - self.recv_ms > max_quiet_ms:
                return None
            return {"source": self.source, "state": self.state, "ticks": [[t, p] for t, p in self.ticks if t > ms]}

    def status(self):
        cfg = load_cfg(self.cfg_path)
        return {"state": self.state, "source": self.source, "login": bool(auth_frame(cfg)), "chainlink_key": bool(cfg.get("chainlink_api_key")),
                "last_ms": self.recv_ms or None}

    def _connect(self):
        raw = socket.create_connection((self.host, 443), timeout=10)
        s = ssl.create_default_context().wrap_socket(raw, server_hostname=self.host)
        key = base64.b64encode(os.urandom(16)).decode()
        s.sendall((f"GET {PATH} HTTP/1.1\r\nHost: {self.host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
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

    def on_ack(self, m, send):
        op, code = m.get("op"), m.get("code")
        if op == "authed":
            cfg = load_cfg(self.cfg_path)
            send(sub_frame("chainlink" if cfg.get("chainlink_api_key") else "pyth", self.symbol))
        elif op == "subscribed":
            self.state = "open"
        elif op == "error":
            self.state = f"error: {code}"
            log(f"error {code} status {m.get('status')}")
            if code == "chainlink_key_required":  # key missing or refused: Pyth keeps the chart going
                send(sub_frame("pyth", self.symbol))
            elif code in ("auth_invalid", "auth_attempts"):
                raise ConnectionError(f"login refused ({code})")

    def _session(self, frame):
        self.sock, data = self._connect()
        send = lambda obj: self.sock.sendall(encode_frame(OP_TEXT, json.dumps(obj), mask_key=os.urandom(4)))
        send(frame)
        self.state = "connecting"
        log("connected")
        dec, asm = FrameDecoder(), MessageAssembler()
        self.sock.settimeout(1.0)
        last_rx = time.time()
        while not self.stop.is_set() and not self.reload.is_set():
            if data:
                last_rx = time.time()
                for op, fin, p in dec.feed(data):
                    m = asm.push(op, fin, p)
                    if not m:
                        continue
                    op_, msg = m
                    if op_ == OP_PING:
                        self.sock.sendall(encode_frame(OP_PONG, msg, mask_key=os.urandom(4)))
                    elif op_ == OP_CLOSE:
                        raise ConnectionError(f"server closed {int.from_bytes(msg[:2], 'big') if len(msg) >= 2 else ''}")
                    elif op_ == OP_TEXT:
                        r = parse(msg.decode("utf-8", "replace"))
                        if r and r[0] == "ack":
                            self.on_ack(r[1], send)
                        elif r:
                            self.push(r[1], r[2], int(time.time() * 1000))
            if time.time() - last_rx > 60:  # server pings every 25 s, prices ~1/s: a minute of nothing is a dead socket
                raise ConnectionError("no data for 60 s")
            try:
                data = self.sock.recv(65536)
                if not data:
                    raise ConnectionError("socket closed")
            except socket.timeout:
                data = b""

    def run(self):
        delay = 1.0
        while not self.stop.is_set():
            self.reload.clear()
            frame = auth_frame(load_cfg(self.cfg_path))
            if not frame:
                self.state = "off"
                self.reload.wait(30)
                continue
            t0 = time.time()
            try:
                self._session(frame)
            except Exception as e:
                log(f"disconnected: {type(e).__name__}: {str(e)[:120]}")
            finally:
                try:
                    self.sock and self.sock.close()
                except OSError:
                    pass
            if self.reload.is_set():
                delay = 1.0
                continue
            delay = 1.0 if time.time() - t0 > 60 else min(delay * 2, 60.0)
            self.stop.wait(delay)


def start(symbol="btcusd"):
    f = Feed(symbol)
    threading.Thread(target=f.run, name="pbstream", daemon=True).start()
    return f
