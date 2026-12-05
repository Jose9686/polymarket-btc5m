"""Summaries of runall.py output. Train = Chicago days <= 2026-11-25, holdout = 2026-11-26 onward (never used to pick)."""
import json
import os
import random
import sys

SPLIT = "2026-11-25"
REBATE = 0.7


def load(d):
    out = {}
    for f in sorted(os.listdir(d)):
        if f.endswith(".json") and f not in ("combos.json", "summary.json"):
            r = json.load(open(os.path.join(d, f)))
            out[r["name"]] = r
    return out


def part(ws, which):
    return [w for w in ws if (w["day"] <= SPLIT) == (which == "train")]


def stats(ws):
    sys_p = [w["by"].get("auto", 0) + w["by"].get("late", 0) for w in ws]
    s2 = [w["by"].get("s2", 0) for w in ws]
    fee = sum(w["fee"] for w in ws)
    days = {}
    for w, p in zip(ws, sys_p):
        days.setdefault(w["day"], []).append(p + w["by"].get("s2", 0))
    dd, worst_day = 0.0, 0.0
    for d, ps in days.items():
        c = peak = 0.0
        for p in ps:
            c += p
            peak = max(peak, c)
            dd = min(dd, c - peak)
        worst_day = min(worst_day, c)
    traded = [p for w, p in zip(ws, sys_p) if w["n"]]
    tot = sum(sys_p) + sum(s2)
    tw = sorted(p for w, p in zip(ws, sys_p) if w["n"])
    k = max(1, len(tw) // 20)
    worst5 = round(sum(tw[:k]) / k, 2) if tw else 0.0
    return {"windows": len(ws), "traded": len(traded), "auto_late": round(sum(sys_p), 2), "s2": round(sum(s2), 2), "total": round(tot, 2),
            "per_window": round(tot / max(1, len(ws)), 3), "fees": round(fee, 2), "total_rebate": round(tot + REBATE * fee, 2),
            "worst_window": round(min(sys_p + [0]), 2), "worst5pct_avg": worst5, "lose20": sum(1 for p in sys_p if p <= -20), "max_daily_dd": round(dd, 2),
            "worst_day": round(worst_day, 2), "bought": round(sum(w["bought"] for w in ws), 0)}


def paired(a, b, which, n=2000, seed=7):
    """Bootstrap 95% range of (b - a) total over the windows of `which`, resampling windows (paired)."""
    A = {w["start"]: w["pnl"] for w in part(a["windows"], which)}
    B = {w["start"]: w["pnl"] for w in part(b["windows"], which)}
    ks = sorted(set(A) & set(B))
    d = [B[k] - A[k] for k in ks]
    rng = random.Random(seed)
    tots = sorted(sum(rng.choice(d) for _ in d) for _ in range(n))
    return round(sum(d), 2), round(tots[int(0.025 * n)], 2), round(tots[int(0.975 * n)], 2)


if __name__ == "__main__":
    runs = load(sys.argv[1])
    base = runs.get("live")
    rows = []
    for name, r in runs.items():
        tr, ho = stats(part(r["windows"], "train")), stats(part(r["windows"], "hold"))
        row = {"name": name, "train": tr, "hold": ho, "refusals": r.get("refusals")}
        if base and name != "live":
            row["d_train"] = paired(base, r, "train")
            row["d_hold"] = paired(base, r, "hold")
        rows.append(row)
    rows.sort(key=lambda x: -x["train"]["total"])
    print(f"{'config':22} {'TRAIN tot':>9} {'dTrain [95%]':>24} {'HOLD tot':>9} {'dHold [95%]':>24} {'worstW':>7} {'DD':>7} {'fees':>7}")
    for x in rows:
        dt = x.get("d_train"); dh = x.get("d_hold")
        f = lambda d: f"{d[0]:+8.2f} [{d[1]:+7.2f},{d[2]:+7.2f}]" if d else ""
        print(f"{x['name']:22} {x['train']['total']:9.2f} {f(dt):>24} {x['hold']['total']:9.2f} {f(dh):>24} "
              f"{min(x['train']['worst_window'], x['hold']['worst_window']):7.2f} {min(x['train']['max_daily_dd'], x['hold']['max_daily_dd']):7.2f} "
              f"{x['train']['fees'] + x['hold']['fees']:7.2f}")
    json.dump(rows, open(os.path.join(sys.argv[1], "summary.json"), "w"), indent=1)
