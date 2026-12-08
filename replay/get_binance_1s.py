#!/usr/bin/env python3
"""Download Binance BTCUSDT 1-second klines (public, no key) for the backtest, one checksummed zip per day.

    python3 replay/get_binance_1s.py --start 2026-12-01 --end 2026-12-07 --out ~/data/binance_1s
"""
import argparse
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "wod_replay"))
import kalshi as K  # noqa: E402  (fetch_binance lives there)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--start", required=True); ap.add_argument("--end", required=True); ap.add_argument("--out", required=True)
    a = ap.parse_args()
    got, missing = K.fetch_binance(os.path.expanduser(a.out), dt.date.fromisoformat(a.start), dt.date.fromisoformat(a.end))
    print(f"{len(got)} days in {a.out}")
    for d, why in missing:
        print(f"missing {d}: {why}")
    sys.exit(1 if missing else 0)


if __name__ == "__main__":
    main()
