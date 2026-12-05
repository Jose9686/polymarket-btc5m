"""usstream.py offline: RFC 6455 frames, message assembly, the US market-data parser, window slugs, the relay's store.
python3 -m unittest tests.test_usstream   (from app). No network."""
import json
import os
import struct
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import usstream as us  # noqa: E402

KEY = b"\x01\x02\x03\x04"


def server_frame(op, payload, fin=True):
    """An unmasked server frame, the way the exchange sends them."""
    n = len(payload)
    head = bytes([(0x80 if fin else 0) | op])
    head += bytes([n]) if n < 126 else (bytes([126]) + struct.pack("!H", n) if n < 65536 else bytes([127]) + struct.pack("!Q", n))
    return head + payload


class Frames(unittest.TestCase):
    def test_client_frame_is_masked_and_round_trips(self):
        f = us.encode_frame(us.OP_TEXT, "hello", KEY)
        self.assertEqual(f[0], 0x81)
        self.assertEqual(f[1], 0x80 | 5)
        self.assertEqual(f[2:6], KEY)
        self.assertNotEqual(f[6:], b"hello")
        self.assertEqual(us.FrameDecoder().feed(f), [(us.OP_TEXT, True, b"hello")])

    def test_length_forms(self):
        for n, hdr in ((125, 2), (126, 4), (65535, 4), (65536, 10)):
            p = bytes(i % 251 for i in range(n))
            f = us.encode_frame(us.OP_BIN, p, KEY)
            self.assertEqual(len(f), hdr + 4 + n, n)
            self.assertEqual(us.FrameDecoder().feed(f), [(us.OP_BIN, True, p)])
            s = server_frame(us.OP_BIN, p)
            self.assertEqual(us.FrameDecoder().feed(s), [(us.OP_BIN, True, p)])

    def test_byte_by_byte_and_several_per_read(self):
        d = us.FrameDecoder()
        data = server_frame(us.OP_TEXT, b"a" * 300) + server_frame(us.OP_PING, b"x")
        got = []
        for i in range(len(data)):
            got += d.feed(data[i:i + 1])
        self.assertEqual(got, [(us.OP_TEXT, True, b"a" * 300), (us.OP_PING, True, b"x")])
        self.assertEqual(us.FrameDecoder().feed(data), got)

    def test_fragmentation_with_a_ping_in_the_middle(self):
        a = us.MessageAssembler()
        frames = us.FrameDecoder().feed(server_frame(us.OP_TEXT, b'{"a":', fin=False) + server_frame(us.OP_PING, b"p")
                                        + server_frame(us.OP_CONT, b"1}", fin=True))
        out = [m for m in (a.push(*f) for f in frames) if m]
        self.assertEqual(out, [(us.OP_PING, b"p"), (us.OP_TEXT, b'{"a":1}')])
        self.assertIsNone(us.MessageAssembler().push(us.OP_CONT, True, b"stray"))

    def test_close_frame_carries_code(self):
        f = us.FrameDecoder().feed(server_frame(us.OP_CLOSE, struct.pack("!H", 1000) + b"bye"))
        self.assertEqual(f[0][0], us.OP_CLOSE)
        self.assertEqual(struct.unpack("!H", f[0][2][:2])[0], 1000)


SLUG = "cpc-btc-updown-5m-2026-11-20-0745z"


class Parse(unittest.TestCase):
    def test_lite_documented_shape(self):
        m = {"requestId": "r", "subscriptionType": "SUBSCRIPTION_TYPE_MARKET_DATA_LITE",
             "marketDataLite": {"marketSlug": SLUG, "currentPx": {"value": "0.55"}, "lastTradePx": {"value": "0.56", "currency": "USD"},
                                "bestBid": {"value": "0.54"}, "bestAsk": {"value": "0.57"}, "bidDepth": 5}}
        self.assertEqual(us.parse_message(m, 1000), [{"slug": SLUG, "bid": 0.54, "ask": 0.57, "last": 0.56, "ts_ms": 1000, "recv_ms": 1000}])

    def test_lite_missing_ask_and_timestamp(self):
        m = {"marketDataLite": {"marketSlug": SLUG, "bestBid": {"value": "0.99"}, "bestAsk": None, "currentPx": {"value": "0.99"},
                                "lastPriceSample": {"ts": "2026-11-20T07:47:22.258961101Z"}}}
        u = us.parse_message(m, 5)[0]
        self.assertEqual((u["bid"], u["ask"], u["last"]), (0.99, None, 0.99))
        self.assertEqual(u["ts_ms"], 1795160842258)

    def test_full_book_takes_best_levels(self):
        m = {"marketData": {"marketSlug": SLUG, "bids": [{"px": {"value": "0.79"}, "qty": "1"}, {"px": {"value": "0.81"}, "qty": "2"}],
                            "offers": [{"px": {"value": "0.84"}, "qty": "1"}, {"px": {"value": "0.82"}, "qty": "7"}],
                            "stats": {"lastTradePx": {"value": "0.81"}}, "transactTime": "2026-11-20T07:47:00.720303062Z"}}
        u = us.parse_message(m, 9)[0]
        self.assertEqual((u["bid"], u["ask"], u["last"], u["ts_ms"]), (0.81, 0.82, 0.81, 1795160820720))

    def test_snake_case_and_plain_numbers(self):
        m = {"market_data_lite": {"market_slug": SLUG, "best_bid": "0.4", "best_ask": 0.41, "last_trade_px": "0.4"}}
        u = us.parse_message(m, 1)[0]
        self.assertEqual((u["bid"], u["ask"], u["last"]), (0.4, 0.41, 0.4))

    def test_heartbeat_ack_garbage(self):
        for m in ({"heartbeat": {}}, {"requestId": "r", "subscriptionType": 2}, {"marketDataLite": {"bestBid": "0.5"}},
                  {"marketDataLite": "x"}, [], "x", None, {"marketData": {"marketSlug": SLUG, "bids": ["bad", {"px": None}]}}):
            out = us.parse_message(m, 1)
            for u in out:  # a book with no usable level still names the slug, with no prices
                self.assertEqual((u["bid"], u["ask"]), (None, None))


class RelayStore(unittest.TestCase):
    def test_on_text_store_freshness_and_unknowns(self):
        r = us.Relay(signer=None)
        r.raw_logged = 99  # keep test output quiet
        r.on_text(json.dumps({"marketDataLite": {"marketSlug": SLUG, "bestBid": {"value": "0.6"}, "bestAsk": {"value": "0.62"}}}), recv_ms=10_000)
        self.assertEqual(r.get(SLUG, now_ms=12_000)["bid"], 0.6)
        self.assertIsNone(r.get(SLUG, now_ms=13_001))  # older than 3 s
        self.assertIsNone(r.get("other", now_ms=10_000))
        self.assertEqual(r.on_text("not json", recv_ms=1), None)
        self.assertEqual(r.on_text('{"heartbeat":{}}', recv_ms=1), [])
        self.assertEqual(r.on_text('{"error":"bad slug"}', recv_ms=1), None)

    def test_window_slugs_current_and_next(self):
        t = 1795160757  # 2026-11-20T07:45:57Z
        got = us.window_slugs(t)
        self.assertEqual(got[:4], ["cpc-btc-updown-5m-2026-11-20-0745z", "cpc-btc-updown-5m-2026-11-20-0750z",
                                   "cpc-btc-updown-15m-2026-11-20-0745z", "cpc-btc-updown-15m-2026-11-20-0800z"])
        self.assertIn("cpceth-eth-updown-15m-2026-11-20-0745z", got)  # every coin in markets.py (2026-12-01)
        self.assertIn("cpausp-gold-updown-15m-2026-11-20-0745z", got)
        self.assertNotIn("cpausp-gold-updown-5m-2026-11-20-0745z", got)  # commodities list 15m only

    def test_no_order_paths(self):  # market data only: the file must never name an order or account endpoint
        with open(us.__file__) as f:
            src = f.read()
        for bad in ("/v1/orders", "/v1/order", "/portfolio", "/account/balances", "createOrder"):
            self.assertNotIn(bad, src)

    def test_signing_headers_shape(self):
        r = us.Relay(signer=lambda: ("kid", lambda msg: "SIG:" + msg))
        h = r._headers()
        self.assertEqual(h["X-PM-Access-Key"], "kid")
        self.assertEqual(h["X-PM-Signature"], f"SIG:{h['X-PM-Timestamp']}GET/v1/ws/markets")


class FakeSock:
    """Feeds server frames, then times out; records what the client sent."""
    def __init__(self, frames):
        self.frames, self.sent, self.closed = list(frames), [], False

    def settimeout(self, t):
        pass

    def recv(self, n):
        import socket
        if self.frames:
            return self.frames.pop(0)
        raise socket.timeout()

    def sendall(self, b):
        self.sent.append(b)

    def close(self):
        self.closed = True


class Handover(unittest.TestCase):
    """2026-12-02: "max subscriptions per connection reached" left Bitcoin's new windows without a socket price for good."""

    def relay(self, frames):
        r = us.Relay(signer=None)
        r.raw_logged = 99
        sock = FakeSock(frames)
        r._connect = lambda: (sock, b"")
        r.started = 0

        def fake_handover(now=None, start=True):
            ok = us.Relay.handover(r, now=now, start=False)
            r.started += ok
            return ok
        r.handover = fake_handover
        return r, sock

    def test_full_error_is_recognised_and_rate_limited(self):
        r = us.Relay(signer=None)
        for _ in range(5):
            self.assertEqual(r.on_text('{"error":"max subscriptions per connection reached"}', recv_ms=1), us.FULL)
        self.assertEqual(r.full_logged, 5)
        self.assertIsNone(r.on_text('{"error":"bad slug"}', recv_ms=1))

    def test_full_connection_hands_over_then_closes(self):
        full = server_frame(us.OP_TEXT, b'{"error":"max subscriptions per connection reached"}')
        price = server_frame(us.OP_TEXT, json.dumps({"marketDataLite": {"marketSlug": SLUG, "bestBid": {"value": "0.4"},
                                                                         "bestAsk": {"value": "0.41"}}}).encode())
        r, sock = self.relay([full, price])
        old = us.HANDOVER_S
        us.HANDOVER_S = 0.5
        try:
            self.assertEqual(r._session({}), "handed")
        finally:
            us.HANDOVER_S = old
        self.assertEqual(r.started, 1)           # a successor was started
        self.assertTrue(sock.closed)              # the full one closed itself
        self.assertEqual(r.latest[SLUG]["ask"], 0.41)  # and kept serving what it had until then
        n_sub = sum(1 for b in sock.sent if b"subscribe" in us.FrameDecoder().feed(b)[0][2])
        self.assertGreater(n_sub, 0)

    def test_no_handover_storm(self):
        r = us.Relay(signer=None)
        self.assertTrue(r.handover(now=1000.0, start=False))
        self.assertFalse(r.handover(now=1030.0, start=False))  # full again within a minute: carry on, no new socket
        self.assertTrue(r.handover(now=1061.0, start=False))
        self.assertEqual(r.handovers, 2)

    def test_run_ends_after_handover_even_if_the_old_socket_errors(self):
        r = us.Relay(signer=None)
        calls = []

        def sess(state):
            calls.append(1)
            state["handed"] = True
            raise ConnectionError("server closed (1001)")
        r._session = sess
        r.run()                                   # must return, not reconnect next to its successor
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
