"""cbstream.py (every Coinbase trade for the server's Auto) and mgauto's use of it. Offline."""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cbstream  # noqa: E402
import mgauto  # noqa: E402


class Parse(unittest.TestCase):
    def test_ticker(self):
        m = json.dumps({"type": "ticker", "price": "58272.48", "time": "2026-11-21T12:00:00.123456Z"})
        ts, px = cbstream.parse(m, 1795262400500)
        self.assertEqual((ts, px), (1795262400123, 58272.48))

    def test_ignores_others(self):
        for m in ('{"type":"heartbeat"}', '{"type":"subscriptions"}', 'not json', '{"type":"ticker","price":"x"}', '[1]'):
            self.assertIsNone(cbstream.parse(m, 1))

    def test_bad_clock_uses_receipt(self):
        m = json.dumps({"type": "ticker", "price": "1", "time": "2020-01-01T00:00:00Z"})
        self.assertEqual(cbstream.parse(m, 1795262400500)[0], 1795262400500)


class FeedBuffer(unittest.TestCase):
    def test_keeps_three_minutes_in_order(self):
        f = cbstream.Feed()
        f.push((1000, 1.0), 1000)
        f.push((900, 2.0), 1001)  # out of order: clamped forward
        f.push((1000 + cbstream.KEEP_MS + 5, 3.0), 1000 + cbstream.KEEP_MS + 5)
        s = f.snapshot(now_ms=1000 + cbstream.KEEP_MS + 5)
        self.assertEqual([p for _, p in s], [3.0])
        self.assertEqual(sorted(s), s)

    def test_quiet_feed_is_none(self):
        f = cbstream.Feed()
        f.push((1000, 1.0), 1000)
        self.assertIsNotNone(f.snapshot(now_ms=5999))
        self.assertIsNone(f.snapshot(now_ms=6001))


class AutoUsesStream(unittest.TestCase):
    def setUp(self):
        self.saved = mgauto._get
        self.gets = []
        mgauto._get = lambda url, timeout=5: (self.gets.append(url), (_ for _ in ()).throw(OSError("offline")))[1]

    def tearDown(self):
        mgauto._get = self.saved

    def test_stream_first_rest_only_when_quiet(self):
        now = [1795000030.0]
        f = cbstream.Feed()
        for i in range(50):
            f.push((int(now[0] * 1000) - 5000 + i * 100, 58000.0 + i), int(now[0] * 1000) - 5000 + i * 100)
        a = mgauto.Auto(clock=lambda: now[0], cb=f)
        a.feed()
        self.assertEqual((a.src, len(a.ticks), a.ticks[-1][1]), ("stream", 50, 58049.0))
        self.assertFalse([u for u in self.gets if "ticker" in u])
        now[0] += 10  # the stream has been quiet for 10 s: one REST ticker call, then at most one a second
        a.feed(); a.feed()
        self.assertEqual(a.src, "rest")
        self.assertEqual(len([u for u in self.gets if "ticker" in u]), 1)


if __name__ == "__main__":
    unittest.main()
