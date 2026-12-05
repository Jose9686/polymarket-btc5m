import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import serve  # noqa: E402


class Upstream(unittest.TestCase):
    def test_us_gets_a_unique_query_so_cloudflare_cannot_answer_from_its_30s_cache(self):
        self.assertEqual(serve.upstream_url("us", "/v1/markets/cpc-btc-updown-5m-x/book", "", 1763622000123),
                         "https://gateway.polymarket.us/v1/markets/cpc-btc-updown-5m-x/book?_=1763622000123")
        self.assertEqual(serve.upstream_url("us", "/v1/market/slug/x", "a=1", 5), "https://gateway.polymarket.us/v1/market/slug/x?a=1&_=5")

    def test_other_hosts_unchanged(self):
        self.assertEqual(serve.upstream_url("clob", "/book", "token_id=1", 5), "https://clob.polymarket.com/book?token_id=1")

    def test_us_cache_is_shorter_than_the_poll(self):
        self.assertLessEqual(serve.ttl_for("us", "/v1/markets/x/book", {}, 0), 0.5)

    def test_coinbase_ticker_allowed_and_fresh(self):
        self.assertTrue(serve.ALLOWED["coinbase"].match("/products/BTC-USD/ticker"))
        self.assertTrue(serve.ALLOWED["coinbase"].match("/products/BTC-USD/candles"))
        self.assertFalse(serve.ALLOWED["coinbase"].match("/orders"))
        self.assertLessEqual(serve.ttl_for("coinbase", "/products/BTC-USD/ticker", {}, 0), 1)
        self.assertEqual(serve.ttl_for("coinbase", "/products/BTC-USD/candles", {}, 0), 20)


if __name__ == "__main__":
    unittest.main()
