"""Write results/<config>.jsonl.gz (config, slug, start, pnl, fees, n_fills, plus day/by/winner) and configs_tried.json."""
import glob, gzip, hashlib, json, os, sys, datetime
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sysreplay import slug_for
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "results")


def sha_tree(paths):
    h = hashlib.sha256()
    for p in sorted(paths):
        h.update(os.path.basename(os.path.dirname(p)).encode() + b"/" + os.path.basename(p).encode())
        h.update(hashlib.sha256(open(p, "rb").read()).digest())
    return h.hexdigest()


def main(run_dirs, ticks_root, pkl):
    os.makedirs(OUT, exist_ok=True)
    tried = []
    for tag, d in run_dirs:
        sub = OUT if tag == "final" else os.path.join(OUT, tag)
        os.makedirs(sub, exist_ok=True)
        for f in sorted(glob.glob(os.path.join(d, "*.json"))):
            if os.path.basename(f) in ("summary.json", "combos.json"):
                continue
            r = json.load(open(f))
            with gzip.open(os.path.join(sub, r["name"] + ".jsonl.gz"), "wt") as fh:
                for w in r["windows"]:
                    fh.write(json.dumps({"config": r["name"], "slug": slug_for(w["start"]), "start": w["start"], "day": w["day"],
                                         "pnl": round(w["pnl"], 4), "fees": round(w["fee"], 4), "n_fills": w["n"], "by": w["by"],
                                         "winner": w["winner"]}) + "\n")
            tried.append({"config": r["name"], "set": tag, "settings_changes": r["changes"], "patches": r["extra"],
                          "run_date": datetime.datetime.utcfromtimestamp(os.path.getmtime(f)).strftime("%Y-%m-%dT%H:%MZ"),
                          "secs": r.get("secs"), "windows": len(r["windows"])})
    ui = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "app")
    meta = {"data": {"source": "branch poly5m-ticks data/2026-11-19..2026-11-29 (1,180 windows kept of 1,307 listed)",
                     "sha256_input_files": sha_tree(glob.glob(os.path.join(ticks_root, "data", "*", "*.jsonl.gz"))),
                     "sha256_prepared_pickle": hashlib.sha256(open(pkl, "rb").read()).hexdigest()},
            "code_pin": {"main_commit": "9a3d9bc (live build 2026-12-02-l settings, mg_ystop/mg_late_wide off)",
                         "sha256_mgauto_py": hashlib.sha256(open(os.path.join(ui, "mgauto.py"), "rb").read()).hexdigest(),
                         "sha256_autotune_py": hashlib.sha256(open(os.path.join(ui, "autotune.py"), "rb").read()).hexdigest()},
            "split": "train = Chicago days <= 2026-11-25, holdout = 2026-11-26..29",
            "model": "dt 0.25 s, latency 0.5 s, IOC at top of book, full fill, fee 0.0695, $500 balance each Chicago day",
            "configs": tried}
    json.dump(meta, open(os.path.join(OUT, "configs_tried.json"), "w"), indent=1)
    print(len(tried), "configs exported")


if __name__ == "__main__":
    main([("final", "/tmp/claude-0/runs"), ("discarded_compounding_balance", "/tmp/claude-0/old/runs_compound")],
         "/tmp/claude-0/ticks", "/tmp/claude-0/intl_thin.pkl")
