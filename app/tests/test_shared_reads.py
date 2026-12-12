"""account.read shares one positions/balance read between callers (2026-12-12: Polymarket 429s slowed the owner's taps)."""
import os, sys, unittest
from unittest import mock
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import account


class SharedReads(unittest.TestCase):
    def setUp(self):
        account._shared.clear()
        self.p = mock.patch.object(account, "SHARED", True); self.p.start()
        self.calls = []
        self.answers = []
        def fake(what, now_ms=None):
            self.calls.append(what)
            return self.answers.pop(0)
        self.r = mock.patch.object(account, "_read", side_effect=fake); self.r.start()
        self.t = [1000.0]
        self.tm = mock.patch.object(account.time, "time", side_effect=lambda: self.t[0]); self.tm.start()

    def tearDown(self):
        mock.patch.stopall(); account._shared.clear()

    def test_reuse_within_ttl_then_fresh(self):
        self.answers = [(200, b"a"), (200, b"b")]
        self.assertEqual(account.read("positions"), (200, b"a"))
        self.t[0] += 0.5
        self.assertEqual(account.read("positions"), (200, b"a"))
        self.assertEqual(len(self.calls), 1)
        self.t[0] += 0.6
        self.assertEqual(account.read("positions"), (200, b"b"))
        self.assertEqual(len(self.calls), 2)

    def test_order_forces_fresh_read(self):
        self.answers = [(200, b"a"), (200, b"b")]
        account.read("positions"); account.forget_reads()
        self.assertEqual(account.read("positions"), (200, b"b"))

    def test_429_stale_only_for_taps_and_never_after_an_order(self):
        self.answers = [(200, b"a"), (429, b"x"), (429, b"x"), (429, b"x")]
        account.read("positions"); self.t[0] += 2
        self.assertEqual(account.read("positions")[0], 429)  # a bot sees the refusal
        self.t[0] += 3
        self.assertEqual(account.read("positions", stale=True), (200, b"a"))  # a tap gets the last good answer
        account.forget_reads(); self.t[0] += 3
        self.assertEqual(account.read("positions", stale=True)[0], 429)  # not after an order

    def test_off_reads_directly(self):
        account.SHARED = False
        self.answers = [(200, b"a"), (200, b"b")]
        account.read("positions"); account.read("positions")
        self.assertEqual(len(self.calls), 2)


if __name__ == "__main__":
    unittest.main()
