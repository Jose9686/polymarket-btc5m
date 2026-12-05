"""coinauto.py: the Kalshi trader's rule on the other coins, through our order path (the owner, 2026-12-01).

1. The rule (kalshi_trade.py): minutes 5-12 of a 15-minute window, 0.03% from the line, cushion z >= 2.0, favourite 92-97c.
2. Switches: master ca_live and one per market, all OFF by default; OFF calls nobody; Bitcoin is never traded here.
3. The server gate: only server orders, 15m of a listed other coin, the minutes, <= 97c, the stake, one a window, day cap.
4. Martingale Auto is refused on any coin but Bitcoin; coinauto fills stay out of martingale's window maths.
"""
import json
import math
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import account  # noqa: E402
import coinauto  # noqa: E402
import journal  # noqa: E402
import markets  # noqa: E402
import trade  # noqa: E402

SIG = 0.0005  # 0.05% a minute


class Rule(unittest.TestCase):
    def z_price(self, z, t, strike=3000.0):
        return strike * (1 + z * SIG * math.sqrt((900 - t) / 60))

    def test_up_with_cushion_in_band(self):
        side, why, z = coinauto.signal("eth", 400, self.z_price(2.5, 400), 3000.0, SIG, 0.95, 0.06)
        self.assertEqual(side, "Up")
        self.assertAlmostEqual(z, 2.5, places=2)

    def test_down(self):
        p = 3000.0 * 2 - self.z_price(2.5, 400)
        self.assertEqual(coinauto.signal("sol", 400, p, 3000.0, SIG, 0.05, 0.95)[0], "Down")

    def test_close_call_blocked(self):
        side, why, _ = coinauto.signal("eth", 400, self.z_price(1.8, 400), 3000.0, SIG, 0.95, 0.06)
        self.assertIsNone(side)
        self.assertIn("close call", why)

    def test_minutes_5_to_12(self):
        self.assertIsNone(coinauto.signal("eth", 239, self.z_price(3, 239), 3000.0, SIG, 0.95, 0.06)[0])  # minute 4
        self.assertEqual(coinauto.signal("eth", 240, self.z_price(3, 240), 3000.0, SIG, 0.95, 0.06)[0], "Up")  # minute 5
        self.assertEqual(coinauto.signal("eth", 719, self.z_price(3, 719), 3000.0, SIG, 0.95, 0.06)[0], "Up")  # minute 12
        self.assertIsNone(coinauto.signal("eth", 720, self.z_price(3, 720), 3000.0, SIG, 0.95, 0.06)[0])  # minute 13

    def test_price_band(self):
        p = self.z_price(3, 400)
        self.assertIsNone(coinauto.signal("eth", 400, p, 3000.0, SIG, 0.98, 0.03)[0])
        self.assertIsNone(coinauto.signal("eth", 400, p, 3000.0, SIG, 0.91, 0.10)[0])
        self.assertEqual(coinauto.signal("eth", 400, p, 3000.0, SIG, 0.92, 0.10)[0], "Up")
        self.assertEqual(coinauto.signal("eth", 400, p, 3000.0, SIG, 0.97, 0.10)[0], "Up")

    def test_min_distance_and_no_vol(self):
        self.assertIn("from the line", coinauto.signal("eth", 600, 3000.5, 3000.0, 1e-6, 0.95, 0.06)[1])  # 0.017% < 0.03%
        self.assertIn("volatility", coinauto.signal("eth", 400, 3100.0, 3000.0, None, 0.95, 0.06)[1])

    def test_sigma(self):
        self.assertIsNone(coinauto.sigma_1m([100.0] * 10))
        self.assertAlmostEqual(coinauto.sigma_1m([100.0] * 61), 0.0)


class Markets(unittest.TestCase):
    def test_table_drives_slugs(self):
        self.assertTrue(trade.SLUG_RE.match("cpceth-eth-updown-15m-2026-12-01-2045z"))
        self.assertFalse(trade.SLUG_RE.match("cpc-zzz-updown-15m-2026-12-01-2045z"))
        self.assertEqual(journal.window_of("cpcsol-sol-updown-15m-2026-12-01-2045z")[3], "sol")
        self.assertNotIn("btc", markets.OTHERS)


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        trade.SETTINGS_FILE = os.path.join(self.d, "trade.json")
        journal.FILE = os.path.join(self.d, "journal.jsonl")
        journal._fold_cache.update(key=None, val=None)
        self.calls = []
        self.T0 = 1795000000 - 1795000000 % 900
        self.clock = [self.T0 + 400.0]
        self._saved = (account.configured, account.read, trade.quote, trade.place, trade.fetch_top)
        account.configured = lambda: True
        account.read = lambda what: (200, json.dumps({"positions": {}}))
        trade.quote = lambda req: (self.calls.append(("quote", req)),
                                   {"live": True, "tick": 0.01, "min_qty": 0.01,
                                    "plan": {"qty": round(req["usd"] / 0.97, 2), "limit": 0.97, "best": 0.95}})[1]
        trade.place = lambda req: (self.calls.append(("place", req)),
                                   {"filled": req["qty"], "avg": 0.95, "usd": round(req["qty"] * 0.95, 2), "fee": 0.0})[1]
        trade.fetch_top = lambda slug: (0.94, 0.95)
        self.r = coinauto.Runner(clock=lambda: self.clock[0], get=self.fake_get)
        self.eth = 3000.0 * (1 + 3 * SIG * math.sqrt(500 / 60))  # 3 steps over the line

    def fake_get(self, url, timeout=4):
        if "/v1/market/slug/" in url:
            return {"market": {"assetPriceTerms": {"priceToBeat": {"value": "3000"}}}}
        if url.endswith("/ticker"):
            return {"price": str(self.eth) if "ETH" in url else "100"}
        if "/candles" in url:  # newest first, like Coinbase; alternating 0.05% moves
            return [[self.T0 - 60 * k, 0, 0, 0, 3000.0 * (1.0005 if k % 2 else 1.0), 0] for k in range(70)]
        raise OSError(url)

    def tearDown(self):
        account.configured, account.read, trade.quote, trade.place, trade.fetch_top = self._saved
        shutil.rmtree(self.d, ignore_errors=True)

    def places(self):
        return [c[1] for c in self.calls if c[0] == "place"]


class Loop(Base):
    def test_off_by_default(self):
        trade.save_settings({"live": True})
        s = trade.settings()
        self.assertFalse(s["ca_live"])
        self.assertEqual(set(s["ca_markets"]), set(markets.OTHERS))
        self.assertFalse(any(s["ca_markets"].values()))
        self.r.step()
        self.assertEqual(self.calls, [])

    def test_master_on_but_market_off_calls_nobody(self):
        trade.save_settings({"live": True, "ca_live": True})
        self.r.step()
        self.assertEqual(self.places(), [])

    def test_buys_once_a_window_on_its_market_only(self):
        trade.save_settings({"live": True, "ca_live": True, "ca_markets": {"eth": True, "btc": True}})
        self.assertNotIn("btc", trade.settings()["ca_markets"])
        self.r.step()
        o = self.places()
        self.assertEqual(len(o), 1)
        self.assertEqual((o[0]["slug"], o[0]["side"], o[0]["strategy"], o[0]["server"]),
                         (coinauto.slug_for("eth", self.T0), "Up", "coinauto", True))
        self.assertLessEqual(o[0]["limit"], 0.97)
        self.assertLessEqual(o[0]["qty"] * o[0]["limit"], 2.0 + 1e-9)
        self.clock[0] += 3
        self.r.step()
        self.assertEqual(len(self.places()), 1)


class Gate(Base):
    def req(self, **kw):
        return {"server": True, **kw}

    def test_server_gate(self):
        slug = coinauto.slug_for("eth", self.T0)
        now = self.T0 + 400
        with self.assertRaises(trade.Refused):
            coinauto.check_order(self.req(), trade.settings(), 2, 0.95, slug, now)  # OFF
        trade.save_settings({"live": True, "ca_live": True, "ca_markets": {"eth": True}})
        s = trade.settings()
        coinauto.check_order(self.req(), s, 2, 0.95, slug, now)  # passes
        for args in ((self.req(), s, 2, 0.98, slug, now),                                       # over 97c
                     ({"server": False}, s, 2, 0.95, slug, now),                                 # from a page
                     (self.req(), s, 3, 0.95, slug, now),                                        # over the stake
                     (self.req(), s, 2, 0.95, slug, self.T0 + 100),                              # minute 2
                     (self.req(), s, 2, 0.95, coinauto.slug_for("sol", self.T0), now),           # SOL is off
                     (self.req(), s, 2, 0.95, "cpc-btc-updown-15m-" + slug[-16:], now),          # never Bitcoin
                     (self.req(), s, 2, 0.95, slug.replace("-15m-", "-5m-"), now)):              # 15m only
            with self.assertRaises(trade.Refused):
                coinauto.check_order(*args)

    def test_martingale_refused_off_bitcoin(self):
        slug = markets.slug("eth", "5m", self.T0)
        trade.save_settings({"live": True, "mg_auto": True})
        with self.assertRaises(trade.Refused) as e:
            trade.check_mg_auto({"auto": True, "server": True, "strategy": "martingale"}, trade.settings(), "Up", "BUY", 2, 0.5, slug, self.T0 + 30)
        self.assertIn("Bitcoin", str(e.exception))

    def test_kept_out_of_martingale_window(self):
        slug = coinauto.slug_for("eth", self.T0)
        journal.add_fill("real", "coinauto", slug, "Up", "BUY", 2, 0.95, 1.9, 0.0, at=self.T0 + 400)
        self.assertEqual(journal.window_real(slug)["n"], 0)
        self.assertTrue(coinauto.has_bet(slug))


class Commodities(unittest.TestCase):
    def test_slugs_from_the_exchange(self):  # measured 2026-12-01: each market has its own prefix; commodities list 15m only
        self.assertEqual(markets.slug("gold", "15m", 1795000500 - 1795000500 % 900)[:28], "cpausp-gold-updown-15m-2026-")
        self.assertEqual(markets.slug("eth", "5m", 0), "cpceth-eth-updown-5m-1970-01-01-0000z")
        self.assertFalse(markets.listed("gold", "5m"))
        self.assertTrue(markets.listed("wti", "15m"))

    def test_swissquote_minutes_build_volatility(self):
        t = [1795000000.0]
        px = [2000.0]

        def get(url, timeout=4):
            return [{"ts": t[0] * 1000, "spreadProfilePrices": [{"bid": px[0] - 0.1, "ask": px[0] + 0.1}]}]
        f = coinauto.Feed(("sq", "XAU"), clock=lambda: t[0], get=get)
        for k in range(25):
            t[0] = 1795000000.0 + 60 * k + 5
            px[0] = 2000.0 * (1.0005 if k % 2 else 1.0)
            f.update()
        self.assertEqual(len(f.closes), 24)  # every completed minute, consecutive
        self.assertIsNotNone(coinauto.sigma_1m(f.closes))
        self.assertAlmostEqual(f.last(), 2000.0)  # minute 24 (even)
        t[0] += 600  # ten minutes with no quote: the run is broken, no volatility until it rebuilds
        f.update()
        self.assertEqual(f.closes[-1:] if f.closes else [], [])

    def test_stale_quote_is_no_price(self):
        t = [1795000000.0]
        f = coinauto.Feed(("sq", "XAU"), clock=lambda: t[0],
                          get=lambda url, timeout=4: [{"ts": (t[0] - 3600) * 1000, "spreadProfilePrices": [{"bid": 1, "ask": 2}]}])
        f.update()
        self.assertIsNone(f.last())

    def test_natgas_has_no_feed_never_trades(self):
        self.assertIsNone(markets.MARKETS["natgas"]["feed"])
        r = coinauto.Runner(clock=lambda: 1795000000.0 + 400, get=lambda *a, **k: (_ for _ in ()).throw(OSError()))
        trade_s = {"ca_live": True, "ca_markets": {"natgas": True}}
        self.assertIsNone(r.step_coin("natgas", trade_s, 1795000000.0 - 1795000000 % 900 + 400))
        self.assertIn("no live price feed", r.status["markets"]["natgas"]["why"])


if __name__ == "__main__":
    unittest.main()
