"""httppool.py — kept-alive HTTPS connections for Polymarket US reads (order-path speed, 2026-12-08). Standard library only.

Why: every read used urllib.request.urlopen, which opens a new TCP + TLS connection each time. Measured on the server
(job 20261208-2350-latency-profile): a gateway read on a new connection 65 ms median, on a kept one 50 ms; a kept connection
still answered after 60 s idle. An Auto buy makes one or two reads before its order (the book, the positions), so this
takes ~15 ms off each.

GET only. The order POST keeps its own fresh connection (trade._post): a request on a kept connection that the far end has
just closed fails, and for an order that failure would leave its status unknown. A GET that fails that way on a reused
connection is simply sent once more on a new one.

    status, body = httppool.get("https://gateway.polymarket.us/v1/...", headers={...}, timeout=8)
"""
import http.client
import ssl
import threading
import time
import urllib.parse

IDLE_MAX = 50.0  # a connection idle longer than this is closed instead of reused
PER_HOST = 4  # idle connections kept per host (several threads read at once: Auto, S2, the page)
_CTX = ssl.create_default_context()
_lock = threading.Lock()
_idle = {}  # host -> [(conn, last_used)]
stats = {"new": 0, "reused": 0, "retried": 0}
RETRY = (http.client.RemoteDisconnected, http.client.BadStatusLine, ConnectionResetError, BrokenPipeError, ConnectionAbortedError)


def _take(host):
    now = time.monotonic()
    with _lock:
        lst = _idle.get(host) or []
        while lst:
            conn, last = lst.pop()
            if now - last <= IDLE_MAX:
                return conn, True
            conn.close()
    return None, False


def _give(host, conn):
    with _lock:
        lst = _idle.setdefault(host, [])
        if len(lst) < PER_HOST:
            lst.append((conn, time.monotonic()))
            return
    conn.close()


def _new(host, timeout, scheme="https"):
    stats["new"] += 1
    if scheme == "http":  # a test server on this machine (POLYUS_API=http://127.0.0.1:...); live reads are https
        return http.client.HTTPConnection(host, timeout=timeout)
    return http.client.HTTPSConnection(host, timeout=timeout, context=_CTX)


def get(url, headers=None, timeout=8):
    """(status, body bytes). Raises OSError / http.client errors like urlopen would for a network failure."""
    u = urllib.parse.urlsplit(url)
    if u.scheme != "https" and not (u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost", "::1")):
        raise ValueError("https only (plain http only to this machine, for a local test server)")
    host, path = u.netloc, (u.path or "/") + (f"?{u.query}" if u.query else "")
    key = host if u.scheme == "https" else "http://" + host
    conn, reused = _take(key)
    if conn is None:
        conn = _new(host, timeout, u.scheme)
    else:
        stats["reused"] += 1
        conn.timeout = timeout
        if conn.sock is not None:
            conn.sock.settimeout(timeout)
    for attempt in (0, 1):
        try:
            conn.request("GET", path, headers=headers or {})
            r = conn.getresponse()
            body = r.read()
            if r.will_close:
                conn.close()
            else:
                _give(key, conn)
            return r.status, body
        except RETRY:
            conn.close()
            if attempt or not reused:
                raise
            stats["retried"] += 1
            conn, reused = _new(host, timeout, u.scheme), False
        except Exception:
            conn.close()
            raise


def clear():
    """Close every idle connection (tests)."""
    with _lock:
        for lst in _idle.values():
            for conn, _ in lst:
                conn.close()
        _idle.clear()
