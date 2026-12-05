"""alerts.py on a fake clock, fake prices and a fake ntfy: python3 -m unittest app/tests/test_alerts.py"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import alerts  # noqa: E402
import predlog  # noqa: E402

T0 = 1795091400  # 2026-11-19 12:30 UTC, a 15-minute boundary


class FakePL:
    """Coinbase samples (the test feeds 63,100 before T0 and 63,200 after); sigma 10 bps per 5 minutes."""
    def __init__(self):
        self.cb, self.sig = [], 10.0

    def feed(self, t, p=63100.0):
        self.cb.append((t, p))

    _avg = predlog.PredLog._avg


class Venues:
    def __init__(self):
        self.us = {}      # (iv, start) -> dict(bid, ask, target, settle)
        self.kalshi = {}  # start -> dict
        self.calls = []

    def __call__(self, url):
        self.calls.append(url)
        if "gateway.polymarket.us" in url:
            for (iv, st), m in self.us.items():
                if url.endswith(alerts.us_slug("btc", st, iv)):
                    return {"market": {"status": "open", "bestBidQuote": {"px": {"value": str(m["bid"])}}, "bestAskQuote": {"px": {"value": str(m["ask"])}},
                                       "assetPriceTerms": {"priceToBeat": {"value": str(m["target"])}, "settlementPrice": m.get("settle")}}}
            return None
        if "kalshi" in url:
            settled = "status=settled" in url
            return {"markets": [dict(m, open_time=predlog.iso(st)) for st, m in self.kalshi.items() if settled == ("result" in m)]}
        raise AssertionError(url)


class Push:
    def __init__(self):
        self.sent = []

    def __call__(self, url, body, headers):
        self.sent.append((url, headers["Title"], body))
        return 200


class AlertTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pl, self.v, self.push = FakePL(), Venues(), Push()
        for t in range(T0 - 120, T0 + 900, 2):
            self.pl.feed(t, 63100.0 if t < T0 else 63200.0)
        self.a = alerts.Alerts(self.tmp.name, self.pl, fetch=self.v, post=self.push)

    def tearDown(self):
        self.tmp.cleanup()

    def test_pure_math(self):
        self.assertEqual(set(alerts.edges(0.6, 0.50, 0.52)), {"Up", "Down"})
        self.assertAlmostEqual(alerts.edges(0.6, 0.50, 0.52)["Up"][0], 8.0)
        self.assertAlmostEqual(alerts.edges(0.6, 0.50, 0.52)["Down"][0], -10.0)
        self.assertNotIn("Up", alerts.edges(0.999, 0.97, 0.99))  # a 99c side is a tail
        g = {x["up_on"]: x for x in alerts.gaps(0.40, 0.42, 0.50, 0.52)}
        self.assertAlmostEqual(g["kalshi"]["cost"], 0.92)  # Kalshi Up 42 + US Down 50
        self.assertAlmostEqual(g["kalshi"]["profit"], round(1 - 0.92 - 0.07 * 0.42 * 0.58 - 0.06 * 0.25, 4))
        self.assertLess(g["us"]["profit"], 0)  # US Up 52 + Kalshi No 60
        self.assertAlmostEqual(alerts.score_edge({"side": "Up", "px": 0.5}, "Up")["pnl_per_1"], 1 - 0.03)
        self.assertEqual(alerts.score_edge({"side": "Up", "px": 0.5}, "Down")["pnl_per_1"], -1.0)
        pair = {"up_on": "kalshi", "down_on": "us", "cost": 0.92, "fees": 0.03}
        self.assertAlmostEqual(alerts.score_gap(pair, "Down", "Down")["pnl_pair"], 0.05)
        self.assertAlmostEqual(alerts.score_gap(pair, "Down", "Up")["pnl_pair"], 1.05)  # venues disagree: both legs win
        self.assertTrue(alerts.us_slug("btc", T0, "15m").endswith("2026-11-19-1230z"))

    def test_edge_needs_two_checks_pushes_once_and_scores(self):
        # Coinbase is $100 above where it stood the minute before the open, 2.5 minutes in: the model says Up ~ 1, the app asks 60c
        st = T0
        self.v.us[("5m", st)] = {"bid": 0.58, "ask": 0.60, "target": 63000.0}
        self.a.check(st + 150)
        self.assertEqual(self.push.sent, [])  # one check is not enough
        self.a.check(st + 153)
        self.assertEqual(len(self.push.sent), 1)
        self.assertIn("BUY UP", self.push.sent[0][1])
        self.a.check(st + 156)
        self.assertEqual(len(self.push.sent), 1)  # once per window per side
        self.assertEqual(len(self.a.pending), 1)
        # settles Up on the app's own numbers
        self.v.us[("5m", st)]["settle"] = "63110.5"
        self.a.settle(st + 400)
        rows = self.a.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["winner"], "Up")
        self.assertTrue(rows[0]["won"])
        self.assertAlmostEqual(rows[0]["pnl_per_1"], round(0.4 / 0.6 - 0.06 * 0.4, 4))
        s = self.a.summary(now=st + 400)
        self.assertEqual(s["edge_5m"]["n"], 1)
        self.assertTrue(s["subscribe"].endswith(self.a.topic))

    def test_no_edge_without_basis_or_late(self):
        st = T0 + 300
        self.v.us[("5m", st)] = {"bid": 0.58, "ask": 0.60, "target": 63000.0}
        self.a.check(st + 290)
        self.a.check(st + 293)
        self.assertEqual(self.push.sent, [])  # under 20 s left
        self.pl.cb = []
        self.a.check(st + 100)
        self.a.check(st + 103)
        self.assertEqual(self.push.sent, [])  # no live price

    def test_gap_only_with_same_strike_and_after_fees(self):
        st = T0
        self.v.us[("15m", st)] = {"bid": 0.50, "ask": 0.52, "target": 63100.0}  # model ~ 50/50, no edge
        self.v.kalshi[st] = {"floor_strike": 63100.5, "yes_bid_dollars": "0.40", "yes_ask_dollars": "0.42"}
        self.a.save_settings({"edge_on": False})
        self.a.check(st + 200)
        self.assertEqual(self.push.sent, [])  # strikes 50c apart: not a locked pair
        self.v.kalshi[st]["floor_strike"] = 63100.0
        self.a.check(st + 203)
        self.assertEqual(len(self.push.sent), 1)
        self.assertIn("gap", self.push.sent[0][1])
        self.a.check(st + 206)
        self.assertEqual(len(self.push.sent), 1)
        self.v.us[("15m", st)]["settle"] = "63050"
        self.v.kalshi[st] = {"floor_strike": 63100.0, "result": "no"}
        self.a.settle(st + 960)
        r = self.a.rows()[0]
        self.assertEqual((r["winner"], r["kalshi_winner"], r["same"]), ("Down", "Down", True))
        self.assertAlmostEqual(r["pnl_pair"], r["profit"])

    def test_push_cap_and_failures_are_logged(self):
        alerts_cap = alerts.PUSH_CAP
        try:
            alerts.PUSH_CAP = 1
            self.assertEqual(self.a.push("a", "b", T0), "sent")
            self.assertEqual(self.a.push("a", "b", T0), "cap")
        finally:
            alerts.PUSH_CAP = alerts_cap
        bad = alerts.Alerts(self.tmp.name, self.pl, fetch=self.v, post=lambda *x: (_ for _ in ()).throw(OSError("down")))
        self.assertTrue(bad.push("a", "b", T0).startswith("failed"))
        self.assertEqual(bad.topic, self.a.topic)  # the topic is kept on disk
        self.assertEqual(oct(os.stat(os.path.join(self.tmp.name, "alerts", "topic.txt")).st_mode & 0o777), "0o600")

    def test_pending_survives_restart(self):
        self.v.us[("5m", T0)] = {"bid": 0.58, "ask": 0.60, "target": 63000.0}
        self.a.check(T0 + 150)
        self.a.check(T0 + 153)
        b = alerts.Alerts(self.tmp.name, self.pl, fetch=self.v, post=self.push)
        self.assertEqual(len(b.pending), 1)
        self.assertEqual(json.loads(json.dumps(b.pending))[0]["side"], "Up")


if __name__ == "__main__":
    unittest.main()
