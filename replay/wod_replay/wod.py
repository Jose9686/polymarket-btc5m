#!/usr/bin/env python3
"""wod.py — historical Window of Doom (WOD) replay of the live server Auto, research only (issue #517).

    python3 replay/wod_replay/wod.py fetch   --data ~/research-lab/wod_data        # git branches -> local files
    python3 replay/wod_replay/wod.py catalog --data DIR --out RUNS                  # coverage audit -> run folder
    python3 replay/wod_replay/wod.py run     --data DIR --out RUNS [--latency-ms 500 --fill top --half-spread 0.01]

No network except `fetch` (git only), no key, no order path, nothing is deployed. Each command writes one run folder
(<out>/<run_id>/report.json + report.md) in the btc5m_lab format, so the BTC Research MCP lists and serves it.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import pickle
import subprocess
import sys
import tarfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import data as D  # noqa: E402
import engine as E  # noqa: E402
import evaluate as V  # noqa: E402
import features as F  # noqa: E402

BRANCHES = {"poly5m-ticks": "poly5m-ticks", "diag/btc5m-data-20261030": "btc5m_data/poly_us_history.jsonl.gz",
            "diag/wod-live-extract-20261201": "wod_live_extract.jsonl.gz"}


def paths(data):
    data = os.path.expanduser(data)
    return {"ticks": os.path.join(data, "poly5m-ticks"), "us_history": os.path.join(data, "poly_us_history.jsonl.gz"),
            "live": os.path.join(data, "wod_live_extract.jsonl.gz"),
            "us_quotes": sorted(glob.glob(os.path.join(D.REPO_DATA, "poly_us_quotes_*.jsonl.gz"))),
            "intl_minute": os.path.join(D.REPO_DATA, "btc5m_odds.csv.gz"),
            "btc_1m": sorted(glob.glob(os.path.join(D.REPO_DATA, "btc_1m_*.csv.gz"))),
            "cache": os.path.join(data, "cache")}


def cmd_fetch(a):
    """Copy the three git-published inputs into --data (read-only git fetches; nothing is pushed)."""
    p = paths(a.data)
    os.makedirs(os.path.expanduser(a.data), exist_ok=True)
    for br, what in BRANCHES.items():
        subprocess.run(["git", "-C", D.REPO, "fetch", "-q", "--depth", "1", a.remote, br], check=True)
        if what == "poly5m-ticks":
            os.makedirs(p["ticks"], exist_ok=True)
            arc = subprocess.run(["git", "-C", D.REPO, "archive", "FETCH_HEAD"], check=True, capture_output=True).stdout
            import io
            with tarfile.open(fileobj=io.BytesIO(arc)) as tf:
                tf.extractall(p["ticks"], filter="data")
        else:
            blob = subprocess.run(["git", "-C", D.REPO, "show", f"FETCH_HEAD:{what}"], check=True, capture_output=True).stdout
            open(os.path.join(os.path.expanduser(a.data), os.path.basename(what)), "wb").write(blob)
        print(f"fetched {br}")


def input_files(p):
    fs = sorted(glob.glob(os.path.join(p["ticks"], "data", "*", "*.jsonl.gz")))
    for k in ("us_history", "live", "intl_minute"):
        if os.path.exists(p[k]):
            fs.append(p[k])
    return fs + p["us_quotes"] + p["btc_1m"]


def load_all(p):
    t0 = time.time()
    tick_wins, cb, cl, tinfo = D.load_intl_ticks(p["ticks"])
    usq, _ = D.load_us_quotes(p["us_quotes"]) if p["us_quotes"] else ([], [])
    usm = D.load_us_minute(p["us_history"]) if os.path.exists(p["us_history"]) else []
    im = D.load_intl_minute(p["intl_minute"])
    b1 = D.load_btc_1m(p["btc_1m"])
    print(f"loaded in {time.time() - t0:.0f} s: intl ticks {len(tick_wins)}, us 2s {len(usq)}, us minute {len(usm)}, "
          f"intl minute {len(im)}", flush=True)
    return tick_wins, cb, tinfo, usq, usm, im, b1


INVENTORY = os.path.join(HERE, "inventory_20261201.json")


def catalog(p, tick_wins, tinfo, usq, usm, im, live):
    au = {}
    per_tick = {}
    for name, ws in (("intl_ticks", tick_wins), ("us_quotes_2s", usq), ("us_minute", usm), ("intl_minute", im)):
        au[name], per = D.audit_windows(ws)
        if name == "intl_ticks":
            per_tick = per
    au["intl_ticks"]["chainlink_silences_over_60s"] = [{"from_utc": D._utc(s), "seconds": g} for s, g in tinfo["chainlink_gaps_s"]]
    au["intl_ticks"]["coinbase_silences_over_60s"] = [{"from_utc": D._utc(s), "seconds": g} for s, g in tinfo["coinbase_gaps_s"]]
    au["intl_ticks"]["windows_without_chainlink_strike"] = sum(1 for w in tick_wins if w.strike_src != "chainlink")
    au["intl_ticks"]["windows_without_any_strike"] = sum(1 for w in tick_wins if not w.strike)
    au["intl_ticks"]["bad_lines"] = tinfo["bad_lines"]
    us_out = {}
    if live:
        import gzip
        rows = [json.loads(x) for x in gzip.open(live, "rt")]
        res = [r for r in rows if r["k"] == "result" and r.get("src") == "us"]
        us_out = {"dataset": "us_outcomes_journal", "venue": "us", "rows": len(res),
                  "first_start_utc": D._utc(min(r["start"] for r in res)), "last_start_utc": D._utc(max(r["start"] for r in res)),
                  "source": "the server ~/desk-ui-cache/journal.jsonl ev=result src=us (official US resolution), sanitized "
                            "extract on branch diag/wod-live-extract-20261201",
                  "note": "outcomes only for windows the live desk watched; the US book itself was not recorded in this period"}
    inv = json.load(open(INVENTORY)) if os.path.exists(INVENTORY) else {}
    return {"datasets": au, "us_outcomes": us_out, "eighty_cent_filter": D.eighty_cent_filter_finding(),
            "server_inventory": inv, "settlement_rules": D.SETTLEMENT, "fees": {k: {"coef": D.FEE[k], "source": D.FEE_SRC[k]} for k in D.FEE},
            "tick_window_coverage": per_tick}


def cmd_catalog(a):
    started = time.time()
    p = paths(a.data)
    tick_wins, cb, tinfo, usq, usm, im, b1 = load_all(p)
    cat = catalog(p, tick_wins, tinfo, usq, usm, im, p["live"] if os.path.exists(p["live"]) else None)
    version, inputs = D.dataset_version(input_files(p))
    prov = V.provenance("wod_catalog", version, inputs, {"stale_ms": D.STALE_MS, "strike_max_ms": D.STRIKE_MAX_MS}, started)
    md = catalog_md(cat)
    cat.pop("tick_window_coverage")
    return V.write_run(a.out, "wod_catalog", prov, {"headline": headline_catalog(cat), **cat}, md)


def headline_catalog(cat):
    t = cat["datasets"]["intl_ticks"]
    return (f"WOD data: {t['windows']} international tick windows {t['first_start_utc'][:10]}..{t['last_start_utc'][:10]} "
            f"(median quote gap {t['quote_interarrival_ms']['median']:.0f} ms); US has no tick book, only "
            f"{cat['datasets']['us_quotes_2s']['windows']} 2-s windows without outcomes; six months exist only as minute prices.")


def catalog_md(cat):
    L = ["## Datasets (venues kept separate)", "", "| dataset | venue | resolution | windows | span | official outcome | "
         "median quote gap ms | p99 gap ms | windows reaching 295 s | windows with a gap over the stale limit |", "|---|---|---|---|---|---|---|---|---|---|"]
    for k, d in cat["datasets"].items():
        if not d.get("windows"):
            continue
        L.append(f"| {k} | {d['venue']} | {d['resolution']} | {d['windows']:,} | {d['first_start_utc'][:16]} .. {d['last_start_utc'][:16]} | "
                 f"{d['with_official_outcome']:,} | {d['quote_interarrival_ms']['median']:.0f} | {d['quote_interarrival_ms']['p99']:.0f} | "
                 f"{d['windows_reaching_295s']:,} | {d['windows_with_quote_gap_over_stale_limit']:,} ({d['stale_limit_ms']/1000:.0f} s) |")
    t = cat["datasets"]["intl_ticks"]
    L += ["", f"International ticks: decision-grid coverage {t.get('decision_grid_coverage')}; windows without a Chainlink strike "
          f"{t['windows_without_chainlink_strike']}; Chainlink silences over 60 s: {len(t['chainlink_silences_over_60s'])} "
          f"(longest {max([g['seconds'] for g in t['chainlink_silences_over_60s']], default=0):,} s)."]
    if cat.get("us_outcomes"):
        u = cat["us_outcomes"]
        L += ["", f"US official outcomes from the live journal: {u['rows']:,} windows {u['first_start_utc'][:16]} .. {u['last_start_utc'][:16]}. {u['note']}."]
    e = cat["eighty_cent_filter"]
    L += ["", "## The 80c collector", "", e["finding"], "", "Lines: " + "; ".join(f"`{e['file']}:{n}` `{s}`" for n, s in e["lines"]),
          "", e["consequence"]]
    if cat.get("server_inventory"):
        L += ["", "## Server inventory (read-only, 2026-12-01)", "", "```", json.dumps(cat["server_inventory"], indent=1)[:4000], "```"]
    return "\n".join(L) + "\n"


# ---------------------------------------------------------------- replay
def prepare_cached(p, key, wins, btc, **kw):
    os.makedirs(p["cache"], exist_ok=True)
    fn = os.path.join(p["cache"], f"prep-{key}.pkl")
    if os.path.exists(fn):
        try:
            return pickle.load(open(fn, "rb"))
        except Exception:  # noqa: BLE001
            pass
    t0 = time.time()
    out = []
    for i, w in enumerate(wins):
        out.append(F.prepare(w, btc, **kw))
        if i and i % 200 == 0:
            print(f"  prepared {i}/{len(wins)} ({time.time() - t0:.0f} s)", flush=True)
    for P in out:
        P._adv = {}
    pickle.dump(out, open(fn, "wb"))
    return out


def tiers(tick_wins, per_cov, prepared_ok):
    exact, approx, excluded = [], [], {"no_official_outcome": 0, "no_strike_at_all": 0, "quote_coverage_lt_50pct": 0}
    for w in tick_wins:
        cov = per_cov.get(w.id, {}).get("coverage") or 0
        if not w.winner:
            excluded["no_official_outcome"] += 1
        elif not w.strike:
            excluded["no_strike_at_all"] += 1
        elif cov < 0.5:
            excluded["quote_coverage_lt_50pct"] += 1
        elif cov >= 0.95 and w.strike_src == "chainlink":
            exact.append(w)
        else:
            approx.append(w)
    return exact, approx, excluded


def run_variants(prepared, cfgs):
    return {name: E.replay(prepared, cfg) for name, cfg in cfgs.items()}


def summarize(results, cfgs, cap):
    out = {}
    for name, res in results.items():
        tr, ho, cut = V.split(res)
        out[name] = {"config_hash": E.config_hash(cfgs[name]), "all": V.metrics(res, cap), "train": V.metrics(tr, cap),
                     "holdout": V.metrics(ho, cap), "holdout_from_utc": D._utc(cut) if cut else None}
    base = results.get("unguarded")
    if base:
        for name, res in results.items():
            if name.startswith("guard_") or name.startswith("combined"):
                _, ho_b, _ = V.split(base)
                _, ho_g, _ = V.split(res)
                out[name]["blocked_vs_unguarded"] = {"all": V.blocked(res, base), "holdout": V.blocked(ho_g, ho_b)}
    return out


def cmd_run(a):
    started = time.time()
    p = paths(a.data)
    tick_wins, cb, tinfo, usq, usm, im, b1 = load_all(p)
    version, inputs = D.dataset_version(input_files(p))
    _, per_cov = D.audit_windows(tick_wins)
    exact, approx, excluded = tiers(tick_wins, per_cov, None)
    base = dict(E.LIVE, latency_ms=a.latency_ms, fill_model=a.fill, participation=a.participation, hard_cap=a.hard_cap)
    cfgs = V.variants(base)
    fkey = F.logic_hash()[:8] + D.sha256_file(os.path.join(HERE, "features.py"))[:8] + version[-8:]
    print(f"tiers: exact {len(exact)}, approx {len(approx)}, excluded {excluded}", flush=True)
    P_exact = prepare_cached(p, f"exact-{fkey}", exact, cb)
    P_approx = prepare_cached(p, f"approx-{fkey}", approx, cb)
    report = {"dataset_version": version, "tiers": {
        "exact_tick": {"label": "EXACT TICK-LEVEL REPLAY: Polymarket International top of book at every change (ms), Coinbase "
                                "ticks, Chainlink strike, Gamma outcome, >= 95% of the 0.25-s decision grid has a live quote "
                                "(unchanged <= 30 s) and BTC tick < 5 s old",
                       "venue": "intl", "windows": len(exact)},
        "approx_tick": {"label": "APPROXIMATE TICK REPLAY: tick data with gaps (50-95% of the decision grid live) or a Coinbase "
                                 "PROXY strike while the Chainlink feed was silent; steps without a live quote are skipped",
                        "venue": "intl", "windows": len(approx)},
        "excluded": excluded}}
    report["base_config"] = base
    report["variants"] = {k: {"config_hash": E.config_hash(c), "config": c} for k, c in cfgs.items()}
    t0 = time.time()
    R_exact = run_variants(P_exact, cfgs)
    report["exact_tick"] = summarize(R_exact, cfgs, a.hard_cap)
    print(f"exact tier replayed in {time.time() - t0:.0f} s", flush=True)
    R_approx = run_variants(P_approx, {k: cfgs[k] for k in ("no_trade", "hold_initial", "unguarded", "combined_live", "unlimited_live")})
    report["approx_tick"] = summarize(R_approx, cfgs, a.hard_cap)
    # sensitivity on the exact tier
    sens = {}
    for lab, kw in (("latency_1000ms", {"latency_ms": 1000}), ("latency_2000ms", {"latency_ms": 2000}),
                    ("fill_flow_50pct", {"fill_model": "flow", "participation": 0.5}), ("slip_1c", {"slip": 0.01})):
        cs = {k: dict(cfgs[k], **kw) for k in ("unguarded", "combined_live")}
        rs = run_variants(P_exact, cs)
        sens[lab] = {k: {"config_hash": E.config_hash(cs[k]), "all": V.metrics(rs[k], a.hard_cap),
                         "holdout": V.metrics(V.split(rs[k])[1], a.hard_cap)} for k in cs}
    report["sensitivity_exact_tick"] = sens
    # warning signs and the largest losses
    flags = V.window_flags(P_exact)
    report["warning_signs"] = {k: V.warning_signs(R_exact[k], flags) for k in ("combined_live", "unguarded", "unlimited_live")}
    # live US reference and the venue difference
    if os.path.exists(p["live"]):
        live = V.live_us_reference(p["live"])
        report["venue_outcome_disagreement"] = V.venue_disagreement(tick_wins, live.pop("us_outcomes"))
        report["replay_vs_live_same_windows"] = V.replay_vs_live(R_exact["combined_live"], live.pop("per_window"))
        report["live_us_reference"] = live
    # lower-resolution approximations (six months of minute prices, international; US minute history with US outcomes)
    approx_cfgs = {k: dict(cfgs[k], latency_ms=0) for k in ("no_trade", "hold_initial", "unguarded", "combined_live", "unlimited_live")}
    for name, ws, btc in (("approx_minute_intl", [w for w in im if w.winner and w.q_ms], b1),
                          ("approx_minute_us", [w for w in usm if w.winner and len(w.q_ms) >= 4], b1)):
        for w in ws:
            if w.dataset == "intl_minute":        # CLOB price history is one price: an ASSUMED spread around it
                w.bid = [max(0.001, x - a.half_spread) for x in w.bid]
                w.ask = [min(0.999, x + a.half_spread) for x in w.ask]
        ws = [w for w in ws if btc.candles_between(w.start - 3700, w.start)]
        Pm = prepare_cached(p, f"{name}-{fkey}-{a.half_spread}", ws, btc, step=60.0, approx_minute=True)
        Rm = run_variants(Pm, approx_cfgs)
        report[name] = {"label": ("APPROXIMATION, NOT A TICK REPLAY: one price per minute (" +
                                  ("CLOB price history with an assumed +/- %.3f spread" % a.half_spread if "intl" in name else
                                   "Polymarket US minute prices read as Up ask / 1 - Down price") +
                                  "), decisions only at t = 60, 120, 180, 240 s, fills at the same minute's price. The 60-s chop "
                                  "pause cannot see sub-minute crossings, the 10-s Wait and 0.25-s loop cannot be reproduced. "
                                  "Use for direction and tail size only."),
                        "windows": len(Pm), "results": summarize(Rm, approx_cfgs, a.hard_cap)}
    params = {"latency_ms": a.latency_ms, "fill": a.fill, "participation": a.participation, "hard_cap": a.hard_cap,
              "half_spread_minute": a.half_spread, "holdout_share": V.HOLDOUT_SHARE, "base_config_hash": E.config_hash(base)}
    prov = V.provenance("wod_replay", version, inputs, params, started)
    report["headline"] = headline_run(report)
    report["limitations"] = LIMITATIONS
    return V.write_run(a.out, "wod_replay", prov, report, run_md(report))


LIMITATIONS = [
    "No full six-month TICK replay is possible: tick-level Polymarket books exist only from 2026-11-19 (branch poly5m-ticks, "
    "14-day rolling) and the full-depth originals only on a second box, whose disk is full. Six months exist only as "
    "one price per minute (approximation tier).",
    "The live strategy trades Polymarket US, but no US order book was recorded in the tick period; the exact replay runs the "
    "same logic on the International book and settles on the International outcome. US and International outcomes differ "
    "on a measured share of windows (venue_outcome_disagreement), so the replay is a proxy for the US result, not a copy.",
    "The thin tick export has top of book without sizes: the default fill model fills the whole order when the price is "
    "inside the limit (measured live US full-fill rate 85.4% of 5,390 buys); the 'flow' sensitivity caps fills by printed "
    "taker volume.",
    "International fee 0.07 x p x (1-p) is the lab's assumption; US 0.085 is measured on real fills.",
    "The guards were designed on replays of these same Nov 19-29 tick windows (#503-#515), so the holdout is chronological "
    "but NOT independent of the guard design. The minute tier (Apr 30 - Oct 30) predates the guards.",
    "The 80c-filtered trades archive (scripts/poly5m_data.py) was not used; recovering sub-80c prints needs a re-fetch "
    "from a box with internet.",
    "Live settings are those of 2026-12-01 (start/goal $4.37 scaled by balance, Max $60); the live desk rescales them "
    "every window by balance, the replay holds them fixed. Overbuy and the late-favourite daily halt are reproduced; "
    "auto-tune (autotune.py re-picks Wait/Hold every 5 windows) is NOT reproduced.",
]


def headline_run(r):
    e = r["exact_tick"]
    c, u, h = e["combined_live"]["holdout"], e["unguarded"]["holdout"], e["hold_initial"]["holdout"]
    return (f"Exact tick replay, {r['tiers']['exact_tick']['windows']} International windows: holdout net combined guards "
            f"${c['net_pnl']:+.2f} (worst {c['worst_window']['pnl'] if c['worst_window'] else 0:+.2f}), unguarded ${u['net_pnl']:+.2f}, "
            f"hold-initial ${h['net_pnl']:+.2f}, no-trade $0.00. Not a six-month replay: six months exist only as minute prices.")


def run_md(r):
    L = [r["headline"], "", "## Tiers", ""]
    for k, v in r["tiers"].items():
        L.append(f"- **{k}**: {v}")
    L += ["", "## Exact tick replay (International book, official International outcome)", "",
          "| variant | config | holdout net $ | train net $ | fees $ | win rate | max DD $ | worst window $ | big losses <= -$25 | max at risk $ | hard-cap cuts | windows traded |",
          "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for k, v in r["exact_tick"].items():
        h, t = v["holdout"], v["train"]
        L.append(f"| {k} | `{v['config_hash']}` | {h['net_pnl']:+.2f} | {t['net_pnl']:+.2f} | {h['fees']:.2f} | {h['win_rate']} | "
                 f"{h['max_drawdown']:.2f} | {h['worst_window']['pnl'] if h['worst_window'] else '-'} | {h['loss_distribution']['le_minus_25']} | "
                 f"{h['exposure']['max_at_risk']} | {h['exposure']['hard_cap_cuts']} | {h['windows_traded']} |")
    L += ["", "Holdout starts " + str(r["exact_tick"]["combined_live"]["holdout_from_utc"]) + ".", "",
          "## What each guard blocked (vs unguarded, holdout)", "", "| guard | losses avoided $ | windows improved | big losers improved | profit forgone $ | windows worsened | net $ |", "|---|---|---|---|---|---|---|"]
    for k, v in r["exact_tick"].items():
        b = v.get("blocked_vs_unguarded", {}).get("holdout")
        if b:
            L.append(f"| {k} | {b['losses_avoided']} | {b['windows_improved']} | {b['big_losers_improved']} | {b['profit_forgone']} | {b['windows_worsened']} | {b['net_effect']:+.2f} |")
    L += ["", "## Exposure: what unlimited recovery would have needed", ""]
    for k in ("unlimited_unguarded", "unlimited_live"):
        x = r["exact_tick"][k]["all"]
        L.append(f"- {k}: max at risk ${x['exposure']['max_at_risk']}, p95 ${x['exposure']['p95_at_risk']}, windows over the "
                 f"${x['exposure']['cap']:.0f} cap {x['exposure']['windows_over_cap']}, net ${x['net_pnl']:+.2f}, worst {x['worst_window']['pnl'] if x['worst_window'] else '-'}")
    L += ["", "## Sensitivity (exact tier)", "", "| case | variant | holdout net $ | all net $ | worst $ |", "|---|---|---|---|---|"]
    for lab, d in r["sensitivity_exact_tick"].items():
        for k, v in d.items():
            L.append(f"| {lab} | {k} | {v['holdout']['net_pnl']:+.2f} | {v['all']['net_pnl']:+.2f} | {v['all']['worst_window']['pnl'] if v['all']['worst_window'] else '-'} |")
    ws = r["warning_signs"]["combined_live"]
    L += ["", f"## Warning signs (combined guards; big loss = window <= ${ws['loss_threshold']:.0f}, {ws['big_loss_windows']} windows)", "",
          "| sign | observable | flagged | share of all traded | share of big losses | lift | mean $ flagged | mean $ not |", "|---|---|---|---|---|---|---|---|"]
    for s in ws["signs"]:
        L.append(f"| {s['sign']} | {s['observable']} | {s['flagged_windows']} | {s['share_of_all_traded']} | {s['share_of_big_losses']} | {s['lift']} | {s['mean_pnl_flagged']} | {s['mean_pnl_not_flagged']} |")
    L += ["", "### Largest-loss windows (combined guards)", ""]
    for x in ws["largest_losses"]:
        fl = ", ".join(k for k, v in x["flags"].items() if v is True)
        L.append(f"- {x['utc']} ({x['id']}) {x['pnl']:+.2f}, winner {x['winner']}, max at risk ${x['max_at_risk']}; flags: {fl or 'none'}; path: "
                 + "; ".join(f"{t:.1f}s {rule} {act} {sd} {q}@{px}" for t, rule, act, sd, q, px in x["path"][:8]))
    if r.get("live_us_reference"):
        lv = r["live_us_reference"]
        L += ["", "## Live reference (actual US fills, not a replay)", "", f"{lv['label']} {lv['windows_settled']} windows "
              f"{lv['first_utc']} .. {lv['last_utc']}: net ${lv['net_pnl']:+.2f}, win rate {lv['win_rate']}, max DD ${lv['max_drawdown']}, worst ${lv['worst_window']}."]
        rv = r.get("replay_vs_live_same_windows") or {}
        if rv.get("windows"):
            L.append(f"On the {rv['windows']} exact-tier windows the live desk also traded: replay (combined guards, International book) "
                     f"${rv['replay_net']:+.2f} vs ACTUAL live US ${rv['live_net']:+.2f}; per-window correlation {rv['correlation']}. "
                     f"{rv['note']}")
        vd = r["venue_outcome_disagreement"]
        L.append(f"International vs US official outcome differ on {vd['outcomes_differ']} of {vd['windows_with_both_outcomes']} shared windows ({vd['share_differ']}).")
    for name in ("approx_minute_intl", "approx_minute_us"):
        if name in r:
            L += ["", f"## {name} ({r[name]['windows']:,} windows)", "", r[name]["label"], "",
                  "| variant | holdout net $ | train net $ | worst $ | max DD $ | windows traded |", "|---|---|---|---|---|---|"]
            for k, v in r[name]["results"].items():
                h, t = v["holdout"], v["train"]
                L.append(f"| {k} | {h['net_pnl']:+.2f} | {t['net_pnl']:+.2f} | {v['all']['worst_window']['pnl'] if v['all']['worst_window'] else '-'} | {v['all']['max_drawdown']} | {v['all']['windows_traded']} |")
    L += ["", "## Limitations", ""] + [f"- {x}" for x in r["limitations"]]
    return "\n".join(L) + "\n"


# ============================================================ Kalshi KXBTC15M (a separate venue, never mixed)
KALSHI_LIMITATIONS = [
    "Kalshi tick quotes exist only from 2026-10-05 (scripts/kalshi_ticks.py started then); no six-month Kalshi tick replay. "
    "Before that Kalshi's API has 1-minute candles only.",
    "The strategy is a 5-minute Polymarket strategy PORTED to 15 minutes: window phases x3, reaction times in real seconds, "
    "cent and bps thresholds as live (kalshi.py docstring). The advisor that picks the first bet was fitted on Polymarket "
    "5-minute windows and is called on a scaled clock; it was never fitted on Kalshi. Nothing here was ever traded on Kalshi.",
    "BTC spot is Binance BTCUSDT 1-second klines moved onto Kalshi's target scale at the open (the strike minus the spot's "
    "60-s average before the open). Kalshi settles on CF Benchmarks' BRTI, not Binance: the basis can drift inside a window.",
    "The first ~1 minute of most windows has no recorded Kalshi book (the tick recorder subscribed new windows once a "
    "minute; median first quote 57 s after the open): the replay makes no decision there, where live would have.",
    "Days with tick holes (Nov 11-16 mostly missing, partial Oct 5, Nov 15-16, Dec 1) contribute only their recorded windows.",
    "Fills take the recorded touch and its displayed size on arrival; queue position and hidden size are unknown.",
    "Kalshi's own live bot on KXBTC15M ran a different strategy (the cushion rules), so there is no live reference for "
    "this strategy on Kalshi.",
]


def kalshi_inputs(root):
    ticks = sorted(glob.glob(os.path.join(root, "ticks", "**", "*.jsonl*"), recursive=True))
    settled = sorted(glob.glob(os.path.join(root, "settled", "*")))
    spot = sorted(glob.glob(os.path.join(root, "binance_1s", "*.zip")))
    return ticks, settled, spot


def cmd_kalshi(a):
    import kalshi as K
    started = time.time()
    root = os.path.expanduser(a.kalshi)
    ticks, settled, spot = kalshi_inputs(root)
    if not (ticks and settled and spot):
        sys.exit(f"need {root}/ticks/*.jsonl[.gz], {root}/settled/*, {root}/binance_1s/*.zip (have {len(ticks)}, {len(settled)}, {len(spot)})")
    version, inputs = D.dataset_version(ticks + settled + spot)
    version = version.replace("ds-wod-", "ds-wodk-")
    st = K.load_settled(settled)
    wins = K.load_windows(ticks, st)
    btc = K.load_binance_1s(spot)
    print(f"kalshi: {len(st)} settled markets, {len(wins)} with ticks, spot {len(btc.ms)} s", flush=True)
    exact, approx, excluded, cov = [], [], {}, {}
    for w in wins:
        bc = K.btc_coverage(btc, w.start)
        bas = K.basis_at_open(btc.window_ticks(w.start * 1000 - 70_000, w.start * 1000 + 1000), w.start * 1000, w.strike)
        tr, info = K.tier(w, bc, bas)
        cov[w.id] = {"tier": tr or info, "quote_coverage": info if tr else None, "btc_coverage": round(bc, 4),
                     "first_quote_s": K.first_quote_s(w), "basis": None if bas is None else round(bas, 2),
                     "ticker": w.meta.get("ticker"), "rows": w.meta.get("rows")}
        if tr == "exact_tick":
            exact.append(w)
        elif tr == "approx_tick":
            approx.append(w)
        else:
            excluded[info] = excluded.get(info, 0) + 1
    span = lambda ws: [D._utc(ws[0].start), D._utc(ws[-1].start)] if ws else None   # noqa: E731
    days_ticks = sorted({D._utc(w.start)[:10] for w in wins})
    print(f"kalshi tiers: exact {len(exact)}, approx {len(approx)}, excluded {excluded}", flush=True)
    base = dict(E.LIVE, latency_ms=a.latency_ms, fill_model=a.fill, hard_cap=a.hard_cap)
    cfgs = V.variants(base)
    report = {"dataset_version": version, "venue": "kalshi", "clock": K.clock_table(),
              "fee": {"coef": D.FEE["kalshi"], "source": D.FEE_SRC["kalshi"]}, "settlement": D.SETTLEMENT["kalshi"],
              "catalog": {"first_quote_s_median": (sorted(x for x in (K.first_quote_s(w) for w in wins) if x is not None) or [None])[
                              len([1 for w in wins if K.first_quote_s(w) is not None]) // 2],
                          "settled_markets": len(st), "windows_with_ticks": len(wins), "tick_days": len(days_ticks),
                          "tick_first_last_day": [days_ticks[0], days_ticks[-1]] if days_ticks else None,
                          "spot_source": btc.source, "spot_seconds": int(len(btc.ms)),
                          "quote_resolution": "event (Kalshi ticker channel, every best bid/ask/size change, ms)",
                          "per_window": cov},
              "tiers": {"exact_tick": {"label": "KALSHI EXACT TICK REPLAY: KXBTC15M yes book at every change (ms) with displayed "
                                                "size, Binance 1-s spot, Kalshi floor_strike and result; from the first recorded "
                                                "quote (<= 2 min after the open; the recorder subscribed once a minute) >= 95% of "
                                                "the 0.25-s grid has a live quote (unchanged <= 30 s). No decision before the "
                                                "first quote.", "venue": "kalshi",
                                       "windows": len(exact), "span_utc": span(exact)},
                        "approx_tick": {"label": "KALSHI APPROXIMATE TICK REPLAY: 50-95% of the grid live", "venue": "kalshi",
                                        "windows": len(approx), "span_utc": span(approx)},
                        "excluded": excluded}}
    report["base_config"] = base
    report["variants"] = {k: {"config_hash": E.config_hash(c), "config": c} for k, c in cfgs.items()}
    keep = ("no_trade", "hold_initial", "unguarded", "combined_live", "unlimited_live")
    sens_kw = (("latency_0ms", {"latency_ms": 0}), ("latency_1000ms", {"latency_ms": 1000}),
               ("latency_2000ms", {"latency_ms": 2000}), ("fill_top_no_size_cap", {"fill_model": "top"}),
               ("slip_1c", {"slip": 0.01}))
    sims = {("exact", k): c for k, c in cfgs.items()}
    sims.update({("approx", k): cfgs[k] for k in keep})
    for lab, kw in sens_kw:
        for k in ("unguarded", "combined_live"):
            sims[(lab, k)] = dict(cfgs[k], **kw)
    # STREAMED: each window is prepared once, every simulation runs on it, then it is dropped (4,000+ prepared 15-minute
    # windows do not fit in memory). Windows go in time order, so each variant's daily late-rule halt is as in replay().
    runs = {key: E.Run(c) for key, c in sims.items()}
    res = {key: [] for key in sims}
    flags, prev = {}, None
    agree = [0, 0]      # exact windows with a last step; of them, the projected settlement on the right side of the strike
    t0 = time.time()
    todo = sorted([(w, "exact") for w in exact] + [(w, "approx") for w in approx], key=lambda x: x[0].start)
    with K.clock():
        for n, (w, tr) in enumerate(todo):
            P = K.prepare(w, btc)
            for key, c in sims.items():
                if (key[0] == "approx") != (tr == "approx"):
                    continue
                res[key].append(E.WindowSim(P, c, runs[key]).run_window())
            if tr == "exact":
                prev = flags[w.id] = V.window_flag_one(P, prev, K.SCALE)
                last = next((x for x in reversed(P.steps) if x is not None), None)
                if last is not None and w.winner:
                    agree[0] += 1
                    agree[1] += (last[3] > w.strike) == (w.winner == "Up")
            if n and n % 250 == 0:
                print(f"  kalshi replayed {n}/{len(todo)} ({time.time() - t0:.0f} s)", flush=True)
    finish_flags = V.finish_flags(flags)
    report["spot_check"] = {"windows": agree[0], "projected_settlement_agrees_with_kalshi_result": agree[1],
                            "share": round(agree[1] / agree[0], 4) if agree[0] else None,
                            "note": "Binance 1-s spot moved onto the strike at the open, projected to the 60-s settlement "
                                    "average at the last decision step (895 s), against Kalshi's official result. Below "
                                    "100% = basis drift / BRTI vs Binance inside the window."}
    R = {k: res[("exact", k)] for k in cfgs}
    report["exact_tick"] = summarize(R, cfgs, a.hard_cap)
    report["approx_tick"] = summarize({k: res[("approx", k)] for k in keep}, cfgs, a.hard_cap)
    report["sensitivity_exact_tick"] = {lab: {k: {"config_hash": E.config_hash(sims[(lab, k)]),
                                                  "all": V.metrics(res[(lab, k)], a.hard_cap),
                                                  "holdout": V.metrics(V.split(res[(lab, k)])[1], a.hard_cap)}
                                              for k in ("unguarded", "combined_live")} for lab, _ in sens_kw}
    lo, hi = a.overlap
    ov = {k: [r for r in R[k] if lo <= r["start"] < hi] for k in keep}
    report["same_days_as_polymarket_ticks"] = {"from": D._utc(lo), "to": D._utc(hi), "windows": len(ov["no_trade"]),
                                               "all": {k: V.metrics(v, a.hard_cap) for k, v in ov.items()}}
    report["warning_signs"] = {k: V.warning_signs(R[k], finish_flags) for k in ("combined_live", "unguarded", "unlimited_live")}
    params = {"latency_ms": a.latency_ms, "fill": a.fill, "hard_cap": a.hard_cap, "holdout_share": V.HOLDOUT_SHARE,
              "base_config_hash": E.config_hash(base), "port": "kalshi 15m, phases x3"}
    prov = V.provenance("wod_kalshi", version, inputs, params, started)
    report["headline"] = headline_kalshi(report)
    report["limitations"] = KALSHI_LIMITATIONS
    return V.write_run(a.out, "wod_kalshi", prov, report, kalshi_md(report))


def headline_kalshi(r):
    ex = r.get("exact_tick", {})
    g = lambda k: (ex.get(k) or {}).get("holdout", {}).get("net_pnl")   # noqa: E731
    s2 = r.get("sensitivity_exact_tick", {}).get("latency_2000ms", {}).get("combined_live", {}).get("holdout", {}).get("net_pnl")
    return (f"Kalshi KXBTC15M exact tick replay, {r['tiers']['exact_tick']['windows']} windows "
            f"({(r['tiers']['exact_tick'].get('span_utc') or ['?', '?'])[0][:10]} .. "
            f"{(r['tiers']['exact_tick'].get('span_utc') or ['?', '?'])[1][:10]}): holdout net combined guards ${g('combined_live')}, "
            f"unguarded ${g('unguarded')}, hold-initial ${g('hold_initial')}, no-trade $0; combined at 2 s latency ${s2}. "
            "A 5-minute strategy ported to 15 minutes; separate from both Polymarket venues.")


def kalshi_md(r):
    L = ["# Window of Doom replay on Kalshi KXBTC15M", "", r["headline"], "",
         f"Dataset `{r['dataset_version']}` · fee: {r['fee']['source']} · settlement: {r['settlement']}", "",
         "Clock port: " + json.dumps(r["clock"]), "", "## Variants (exact tick)", "",
         "| variant | hash | holdout net | train net | fees all | win rate | max DD | worst | big losses | max at risk | cap cuts | traded |",
         "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for k, v in r.get("exact_tick", {}).items():
        h, t, al = v["holdout"], v["train"], v["all"]
        L.append(f"| {k} | `{v['config_hash']}` | {h['net_pnl']:+.2f} | {t['net_pnl']:+.2f} | {al.get('fees')} | {al.get('win_rate')} | "
                 f"{al.get('max_drawdown')} | {(al.get('worst_window') or {}).get('pnl', '-')} | {al['loss_distribution']['le_minus_25']} | "
                 f"{al['exposure']['max_at_risk']} | {al['exposure']['hard_cap_cuts']} | {al.get('windows_traded')} |")
    L += ["", "## Sensitivity (holdout net)", ""]
    for lab, v in r.get("sensitivity_exact_tick", {}).items():
        L.append(f"- {lab}: " + ", ".join(f"{k} {x['holdout']['net_pnl']:+.2f}" for k, x in v.items()))
    ov = r.get("same_days_as_polymarket_ticks", {})
    L += ["", f"## Same days as the Polymarket tick replay ({ov.get('from')} .. {ov.get('to')}, {ov.get('windows')} windows, all-period net)", ""]
    for k, v in (ov.get("all") or {}).items():
        L.append(f"- {k}: {v['net_pnl']:+.2f} (worst {(v.get('worst_window') or {}).get('pnl', '-')})")
    L += ["", "## Tiers", "", json.dumps({k: v for k, v in r["tiers"].items()}, indent=1), "", "## Limitations", ""]
    L += [f"- {x}" for x in r["limitations"]]
    return "\n".join(L) + "\n"


def parser():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch"); f.add_argument("--data", required=True); f.add_argument("--remote", default="origin")
    c = sub.add_parser("catalog"); c.add_argument("--data", required=True); c.add_argument("--out", required=True)
    r = sub.add_parser("run"); r.add_argument("--data", required=True); r.add_argument("--out", required=True)
    r.add_argument("--latency-ms", type=int, default=500); r.add_argument("--fill", choices=["top", "flow"], default="top")
    r.add_argument("--participation", type=float, default=0.5); r.add_argument("--hard-cap", type=float, default=100.0)
    r.add_argument("--half-spread", type=float, default=0.01)
    k = sub.add_parser("kalshi"); k.add_argument("--kalshi", required=True, help="dir with ticks/, settled/, binance_1s/")
    k.add_argument("--out", required=True); k.add_argument("--latency-ms", type=int, default=500)
    k.add_argument("--fill", choices=["book", "top"], default="book"); k.add_argument("--hard-cap", type=float, default=100.0)
    k.add_argument("--overlap", type=int, nargs=2, default=[1795046400, 1795939200],
                   help="unix start/end of the Polymarket tick period to report side by side (default Nov 19 .. Nov 29 08:00Z)")
    return ap


def main():
    a = parser().parse_args()
    if a.cmd in ("run", "kalshi") and not (0 < a.hard_cap <= 100):
        sys.exit("--hard-cap must be in (0, 100]: $100 is the owner's modeled maximum loss per window")
    return {"fetch": cmd_fetch, "catalog": cmd_catalog, "run": cmd_run, "kalshi": cmd_kalshi}[a.cmd](a)


if __name__ == "__main__":
    main()
