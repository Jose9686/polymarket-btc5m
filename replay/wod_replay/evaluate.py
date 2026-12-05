"""Variants, metrics, chronological train/holdout, warning signs and the run record for the WOD replay."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import platform
import subprocess
import sys
import time

import numpy as np

import data as D
import engine as E
import features as F

HOLDOUT_SHARE = 0.4


def variants(base):
    """name -> config. Every trading variant keeps the independent hard cap except the two 'unlimited' ones."""
    off = {g: False for g in E.GUARDS}
    live_on = {"chop_pause": True, "chopsell_win": True, "cap80": True, "sd_bar": True, "dwell_hold": False}
    v = {
        "no_trade": dict(base, entry=False, late=False, recover=False, chopsell_win=False, overbuy=False),
        "hold_initial": dict(E.with_guards(base, off), late=False, recover=False, overbuy=False),
        "unguarded": E.with_guards(base, off),
    }
    for g in E.GUARDS:
        v[f"guard_{g}"] = E.with_guards(base, dict(off, **{g: True}))
    v["combined_live"] = E.with_guards(base, live_on)
    v["combined_all"] = E.with_guards(base, {g: True for g in E.GUARDS})
    unl = dict(mg_max=1e9, max_usd=None, hard_cap=None, maxSteps=30)
    v["unlimited_unguarded"] = dict(E.with_guards(base, off), **unl)
    v["unlimited_live"] = dict(E.with_guards(base, live_on), **unl)
    return v


def max_drawdown(pnls):
    peak = cum = dd = 0.0
    for p in pnls:
        cum += p; peak = max(peak, cum); dd = max(dd, peak - cum)
    return dd


def metrics(res, cap=100.0):
    scored = [r for r in res if r["pnl"] is not None]
    traded = [r for r in scored if r["buys"]]
    pn = [r["pnl"] for r in scored]
    tp = [r["pnl"] for r in traded]
    losses = sorted(p for p in tp if p < -1e-9)
    worst = min(traded, key=lambda r: r["pnl"]) if traded else None
    ar = [r["max_at_risk"] for r in traded]
    return {
        "windows_scored": len(scored), "windows_traded": len(traded),
        "net_pnl": round(sum(pn), 2), "fees": round(sum(r["fees"] for r in scored), 2),
        "staked": round(sum(r["staked"] for r in scored), 2),
        "per_window_traded": round(sum(tp) / len(tp), 3) if tp else None,
        "win_rate": round(sum(1 for p in tp if p > 1e-9) / len(tp), 4) if tp else None,
        "max_drawdown": round(max_drawdown(pn), 2),
        "worst_window": {"id": worst["id"], "utc": D._utc(worst["start"]), "pnl": round(worst["pnl"], 2)} if worst else None,
        "loss_distribution": {"n_losing": len(losses), "p50": _pct(losses, 50), "p10": _pct(losses, 10), "p1": _pct(losses, 1),
                              "le_minus_10": sum(1 for p in losses if p <= -10), "le_minus_25": sum(1 for p in losses if p <= -25),
                              "le_minus_50": sum(1 for p in losses if p <= -50), "le_minus_100": sum(1 for p in losses if p <= -100)},
        "buys": sum(r["buys"] for r in scored), "sells": sum(r["sells"] for r in scored),
        "orders": sum(r["orders"] for r in scored), "unfilled_orders": sum(r["unfilled"] for r in scored),
        "partial_fills": sum(r["partials"] for r in scored),
        "exposure": {"max_at_risk": round(max(ar), 2) if ar else 0.0, "p95_at_risk": _pct(sorted(ar), 95),
                     "windows_over_cap": sum(1 for a in ar if a > cap + 0.005), "cap": cap,
                     "hard_cap_cuts": sum(r["cap_breaches"] for r in scored),
                     "largest_wanted_recovery_beyond_max": round(max([r["wanted_beyond_max"] for r in scored], default=0), 2)},
    }


def _pct(xs, q):
    return round(float(np.percentile(xs, q)), 2) if xs else None


def split(res):
    """Chronological: the first 60% of scored windows (by start) train, the last 40% holdout."""
    sc = sorted((r for r in res if r["pnl"] is not None), key=lambda r: r["start"])
    if not sc:
        return [], [], None
    k = int(len(sc) * (1 - HOLDOUT_SHARE))
    cut = sc[k]["start"] if k < len(sc) else None
    return [r for r in res if cut is None or r["start"] < cut], [r for r in res if cut is not None and r["start"] >= cut], cut


def blocked(guard_res, base_res):
    """What a guard changed vs the unguarded strategy on the same windows: losses it avoided, profit it gave up."""
    b = {r["id"]: r for r in base_res if r["pnl"] is not None}
    avoided = forgone = 0.0; n_av = n_fg = 0; big = 0
    for r in guard_res:
        if r["pnl"] is None or r["id"] not in b:
            continue
        d = r["pnl"] - b[r["id"]]["pnl"]
        if d > 0.005:
            avoided += d; n_av += 1
            big += b[r["id"]]["pnl"] <= -25
        elif d < -0.005:
            forgone += -d; n_fg += 1
    return {"losses_avoided": round(avoided, 2), "windows_improved": n_av, "big_losers_improved": big,
            "profit_forgone": round(forgone, 2), "windows_worsened": n_fg, "net_effect": round(avoided - forgone, 2)}


# ---------------------------------------------------------------- warning signs
def window_flag_one(P, prev, scale=1.0):
    """Flags of one prepared window (pre_high_vol filled later, it needs every window's volatility). prev = this
    function's result for the window before, or None."""
    st = [s for s in P.steps if s is not None]
    t4, t1 = 240 * scale, 60 * scale
    both75 = any(s[2] >= 0.75 for s in st if s[0] < t4) and any(1 - s[1] >= 0.75 for s in st if s[0] < t4)
    wc240 = max([s[6] for s in st if s[0] <= t4], default=0)
    wc60 = max([s[6] for s in st if s[0] <= t1], default=0)
    return {"pre_high_vol": None, "pre_prev_window_wcross_ge3": bool(prev and prev["wcross_end"] >= 3),
            "pre_prev_window_doom": bool(prev and prev["in_doom_shape"]),
            "in_first_minute_crossings_ge2": wc60 >= 2, "in_doom_shape": both75 and wc240 >= 2,
            "sig5_at_open": P.pre.get("sig5_at_open"), "wcross_end": max([s[6] for s in st], default=0)}


def finish_flags(flags):
    """Fill pre_high_vol (top decile of volatility at the open across the set)."""
    sig = [f["sig5_at_open"] for f in flags.values() if f["sig5_at_open"]]
    hi = float(np.percentile(sig, 90)) if sig else None
    for f in flags.values():
        f["pre_high_vol"] = bool(hi and f["sig5_at_open"] and f["sig5_at_open"] >= hi)
    return flags


def window_flags(prepared, scale=1.0):
    """Observable BEFORE the window opens (pre_*) and inside it (in_*), per window id. scale stretches the window phases
    (3.0 for Kalshi's 15-minute window: "before 4:00" becomes before 12:00, "first minute" the first 3)."""
    out, prev = {}, None
    for P in sorted(prepared, key=lambda p: p.w.start):
        prev = out[P.w.id] = window_flag_one(P, prev, scale)
    return finish_flags(out)


def warning_signs(res, flags, loss_thr=-20.0):
    traded = [r for r in res if r["pnl"] is not None and r["buys"]]
    big = [r for r in traded if r["pnl"] <= loss_thr]
    keys = [k for k in next(iter(flags.values())) if k.startswith(("pre_", "in_"))] if flags else []
    rows = []
    for k in keys:
        fl = [r for r in traded if flags.get(r["id"], {}).get(k)]
        nf = [r for r in traded if not flags.get(r["id"], {}).get(k)]
        bb = sum(1 for r in big if flags.get(r["id"], {}).get(k))
        base = len(fl) / len(traded) if traded else 0
        share = bb / len(big) if big else 0
        rows.append({"sign": k, "observable": "before the window" if k.startswith("pre_") else "inside the window",
                     "flagged_windows": len(fl), "share_of_all_traded": round(base, 3),
                     "share_of_big_losses": round(share, 3), "lift": round(share / base, 2) if base else None,
                     "mean_pnl_flagged": round(sum(r["pnl"] for r in fl) / len(fl), 2) if fl else None,
                     "mean_pnl_not_flagged": round(sum(r["pnl"] for r in nf) / len(nf), 2) if nf else None})
    worst = sorted(traded, key=lambda r: r["pnl"])[:10]
    top = [{"id": r["id"], "utc": D._utc(r["start"]), "pnl": round(r["pnl"], 2), "winner": r["winner"],
            "max_at_risk": r["max_at_risk"], "first_bet": r["first_bet"],
            "flags": {k: v for k, v in flags.get(r["id"], {}).items()},
            "path": [(e["t"], e["rule"], e["action"], e["side"], e["qty"], e["px"]) for e in r["events"]]} for r in worst]
    return {"loss_threshold": loss_thr, "big_loss_windows": len(big), "signs": rows, "largest_losses": top}


# ---------------------------------------------------------------- live US reference (actual fills, not a replay)
def live_us_reference(extract_path):
    import gzip
    rows = [json.loads(l) for l in gzip.open(extract_path, "rt")]
    res = {r["start"]: r["winner"] for r in rows if r["k"] == "result" and r.get("src") == "us" and r.get("winner")}
    by = {}
    for r in rows:
        if r["k"] != "fill" or r.get("book") != "real" or not r.get("start"):
            continue
        b = by.setdefault(r["start"], {"Up": 0.0, "Down": 0.0, "usd": 0.0, "sold": 0.0, "fee": 0.0, "n": 0})
        q, usd, fee = float(r.get("qty") or 0), float(r.get("usd") or 0), float(r.get("fee") or 0)
        if r.get("action") == "BUY":
            b[r["side"]] += q; b["usd"] += usd
        else:
            b[r["side"]] -= q; b["sold"] += usd
        b["fee"] += fee; b["n"] += 1
    pn = []
    for s, b in sorted(by.items()):
        if s in res:
            pn.append((s, b[res[s]] + b["sold"] - b["usd"] - b["fee"]))
    vals = [p for _, p in pn]
    return {"label": "ACTUAL live Polymarket US fills (journal), settled on the official US outcome. Not a replay.",
            "windows_with_fills": len(by), "windows_settled": len(pn), "net_pnl": round(sum(vals), 2),
            "win_rate": round(sum(1 for v in vals if v > 0) / len(vals), 4) if vals else None,
            "max_drawdown": round(max_drawdown(vals), 2), "worst_window": round(min(vals), 2) if vals else None,
            "first_utc": D._utc(pn[0][0]) if pn else None, "last_utc": D._utc(pn[-1][0]) if pn else None,
            "per_window": pn, "us_outcomes": res}


def replay_vs_live(replay_res, live_per_window):
    """The replay's per-window P&L against the ACTUAL live US P&L on windows both have (calibration, not validation)."""
    lv = dict(live_per_window)
    pairs = [(r["pnl"], lv[r["start"]]) for r in replay_res if r["pnl"] is not None and r["start"] in lv and r["buys"]]
    if len(pairs) < 3:
        return {"windows": len(pairs)}
    a, b = np.array(pairs).T
    worst_live = sorted(pairs, key=lambda x: x[1])[:5]
    return {"windows": len(pairs), "replay_net": round(float(a.sum()), 2), "live_net": round(float(b.sum()), 2),
            "correlation": round(float(np.corrcoef(a, b)[0, 1]), 3) if a.std() and b.std() else None,
            "live_worst_5_vs_replay": [{"live": round(y, 2), "replay": round(x, 2)} for x, y in worst_live],
            "note": "Different venue (US vs International book), live settings that changed during Nov 20-29 (the replay "
                    "holds the Dec 1 settings), real fills and the owner's own bets in the live column. A gap here measures how "
                    "optimistic the replay is, not an edge."}


def venue_disagreement(intl_wins, us_outcomes):
    both = [(w.start, w.winner, us_outcomes[w.start]) for w in intl_wins if w.winner and w.start in us_outcomes]
    dis = [b for b in both if b[1] != b[2]]
    return {"windows_with_both_outcomes": len(both), "outcomes_differ": len(dis),
            "share_differ": round(len(dis) / len(both), 4) if both else None,
            "examples": [{"utc": D._utc(s), "intl": a, "us": b} for s, a, b in dis[:10]]}


# ---------------------------------------------------------------- run record
def git_commit():
    try:
        return subprocess.run(["git", "-C", D.REPO, "rev-parse", "HEAD"], capture_output=True, text=True,
                              timeout=10).stdout.strip() or None
    except Exception:  # noqa: BLE001
        return os.environ.get("RESEARCH_CODE_COMMIT")


def provenance(study, version, inputs, params, started):
    here = os.path.dirname(os.path.abspath(__file__))
    files = sorted(f for f in os.listdir(here) if f.endswith(".py") and not f.startswith("test_"))
    return {"study": study, "dataset_version": version, "inputs": inputs, "code_commit": git_commit() or os.environ.get("RESEARCH_CODE_COMMIT"),
            "replay_code_sha256": {f: D.sha256_file(os.path.join(here, f)) for f in files},
            "strategy_logic": "app/mgauto.py", "strategy_logic_sha256": F.logic_hash(),
            "params": params, "started_utc": D._utc(started), "finished_utc": D._utc(time.time()),
            "host": platform.node(), "python": platform.python_version(), "numpy": np.__version__,
            "command": " ".join(sys.argv)}


def write_run(out, study, prov, report, md):
    ph = hashlib.sha256(json.dumps(prov["params"], sort_keys=True, default=str).encode()).hexdigest()[:6]
    rid = f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{study}-{ph}"
    d = os.path.join(os.path.expanduser(out), rid)
    os.makedirs(d, exist_ok=False)
    report = {"study": study, "provenance": prov, **report}
    json.dump(report, open(os.path.join(d, "report.json"), "w"), indent=1, default=float)
    head = (f"# {study} — run {rid}\n\ndataset `{prov['dataset_version']}` · code `{(prov['code_commit'] or 'unknown')[:10]}`"
            f" · strategy logic sha256 `{prov['strategy_logic_sha256'][:12]}` · {prov['started_utc']} → {prov['finished_utc']}\n\n")
    open(os.path.join(d, "report.md"), "w").write(head + md)
    print(f"RUN_ID={rid}")
    return rid
