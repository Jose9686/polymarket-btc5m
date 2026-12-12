"""Live prices for the paper-only shadow copy (POLYUS_SHADOW=1), read from the real server on this box.

The exchange caps markets-socket subscriptions per connection and the real trader's socket must not be
disturbed, so the shadow opens NO socket of its own: it asks the real server's /api/us/live for each slug.
Same interface as usstream.Relay.get. Prices only; nothing here can send an order.
"""
import json
import os
import threading
import time
import urllib.parse
import urllib.request

SRC = os.environ.get("POLYUS_SHADOW_SRC") or "http://127.0.0.1:8080"
CACHE_MS = 100
FRESH_MS = 3000


class Relay:
    def __init__(self, src=SRC, fetch=None):
        self.src, self.fetch = src.rstrip("/"), fetch or self._http
        self.cache, self.lock = {}, threading.Lock()

    def _http(self, slug):
        url = f"{self.src}/api/us/live?slug={urllib.parse.quote(slug)}"
        with urllib.request.urlopen(url, timeout=1.0) as r:
            return json.loads(r.read()) if r.status == 200 else None

    def get(self, slug, max_age_ms=FRESH_MS, now_ms=None):
        now_ms = int(time.time() * 1000) if now_ms is None else now_ms
        with self.lock:
            c = self.cache.get(slug)
        if not c or now_ms - c[0] > CACHE_MS:
            try:
                v = self.fetch(slug)
            except Exception:
                v = None
            c = (now_ms, v if isinstance(v, dict) and "recv_ms" in v else None)
            with self.lock:
                self.cache[slug] = c
                if len(self.cache) > 64:
                    for k in sorted(self.cache, key=lambda k: self.cache[k][0])[:32]:
                        self.cache.pop(k, None)
        v = c[1]
        return dict(v) if v and now_ms - v["recv_ms"] <= max_age_ms else None


def start():
    return Relay()
