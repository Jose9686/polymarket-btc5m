"""predlog.py on a fake clock and fake public APIs: python3 -m unittest app/tests/test_predlog.py"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import predlog  # noqa: E402

T0 = 1795091400  # 2026-11-19 12:30 UTC, a 15-minute boundary


class Fake:
    """Price climbs $1 a second from 63,000 at T0 - 120 (Coinbase). Chainlink runs $5 under Coinbase, and the strike is its
    60-second average before the open (TWAP): Coinbase at the open - 30 - 5."""
    def __init__(self):
        self.now = T0 - 120
        self.calls = []

    def cb(self, t):
        return 63000 + (t - (T0 - 120))

    def __call__(self, url):
        self.calls.append(url)
        if url.endswith("/ticker"):
            return {"price": str(self.cb(self.now))}
        if "/candles" in url:
            x, rows = 7, []
            for k in range(90):
                x = (x * 16807) % 2147483647
                rows.append([int(self.now // 60 * 60) - 60 * k, 0, 0, 0, 63000 * (1 + ((x / 2147483647) - 0.5) * 0.001), 1])
            return rows
        if "crypto-price" in url:
            from datetime import datetime, timezone
            s = url.split("eventStartTime=")[1].split("&")[0]
            st = int(datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())
            return {"openPrice": self.cb(st) - 35 if self.now >= st else None}
        if "/events?slug=" in url:
            slug = url.split("slug=")[1]
            st, sec = int(slug.split("-")[-1]), 900 if "-15m-" in slug else 300
            closed = self.now >= st + sec + 30
            return [{"closed": closed, "eventMetadata": {"priceToBeat": self.cb(st) - 35, "finalPrice": self.cb(st + sec) - 35} if closed else {},
                     "markets": [{"outcomes": '["Up","Down"]', "clobTokenIds": '["111","222"]', "closed": closed,
                                  "outcomePrices": '["1","0"]' if closed else '["0.6","0.4"]'}]}]
        if "/midpoint" in url:
            return {"mid": "0.62"}
        if "kalshi" in url:
            st = T0
            iso = predlog.iso(st)
            if "status=settled" in url:
                return {"markets": [{"open_time": iso, "result": "yes", "floor_strike": 63130.0, "expiration_value": "64030.0"}]} if self.now >= st + 900 else {"markets": []}
            return {"markets": [{"open_time": iso, "floor_strike": 63130.0, "yes_bid_dollars": "0.70", "yes_ask_dollars": "0.72"}]}
        raise OSError("unexpected " + url)


class PredLogTest(unittest.TestCase):
    def test_model_matches_js(self):
        # js: model({price:100, strike:100, sig5Bps:10, secsLeft:200, avgSec:60}) -> pUp 0.5; far above -> ~1
        self.assertAlmostEqual(predlog.model_pup(100, 100, 10, 200), 0.5, places=6)
        self.assertGreater(predlog.model_pup(101, 100, 10, 200), 0.99)
        self.assertEqual(predlog.model_pup(101, 100, 10, 0, so_far=(101 * 60, 60)), 1.0)
        self.assertAlmostEqual(predlog.ncdf(1.0), 0.8413447, places=6)

    def test_records_scores_and_buckets_both_lengths(self):
        d = tempfile.mkdtemp()
        f = Fake()
        pl = predlog.PredLog(d, fetch=f, clock=lambda: f.now)
        while f.now < T0 + 900 + 700:
            pl.tick(f.now)
            f.now += 2
        five = pl.rows("5m")
        fifteen = pl.rows("15m")
        self.assertGreaterEqual(len(five), 3, five)
        self.assertTrue(all(any(r['cps']) for r in five + fifteen), 'a window joined after its first checkpoint is not recorded')
        self.assertEqual(len(fifteen), 1, fifteen)
        r = fifteen[0]
        self.assertEqual(r["start"], T0)
        self.assertEqual(r["winner"], "Up")
        self.assertEqual(r["winner_src"], "polymarket")
        self.assertEqual(r["kalshi_result"], "Up")
        self.assertEqual([c["at"] for c in r["cps"]], [180, 360, 540, 720])
        self.assertTrue(all(c["poly"] == 0.62 and c["kalshi"] == 0.71 for c in r["cps"]))
        # Coinbase moved onto Chainlink's level: Chainlink = Coinbase - 5
        self.assertAlmostEqual(r["basis"], -5, delta=1.01)
        self.assertTrue(all(c["pUp"] > 0.5 for c in r["cps"]), r["cps"])  # rising price: model calls Up
        s = pl.summary("15m", now=f.now)
        self.assertEqual(s["checkpoints"], [180, 360, 540, 720])
        self.assertEqual(s["all"]["n"], 1)
        self.assertEqual(s["all"]["model"], [100.0] * 4)
        self.assertEqual(s["all"]["poly"], [100.0] * 4)
        self.assertEqual(s["all"]["kalshi_same"], [1, 1])
        self.assertEqual(s["hour"][0]["start"], T0 // 3600 * 3600)
        self.assertEqual(s["six"][0]["start"], T0 // 21600 * 21600)
        self.assertEqual(s["day"][0]["start"], T0 // 86400 * 86400)
        s5 = pl.summary("5m", now=f.now)
        self.assertEqual(s5["checkpoints"], [60, 120, 180, 240])
        self.assertEqual(s5["windows"][0]["start"] > s5["windows"][-1]["start"], True)
        # nothing it asks for can trade: only public GETs
        self.assertFalse(any("order" in u or "portfolio" in u for u in f.calls))

    def test_a_restart_keeps_windows_in_progress(self):
        d = tempfile.mkdtemp()
        f = Fake()
        pl = predlog.PredLog(d, fetch=f, clock=lambda: f.now)
        while f.now < T0 + 400:
            pl.tick_and_save(f.now)
            f.now += 2
        pl2 = predlog.PredLog(d, fetch=f, clock=lambda: f.now)  # serve.py restarted (a deploy)
        rec = pl2.open[("15m", T0)]
        self.assertTrue(rec["cps"][0] and rec["cps"][1], rec["cps"])
        while f.now < T0 + 900 + 700:
            pl2.tick_and_save(f.now)
            f.now += 2
        r = [x for x in pl2.rows("15m") if x["start"] == T0][0]
        self.assertTrue(all(r["cps"]), "all four checkpoints, two from before the restart")

    def test_whole_window_and_next_window_forecasts(self):
        d = tempfile.mkdtemp()
        f = Fake()
        pl = predlog.PredLog(d, fetch=f, clock=lambda: f.now)
        while f.now < T0 + 900 + 700:
            pl.tick(f.now)
            f.now += 2
        five = pl.rows("5m")
        self.assertTrue(all(r.get("open") and 2 <= r["open"]["at"] < 30 for r in five if r["start"] >= T0), [r.get("open") for r in five])
        later = [r for r in five if r["start"] >= T0]
        self.assertTrue(later and all(r.get("pre") for r in later), "every window after the first carries the forecast made before it")
        # every window rises, so a streak of Ups: the measured lean is a small reversal, never a confident call
        last = later[-1]["pre"]
        self.assertEqual(last["k"], 3)
        self.assertAlmostEqual(last["pUp"], predlog.PERSIST["5m"][3], delta=0.01)
        nxt = pl.live("5m", now=f.now)["next"]
        self.assertTrue(0.45 < nxt["pUp"] < 0.55, nxt)
        self.assertEqual(nxt["start"], (int(f.now) // 300 + 1) * 300)
        self.assertEqual(pl.live("15m", now=f.now)["next"]["pUp"], 0.5, "15m has no measurement: 50/50")
        fc = pl.summary("5m", now=f.now)["forecasts"]
        self.assertEqual(fc["pre"]["n"], len(later))
        self.assertEqual(fc["pre"]["hit"], 0.0, "it leaned Down on windows that all went Up, and the record says so")

    def test_summary_counts_misses(self):
        rows = [{"start": T0, "winner": "Down", "cps": [{"pUp": 0.8, "poly": 0.3}, None, None, None]},
                {"start": T0 + 300, "winner": "Up", "cps": [{"pUp": 0.8, "poly": 0.3}, None, None, None]}]
        s = predlog.summarize(rows, "5m")
        self.assertEqual(s["all"]["model"][0], 50.0)
        self.assertEqual(s["all"]["poly"][0], 50.0)
        self.assertEqual(s["all"]["model"][1], None)
        self.assertAlmostEqual(s["all"]["brier"][0], (0.64 + 0.04) / 2)


if __name__ == "__main__":
    unittest.main()
