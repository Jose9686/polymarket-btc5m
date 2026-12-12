"""The paper-only shadow copy (POLYUS_SHADOW=1): it can never send an order, forces Paper on, and its account is a paper bankroll."""
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import account, journal, shadowrelay, trade  # noqa: E402


class Shadow(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.ps = [mock.patch.object(trade, "SETTINGS_FILE", os.path.join(self.d, "t.json")),
                   mock.patch.object(journal, "FILE", os.path.join(self.d, "j.jsonl")),
                   mock.patch.object(trade, "ORDER_LOG", os.path.join(self.d, "o.jsonl")),
                   mock.patch.object(account, "SHADOW", True), mock.patch.object(account, "SHADOW_BANK", 500.0)]
        for p in self.ps:
            p.start()
        self.book = journal.BOOK

    def tearDown(self):
        for p in self.ps:
            p.stop()
        journal.BOOK = self.book

    def test_off_by_default(self):
        for p in self.ps[3:]:
            p.stop()
        try:
            self.assertFalse(account.SHADOW)  # nothing set in the test environment: the live server is unchanged
        finally:
            for p in self.ps[3:]:
                p.start()

    def test_post_never_reaches_the_exchange(self):
        with mock.patch.object(account, "_load", side_effect=AssertionError("key read")), \
                mock.patch("urllib.request.urlopen", side_effect=AssertionError("network")):
            st, body = trade._post("/v1/orders", {"x": 1})
        self.assertEqual(st, 403)
        self.assertIn("shadow", body["error"])

    def test_settings_force_paper_and_real_switches_off(self):
        with open(trade.SETTINGS_FILE, "w") as f:
            json.dump({"live": True, "mg_paper": False, "mg_auto": True, "s2_live": True, "l99_real": True, "ca_live": True,
                       "one_tap": True, "l99_paper": True, "ca_paper": True}, f)
        s = trade.settings()
        self.assertTrue(s["mg_auto"])
        self.assertTrue(s["mg_paper"])
        for k in ("live", "s2_live", "l99_real", "ca_live", "one_tap", "l99_paper", "ca_paper"):
            self.assertFalse(s[k], k)
        self.assertEqual(journal.BOOK, "paper")
        trade.save_settings({"mg_paper": False, "live": True})
        self.assertEqual(journal.BOOK, "paper")
        self.assertFalse(trade.settings()["live"])

    def test_a_tap_is_refused(self):
        with mock.patch.object(trade, "_post", side_effect=AssertionError("sent")):
            with self.assertRaises(trade.Refused) as c:
                trade.place({"slug": "cpc-btc-updown-5m-2026-12-08-2200z", "side": "Up", "action": "BUY", "usd": 5, "id": "t1"})
        self.assertNotIn("sent", str(c.exception))

    def test_balance_is_the_paper_bankroll(self):
        bets = [{"book": "paper", "pnl": 12.5}, {"book": "paper", "pnl": -30.0}, {"book": "real", "pnl": 999.0},
                {"book": "paper", "pnl": None, "buy_usd": 20.0, "sell_usd": 5.0, "fee": 0.4}]
        with mock.patch.object(journal, "bets", return_value=bets), mock.patch.object(account, "_load", side_effect=AssertionError("key read")):
            st, body = account.read("balance")
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(body)["balances"][0]["currentBalance"], 467.1)  # 500 + 12.5 - 30 - (20 - 5 + 0.4)
            st, body = account.read("positions")
        self.assertEqual(json.loads(body), {"positions": {}})


class Relay(unittest.TestCase):
    def test_reads_the_live_servers_price_and_caches_it(self):
        now = int(time.time() * 1000)
        calls = []

        def fetch(slug):
            calls.append(slug)
            return {"slug": slug, "bid": 0.61, "ask": 0.62, "recv_ms": now - 200}
        r = shadowrelay.Relay(fetch=fetch)
        self.assertEqual(r.get("s", now_ms=now)["ask"], 0.62)
        r.get("s", now_ms=now + 50)
        self.assertEqual(len(calls), 1)
        r.get("s", now_ms=now + 200)
        self.assertEqual(len(calls), 2)

    def test_stale_or_missing_is_none(self):
        now = int(time.time() * 1000)
        self.assertIsNone(shadowrelay.Relay(fetch=lambda s: {"recv_ms": now - 5000}).get("s", now_ms=now))
        self.assertIsNone(shadowrelay.Relay(fetch=lambda s: None).get("s", now_ms=now))

        def boom(s):
            raise OSError("down")
        self.assertIsNone(shadowrelay.Relay(fetch=boom).get("s", now_ms=now))


if __name__ == "__main__":
    unittest.main()
