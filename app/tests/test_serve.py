"""serve.py's /api/us/live: 204 with no relay or nothing fresh, 200 + no-store with fresh data. Local only, no upstream calls.
python3 -m unittest tests.test_serve   (from app)"""
import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import serve  # noqa: E402
import usstream  # noqa: E402

SLUG = "cpc-btc-updown-5m-2026-11-20-0745z"


class Live(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        serve.Handler.quiet = True
        cls.srv = serve.Server(("127.0.0.1", 0), serve.Handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        serve.Handler.usrelay = None

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=5) as r:
            return r.status, r.headers, r.read()

    def test_204_without_relay(self):
        serve.Handler.usrelay = None
        st, h, body = self.get(f"/api/us/live?slug={SLUG}")
        self.assertEqual((st, body), (204, b""))
        self.assertEqual(h["Cache-Control"], "no-store")

    def test_200_fresh_204_stale_and_bad_slug(self):
        r = usstream.Relay(signer=None)
        r.raw_logged = 99
        serve.Handler.usrelay = r
        r.on_text(json.dumps({"marketDataLite": {"marketSlug": SLUG, "bestBid": {"value": "0.7"}, "bestAsk": {"value": "0.72"}}}))
        st, h, body = self.get(f"/api/us/live?slug={SLUG}")
        self.assertEqual(st, 200)
        self.assertEqual(h["Cache-Control"], "no-store")
        j = json.loads(body)
        self.assertEqual((j["slug"], j["bid"], j["ask"]), (SLUG, 0.7, 0.72))
        r.latest[SLUG]["recv_ms"] -= 3500  # now older than 3 s
        self.assertEqual(self.get(f"/api/us/live?slug={SLUG}")[0], 204)
        self.assertEqual(self.get("/api/us/live?slug=../../etc")[0], 204)
        self.assertEqual(self.get("/api/us/live")[0], 204)


if __name__ == "__main__":
    unittest.main()
