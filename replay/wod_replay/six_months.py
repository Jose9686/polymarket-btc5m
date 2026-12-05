#!/usr/bin/env python3
"""Six months of the live Auto (plus S2) on Polymarket International's trade tape, one process per variant
(the owner, 2026-12-02: "I need tick by tick for 6 months ... run this backtest"; "one switch per window and no switches near
the target late in the window are being tested").

    python3 replay/wod_replay/six_months.py run --variant live --tape ~/data/intl6m --binance ~/data/kalshi/binance_1s \
        --settings ~/data/live_settings_20261202.json --out ~/data/runs6m --start 2026-06-01 --end 2026-11-30
    python3 replay/wod_replay/six_months.py report --out ~/data/runs6m --runs ~/data/runs6m

`run` trails the download: a day whose tape file is not there yet is waited for (the fetch writes it atomically). Each
window settled appends one line to <out>/<variant>.jsonl. `report` reads every variant's lines and writes one run folder
(evaluate.write_run format) with the summary and a chronological train / holdout split.

What this is and is not, stated in every report: quotes and fills come from International's TAKER TRADES (nobody kept the
book before 2026-11-19), the strategy trades US whose fee (0.085 q p (1-p)) is charged, BTC is Binance 1-s (shifted onto
the Chainlink target at each open), results are the official Chainlink outcomes. Polymarket US itself has no public
history to replay."""
import argparse
import datetime as dt
import glob
import json
import math
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)


def _days(a, b):
    d, last = dt.date.fromisoformat(a), dt.date.fromisoformat(b)
    while d <= last:
        yield d
        d += dt.timedelta(days=1)


def run(a):
    import kalshi as K
    import live_harness as H
    settings = json.load(open(os.path.expanduser(a.settings)))
    tape, bdir = os.path.expanduser(a.tape), os.path.expanduser(a.binance)
    os.makedirs(os.path.expanduser(a.out), exist_ok=True)
    outf = os.path.join(os.path.expanduser(a.out), f"{a.variant}{'' if a.source == 'tape' else '_' + a.source}.jsonl")
    if os.path.exists(outf):
        sys.exit(f"{outf} exists: a variant is run start to end in one process (its journal carries day to day)")
    sim = H.Sim(settings, start_cash=a.cash, latency_ms=a.latency_ms, participation=a.participation,
                veto=H.VARIANTS[a.variant], step=a.step, s2=not a.no_s2)
    spot, book = None, None
    n_done = 0
    for day in _days(a.start, a.end):
        fn = os.path.join(tape, "trades", f"{day}.jsonl.gz")
        while not os.path.exists(fn):
            time.sleep(30)
        zips = [os.path.join(bdir, f"BTCUSDT-1s-{d}.zip") for d in (day - dt.timedelta(days=1), day)]
        zips = [z for z in zips if os.path.exists(z)]
        btc = K.load_binance_1s(zips)
        lag, lag_table = (H.measure_lag(fn, btc) if a.lag is None else (a.lag, {}))
        idx = H.load_index(os.path.join(tape, "index.jsonl"))
        wins = H.load_tape_day(fn, idx, lag=lag)
        if a.source == "book":   # calibration: the same windows on the recorded book (from 2026-11-19), official ptb/result
            if book is None:
                import data as D
                book = {w.start: w for w in D.load_intl_ticks(os.path.expanduser(a.book))[0]}
            bw = []
            for w in wins:
                b = book.get(w.start)
                if b is not None and b.q_ms:
                    x = H.BookWindow(b)
                    x.ptb, x.winner, x.n_trades = w.ptb, w.winner, w.n_trades
                    bw.append(x)
            if not bw:
                print(f"{day} WARNING: no recorded book window matched (book root {a.book})", flush=True)
            wins = bw
        if spot is None:
            spot = H.Spot(btc)
            sim.start(spot)
        else:
            spot.btc = btc
        t0, o0, e0 = time.time(), len(sim.orders), dict(sim.errors)
        with open(outf, "a") as fh:
            for w in wins:
                k = len(sim.results)
                sim.run_window(w)
                o = [x for x in sim.orders[o0:] if x["start"] == w.start]
                for r in sim.results[k:]:
                    fh.write(json.dumps(dict(r, day=str(day), lag=lag, n_trades=w.n_trades, orders=len(o),
                                             fills=sum(1 for x in o if x["filled"] > 0))) + "\n")
        new_err = {k: v - e0.get(k, 0) for k, v in sim.errors.items() if v != e0.get(k, 0)}
        n_done += len(wins)
        print(f"{day} {a.variant} lag {lag} s {json.dumps(lag_table)} windows {len(wins)} cash {sim.ledger.cash:.2f} orders {len(sim.orders) - o0}"
              f" ({time.time() - t0:.0f} s) {json.dumps(new_err)[:300]}", flush=True)
        sim.orders = sim.orders[-2000:]
        sim.windows = {}
    print(f"DONE {a.variant} windows {n_done} cash {sim.ledger.cash:.2f} min_cash {sim.ledger.min_cash:.2f}", flush=True)
    json.dump({"variant": a.variant, "errors": sim.errors, "cash": sim.ledger.cash, "min_cash": sim.ledger.min_cash,
               "windows": n_done}, open(outf.replace(".jsonl", ".done.json"), "w"), indent=1)


# ============================================================ report
def _stats(rows, key):
    pn = [r[key]["pnl"] for r in rows if r.get(key) and r[key].get("pnl") is not None]
    traded = [p for r, p in zip([r for r in rows if r.get(key) and r[key].get("pnl") is not None], pn) if r[key]["n"] > 0]
    fees = sum(r[key]["fee"] for r in rows if r.get(key))
    usd = sum(r[key]["usd"] for r in rows if r.get(key))
    eq, peak, mdd = 0.0, 0.0, 0.0
    for p in pn:
        eq += p
        peak = max(peak, eq)
        mdd = max(mdd, peak - eq)
    days = {}
    for r in rows:
        if r.get(key) and r[key].get("pnl") is not None:
            days[r["day"]] = days.get(r["day"], 0.0) + r[key]["pnl"]
    dv = sorted(days.values())
    n = len(traded)
    mean = sum(traded) / n if n else 0.0
    sd = math.sqrt(sum((x - mean) ** 2 for x in traded) / (n - 1)) if n > 1 else 0.0
    return {"net": round(sum(pn), 2), "windows_traded": n, "win_rate": round(sum(1 for x in traded if x > 0) / n, 4) if n else None,
            "mean_per_traded_window": round(mean, 4), "t_stat": round(mean / (sd / math.sqrt(n)), 2) if n > 1 and sd > 0 else None,
            "fees": round(fees, 2), "dollars_bought": round(usd, 2), "max_drawdown": round(mdd, 2),
            "worst_window": round(min(traded), 2) if traded else None, "best_window": round(max(traded), 2) if traded else None,
            "losses_over_10": sum(1 for x in traded if x < -10), "losses_over_25": sum(1 for x in traded if x < -25),
            "days": len(dv), "green_days": sum(1 for x in dv if x > 0), "worst_day": round(dv[0], 2) if dv else None,
            "best_day": round(dv[-1], 2) if dv else None}


def report(a):
    import evaluate as V
    out = os.path.expanduser(a.out)
    variants = {}
    for f in sorted(glob.glob(os.path.join(out, "*.jsonl"))):
        name = os.path.basename(f)[:-6]
        variants[name] = [json.loads(x) for x in open(f)]
    if not variants:
        sys.exit("no variant results")
    days = sorted({r["day"] for rows in variants.values() for r in rows})
    cut = days[int(len(days) * 0.7)] if len(days) > 3 else days[-1]
    rep, md = {"variants": {}, "split_day": cut, "days": [days[0], days[-1]], "n_days": len(days)}, []
    md.append(f"Days {days[0]} to {days[-1]} ({len(days)}). Train before {cut}, holdout from {cut} (chronological 70/30).\n")
    md.append("| variant | part | net (cash) | Auto net | S2 net | traded windows | win rate | worst window | max drawdown | green days | worst day | fees |")
    md.append("|---|---|---|---|---|---|---|---|---|---|---|---|")
    for name, rows in variants.items():
        done = os.path.join(out, f"{name}.done.json")
        dn = json.load(open(done)) if os.path.exists(done) else None
        skipped = sum(1 for r in rows if r.get("skipped"))
        rows = [r for r in rows if not r.get("skipped")]
        prev = a.cash
        for r in rows:   # the truth is the cash: Auto's whole-position sells can include S2's shares, so the two split
            m, s2 = r["martingale_all"], r["s2"]  # columns can double count; the combined column is the cash change
            r["combined"] = {"pnl": round(r["cash"] - prev, 4), "fee": m["fee"] + s2["fee"], "usd": m["usd"] + s2["usd"],
                             "n": m["n"] + s2["n"]}
            prev = r["cash"]
        parts = {"all": rows, "train": [r for r in rows if r["day"] < cut], "holdout": [r for r in rows if r["day"] >= cut]}
        rep["variants"][name] = {"complete": dn is not None, "errors": (dn or {}).get("errors"), "skipped_windows": skipped,
                                 "windows": len(rows), "end_cash": rows[-1]["cash"] if rows else None,
                                 **{p: {"combined": _stats(rr, "combined"), "auto": _stats(rr, "martingale_all"), "s2": _stats(rr, "s2")}
                                    for p, rr in parts.items()}}
        for p, rr in parts.items():
            sc, sa, ss = _stats(rr, "combined"), _stats(rr, "martingale_all"), _stats(rr, "s2")
            md.append(f"| {name} | {p} | {sc['net']:+.2f} | {sa['net']:+.2f} | {ss['net']:+.2f} | {sc['windows_traded']} | "
                      f"{sc['win_rate']} | {sc['worst_window']} | {sc['max_drawdown']} | {sc['green_days']}/{sc['days']} | "
                      f"{sc['worst_day']} | {sc['fees']:.2f} |")
    md.append("\nLimits: quotes and fills are International taker trades (no book before 2026-11-19); a fill needs a real print at "
              "or inside our limit in the second after arrival, at most half its size; US fee charged; BTC is Binance 1-s shifted onto "
              "the Chainlink target at each open; results are the official Chainlink outcomes. Polymarket US has no public history.")
    params = {k: v for k, v in vars(a).items() if k != "func"}
    prov = V.provenance("wod_sixmonth", f"intl-tape-{days[0]}..{days[-1]}", {"results": out}, params, time.time())
    return V.write_run(os.path.expanduser(a.runs), "wod_sixmonth", prov, rep, "\n".join(md) + "\n")


def months(a):
    """Every month fresh at the start cash (<months>/<YYYY-MM>/<variant>.jsonl): one table per variant, plus the
    continuous run from the first day (<continuous>/<variant>.jsonl) for how long the account lasted."""
    import evaluate as V
    root = os.path.expanduser(a.months)
    rep, md = {"months": {}, "continuous": {}}, []
    ms = sorted(d for d in os.listdir(root) if os.path.isdir(os.path.join(root, d)))
    names = sorted({os.path.basename(f)[:-6] for m in ms for f in glob.glob(os.path.join(root, m, "*.jsonl"))})
    md.append("Each month starts fresh at $%.0f with the live settings of 2026-12-02. Net is the change in cash (Auto + S2, fees "
              "paid). Months marked * did not finish.\n" % a.cash)
    md.append("| variant | " + " | ".join(ms) + " | total | months green | worst day | worst window | fees |")
    md.append("|---|" + "---|" * (len(ms) + 5))
    for name in names:
        cells, tot, green, worst_day, worst_win, fees = [], 0.0, 0, 0.0, 0.0, 0.0
        rep["months"][name] = {}
        for m in ms:
            f = os.path.join(root, m, f"{name}.jsonl")
            if not os.path.exists(f):
                cells.append("—")
                continue
            rows = [json.loads(x) for x in open(f)]
            rows = [r for r in rows if not r.get("skipped")]
            prev = a.cash
            for r in rows:
                m2, s2 = r["martingale_all"], r["s2"]
                r["combined"] = {"pnl": round(r["cash"] - prev, 4), "fee": m2["fee"] + s2["fee"], "usd": m2["usd"] + s2["usd"],
                                 "n": m2["n"] + s2["n"]}
                prev = r["cash"]
            st = _stats(rows, "combined")
            done = os.path.exists(os.path.join(root, m, f"{name}.done.json"))
            rep["months"][name][m] = dict(st, complete=done, end_cash=rows[-1]["cash"] if rows else None,
                                         skipped=sum(1 for x in open(f) if '"skipped"' in x))
            cells.append(f"{st['net']:+.0f}{'' if done else '*'}")
            tot += st["net"]; green += st["net"] > 0; fees += st["fees"]
            worst_day = min(worst_day, st["worst_day"] or 0); worst_win = min(worst_win, st["worst_window"] or 0)
        md.append(f"| {name} | " + " | ".join(cells) + f" | {tot:+.0f} | {green}/{len(ms)} | {worst_day:.0f} | {worst_win:.0f} | {fees:.0f} |")
        rep["months"][name]["total"] = round(tot, 2)
    if a.continuous:
        md.append("\nContinuous run from the first day, one account carried day to day:\n")
        md.append("| variant | balance end of June | first day under $100 | first day at or below $0 | last day | balance |")
        md.append("|---|---|---|---|---|---|")
        for name in names:
            f = os.path.join(os.path.expanduser(a.continuous), f"{name}.jsonl")
            if not os.path.exists(f):
                continue
            d = {}
            for x in open(f):
                r = json.loads(x)
                if "cash" in r:
                    d[r["day"]] = r["cash"]
            days = sorted(d)
            june = [x for x in days if x[5:7] == "06"]
            u100 = next((x for x in days if d[x] < 100), None)
            u0 = next((x for x in days if d[x] <= 0), None)
            rep["continuous"][name] = {"end_june": d[june[-1]] if june else None, "under_100": u100, "at_or_below_0": u0,
                                       "last_day": days[-1], "last_cash": d[days[-1]]}
            md.append(f"| {name} | {d[june[-1]]:.0f} | {u100} | {u0} | {days[-1]} | {d[days[-1]]:.0f} |")
    if a.notes:
        md.append("\n" + open(os.path.expanduser(a.notes)).read())
    params = {k: v for k, v in vars(a).items() if k != "func"}
    prov = V.provenance("wod_sixmonth", f"intl-tape-{ms[0]}..{ms[-1]}", {"months": root, "continuous": a.continuous}, params,
                        time.time())
    return V.write_run(os.path.expanduser(a.runs), "wod_sixmonth", prov, rep, "\n".join(md) + "\n")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(required=True)
    r = sub.add_parser("run")
    r.add_argument("--variant", required=True)
    r.add_argument("--tape", required=True); r.add_argument("--binance", required=True)
    r.add_argument("--settings", required=True); r.add_argument("--out", required=True)
    r.add_argument("--start", required=True); r.add_argument("--end", required=True)
    r.add_argument("--cash", type=float, default=384.0); r.add_argument("--latency-ms", type=int, default=500)
    r.add_argument("--participation", type=float, default=0.5); r.add_argument("--step", type=float, default=0.5)
    r.add_argument("--no-s2", action="store_true")
    r.add_argument("--lag", type=int, default=None, help="tape lag in s; default: measured per day (measure_lag)")
    r.add_argument("--source", choices=("tape", "book"), default="tape")
    r.add_argument("--book", required=False, help="poly5m-ticks root, for --source book")
    r.set_defaults(func=run)
    p = sub.add_parser("report")
    p.add_argument("--out", required=True); p.add_argument("--runs", required=True)
    p.add_argument("--cash", type=float, default=384.0)
    p.set_defaults(func=report)
    q = sub.add_parser("months")
    q.add_argument("--months", required=True); q.add_argument("--runs", required=True)
    q.add_argument("--continuous"); q.add_argument("--notes"); q.add_argument("--cash", type=float, default=384.0)
    q.set_defaults(func=months)
    a = ap.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
