"""python3 -m unittest app/tests/test_wallets.py — the trader-rating bot, offline (no network)."""
import json
import os
import random
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import wallets as Wm  # noqa: E402

GOOD = [f"0xgood{i}" for i in range(5)]
NOISE = [f"0xnoise{i}" for i in range(60)]


def synth(n=900, seed=3, good_skill=0.75):
    """Windows where 5 'good' wallets buy the winner 75% of the time at 50c and everyone else is a coin flip."""
    r = random.Random(seed)
    W = []
    for i in range(n):
        s = 1795000000 + i * 300
        win = r.choice(["Up", "Down"])
        tr = []
        for _ in range(40):
            w = r.choice(GOOD + NOISE)
            if w in GOOD:
                o = win if r.random() < good_skill else ("Down" if win == "Up" else "Up")
            else:
                o = r.choice(["Up", "Down"])
            tr.append([s + r.randint(0, 280), w, "BUY", o, 0.5, r.uniform(10, 100)])
        W.append({"start": s, "winner": win, "trades": tr})
    return W


class T(unittest.TestCase):
    def test_direction_and_dollars(self):
        self.assertEqual(Wm.favours("BUY", "Up"), "Up")
        self.assertEqual(Wm.favours("SELL", "Up"), "Down")
        self.assertAlmostEqual(Wm.favour_usd("SELL", 0.999, 1000), 1.0)  # a 99.9c profit-take is a $1 bet, not $999

    def test_rating_finds_the_skilled_wallets(self):
        top = [d["wallet"] for d in Wm.rate(synth())[:5]]
        self.assertGreaterEqual(len(set(top) & set(GOOD)), 4)

    def test_near_certain_buyers_do_not_top_the_table(self):
        W = synth()
        for w in W:  # a wallet that buys the winner at 99c in every window
            w["trades"].append([w["start"] + 295, "0xsure", "BUY", w["winner"], 0.99, 1000])
        top = [d["wallet"] for d in Wm.rate(W)[:5]]
        self.assertNotIn("0xsure", top)
        self.assertGreaterEqual(len(set(top) & set(GOOD)), 4)

    def test_score_is_dollar_weighted_and_entry_aware(self):
        W = synth()
        for i, w in enumerate(W):
            lose = "Down" if w["winner"] == "Up" else "Up"
            # small winner, big loser: wins $1 bets 9 windows in 10, loses a $500 bet the 10th
            w["trades"].append([w["start"] + 10, "0xsmallwin", "BUY", w["winner"] if i % 10 else lose, 0.5, 2 if i % 10 else 1000])
            if i < 60:  # 60 straight wins at 94c: lucky, not proven
                w["trades"].append([w["start"] + 20, "0xlucky94", "BUY", w["winner"], 0.94, 100])
        r = {d["wallet"]: d for d in Wm.rate(W)}
        self.assertLess(r["0xsmallwin"]["t"], 0)
        self.assertLess(r["0xlucky94"]["t"], 3)
        self.assertGreaterEqual(len({d["wallet"] for d in Wm.rate(W)[:5]} & set(GOOD)), 4)

    def test_noise_only_fails_the_verdict(self):
        W = synth(good_skill=0.5)
        r = Wm.evaluate(W, now=W[-1]["start"])
        self.assertEqual(r["verdict"], "FAIL")
        self.assertIn(120, r["boost_test"])

    def test_too_early_with_little_data(self):
        self.assertEqual(Wm.evaluate(synth(50))["verdict"], "TOO EARLY")

    def test_live_flow_counts_only_top_wallets_this_window(self):
        tr = [[1000, "0xa", "BUY", "Up", 0.6, 100], [1001, "0xb", "BUY", "Down", 0.4, 1000], [990, "0xa", "BUY", "Down", 0.4, 500],
              [1002, "0xa", "SELL", "Up", 0.7, 100]]
        f = Wm.live_flow(tr, 1000, {"0xa"}, now=1012)
        self.assertEqual(f["up"], 60.0)          # BUY Up 100 @ 0.6
        self.assertEqual(f["down"], 30.0)        # SELL Up 100 @ 0.7 = Down for $30; the 990 trade is before the window
        self.assertEqual(f["lean"], "Up")
        self.assertEqual(f["lag_s"], 10.0)

    def test_fetch_window_and_prune(self):
        ev = [{"markets": [{"closed": True, "outcomes": '["Up","Down"]', "outcomePrices": '["0","1"]', "conditionId": "0xc"}]}]
        page = {"data": [{"timestamp": 1795000010, "proxy_wallet": "0xAB", "side": "BUY", "outcome_index": 0, "price": "0.5", "size": "10"}],
                "pagination": {"has_more": True, "next_cursor": "c2"}}
        page2 = {"data": [{"timestamp": 1795000011, "proxy_wallet": "0xCD", "side": "SELL", "outcome_index": 1, "price": "0.4", "size": "5"}],
                 "pagination": {"has_more": False}}
        calls = []

        def fake(url, tries=3):
            calls.append(url)
            if "gamma" in url:
                return ev
            self.assertIn("/v2/trades?condition=0xc", url)
            return page2 if "cursor=c2" in url else page
        with tempfile.TemporaryDirectory() as d, mock.patch.object(Wm, "_get", side_effect=fake):
            open(os.path.join(d, "1000.json"), "w").write("{}")  # ancient: pruned
            got = Wm.fetch_new(d, now=1795000000 + 1200, days=0.01)
            self.assertGreaterEqual(got, 1)
            self.assertNotIn("1000.json", os.listdir(d))
            w = json.load(open(os.path.join(d, sorted(f for f in os.listdir(d) if f.endswith(".json"))[0])))
            self.assertEqual(w["winner"], "Down")
            self.assertEqual(w["trades"][0][1], "0xab")
            self.assertEqual(w["trades"][0][3], "Up")
            self.assertEqual(w["trades"][1][2:4], ["SELL", "Down"])

    def test_failed_fetch_is_not_cached_as_empty(self):
        ev = [{"markets": [{"closed": True, "outcomes": '["Up","Down"]', "outcomePrices": '["1","0"]', "conditionId": "0xc"}]}]
        with tempfile.TemporaryDirectory() as d, mock.patch.object(Wm, "_get", side_effect=lambda url, tries=3: ev if "gamma" in url else None):
            self.assertEqual(Wm.fetch_new(d, now=1795000000 + 1200, days=0.01), 0)
            self.assertEqual([f for f in os.listdir(d) if f.endswith(".json")], [])

    def test_never_imports_trade(self):
        src = open(Wm.__file__).read()
        self.assertNotIn("import trade", src)
        self.assertNotIn("mgauto", src)
        self.assertFalse(Wm.status()["auto_uses_it"])


if __name__ == "__main__":
    unittest.main()
