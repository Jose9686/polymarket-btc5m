"""btcwhales.py: each venue's trade message, taker side, merging, window flow and the daily files. Offline."""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import btcwhales as bw  # noqa: E402

NOW = 1_796_394_000_000  # ms, on a 5-minute boundary
assert NOW // 1000 % 300 == 0


class Parse(unittest.TestCase):
    def test_coinbase_side_is_the_maker_side(self):
        t = bw.parse("coinbase", json.dumps({"type": "match", "side": "sell", "price": "50000", "size": "3", "time": "2026-12-04T11:40:00.5Z"}), NOW)
        self.assertEqual(t[0][1:3], ("buy", 150000.0))  # a resting SELL was hit by a taker BUY
        self.assertEqual(bw.parse("coinbase", '{"type":"last_match","side":"buy","price":"1","size":"1"}', NOW), [])

    def test_binance_m_flag_means_taker_sold(self):
        t = bw.parse("binance_perp", json.dumps({"e": "aggTrade", "p": "50000", "q": "2", "T": NOW, "m": True}), NOW)
        self.assertEqual(t, [(NOW, "sell", 100000.0, 50000.0, 2.0)])

    def test_okx_contracts_and_deribit_usd(self):
        o = bw.parse("okx_perp", json.dumps({"arg": {"channel": "trades"}, "data": [{"px": "50000", "sz": "500", "side": "buy", "ts": str(NOW)}]}), NOW)
        self.assertEqual(o[0][2], 250000.0)  # 500 contracts x 0.01 BTC x $50,000
        d = bw.parse("deribit_perp", json.dumps({"method": "subscription", "params": {"channel": "trades.BTC-PERPETUAL.raw",
                     "data": [{"timestamp": NOW, "price": 50000, "amount": 300000, "direction": "sell"}]}}), NOW)
        self.assertEqual(d[0][1:4], ("sell", 300000.0, 50000.0))

    def test_bybit_kraken_and_junk(self):
        b = bw.parse("bybit_perp", json.dumps({"topic": "publicTrade.BTCUSDT", "data": [{"T": NOW, "S": "Buy", "v": "1", "p": "50000"}]}), NOW)
        self.assertEqual(b[0][1], "buy")
        k = bw.parse("kraken", json.dumps({"channel": "trade", "type": "update", "data": [{"side": "sell", "price": 50000, "qty": 1, "timestamp": "2026-12-04T11:40:00.1Z"}]}), NOW)
        self.assertEqual(k[0][1], "sell")
        self.assertEqual(bw.parse("kraken", "not json", NOW), [])
        self.assertEqual(bw.parse("binance", '{"e":"aggTrade","p":"0","q":"1","m":false}', NOW), [])


class BookTests(unittest.TestCase):
    def test_fills_merge_into_one_whale_and_windows_are_written(self):
        with tempfile.TemporaryDirectory() as d:
            b = bw.Book(d)
            b.add("coinbase", [(NOW + 1000, "buy", 60000.0, 50000.0, 1.2), (NOW + 1100, "buy", 60000.0, 50010.0, 1.2)])  # one $120K order
            b.add("coinbase", [(NOW + 1200, "sell", 5000.0, 50000.0, 0.1)])  # side changes: the buy closes
            b.add("binance_perp", [(NOW + 2000, "sell", 90000.0, 50000.0, 1.8)])  # under $100K: flow only
            f = b.flow(NOW // 1000)
            self.assertEqual((f["wn"], round(f["wbuy"]), f["wsell"]), (1, 120000, 0))
            self.assertEqual((round(f["buy"]), round(f["sell"])), (120000, 95000))
            self.assertEqual(b.flow(NOW // 1000, min_usd=150000)["wn"], 0)
            b.tick(NOW + 306_000)  # the window ended 6 s ago: written
            day = __import__("time").strftime("%Y-%m-%d", __import__("time").gmtime(NOW / 1000))
            rows = [json.loads(x) for x in open(os.path.join(d, f"btcwhales_{day}.jsonl"))]
            self.assertEqual([r["usd"] for r in rows], [120000])
            wins = [json.loads(x) for x in open(os.path.join(d, f"btcwhales_windows_{day}.jsonl"))]
            self.assertEqual(wins[0]["start"], NOW // 1000)
            self.assertEqual(wins[0]["venues"]["coinbase"]["wbuy"], 120000)
            self.assertEqual((wins[0]["open"], wins[0]["close"]), (50000.0, 50000.0))
            b.tick(NOW + 307_000)  # never written twice
            self.assertEqual(len(open(os.path.join(d, f"btcwhales_windows_{day}.jsonl")).readlines()), 1)

    def test_old_files_pruned(self):
        with tempfile.TemporaryDirectory() as d:
            for fn in ("btcwhales_2020-01-01.jsonl", "btcwhales_windows_2020-01-01.jsonl", "btcwhales_2099-01-01.jsonl", "other.jsonl"):
                open(os.path.join(d, fn), "w").close()
            bw.Book(d).prune_files()
            self.assertEqual(sorted(os.listdir(d)), ["btcwhales_2099-01-01.jsonl", "other.jsonl"])


class Rolling(unittest.TestCase):
    def test_spans_sizes_and_history_reload(self):
        with tempfile.TemporaryDirectory() as d:
            b = bw.Book(d)
            old = NOW - 50 * 60_000  # 50 minutes ago: in 1h and 1d, not in 15m/30m
            b.add("coinbase", [(old, "sell", 300000.0, 50000.0, 6.0)])
            b.add("coinbase", [(NOW, "buy", 600000.0, 50000.0, 12.0)])
            b.tick(NOW + 1000)  # closes the $600K buy (the $300K sell closed when the side changed)
            r = b.rolling(NOW + 1000, 250000)
            self.assertEqual((r["15m"]["wbuy"], r["15m"]["wsell"]), (600000, 0))
            self.assertEqual((r["1h"]["wbuy"], r["1h"]["wsell"]), (600000, 300000))
            self.assertEqual(r["1d"]["buy"], 600000)
            self.assertEqual(b.rolling(NOW + 1000, 500000)["1h"]["wsell"], 0)  # the $300K sell is under $500K
            b2 = bw.Book(d)  # a restart refills the whale sums from the day file
            b2.load_history(now=(NOW + 2000) / 1000)
            self.assertEqual(b2.rolling(NOW + 2000, 250000)["1h"]["wsell"], 300000)


if __name__ == "__main__":
    unittest.main()
