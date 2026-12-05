"""Run the whole-system replay on Polymarket US books (the server job).
python3 run_us.py OUT WORKDIR START END name [name ...]
Builds (or reuses) WORKDIR/us.pkl, then runs each config once in a forked pool (cores - 1), skipping configs whose result
file already exists in WORKDIR (checkpoints survive a reboot). Copies results to OUT."""
import json
import multiprocessing as mp
import os
import pickle
import shutil
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))


def put(work, name, out):
    """Copy one finished result to OUT without the per-order events (about 1 MB a config instead of tens of MB)."""
    src = os.path.join(work, name)
    try:
        r = json.load(open(src))
    except (OSError, ValueError):
        return
    if not isinstance(r, dict) or "windows" not in r:
        return
    for w in r["windows"]:
        w.pop("events", None)
    json.dump(r, open(os.path.join(out, name), "w"))

sys.path.insert(0, HERE)
D = None


def one(name):
    import sysreplay as SR
    from configs import ABLATIONS, make
    combos = json.load(open(os.path.join(HERE, "combos.json")))
    ch, ex = ABLATIONS[name] if name in ABLATIONS else combos[name]
    s, ex = make(ch, ex)
    t = time.time()
    r = SR.run(s, D, extra=ex, dt=0.25, lat=0.5, bal=500.0, keep_events=True)
    r.update(name=name, changes=ch, extra=ex, secs=round(time.time() - t), venue="us")
    for w in r["windows"]:
        w["events"] = [{k: e[k] for k in ("rule", "side", "action", "qty", "avg", "usd", "fee", "t", "strategy")} for e in w.get("events", [])]
    json.dump(r, open(os.path.join(WORK, name + ".json"), "w"))
    return name, round(sum(w["pnl"] for w in r["windows"]), 2), r["secs"]


if __name__ == "__main__":
    OUT, WORK, START, END = sys.argv[1:5]
    names = sys.argv[5:]
    os.makedirs(WORK, exist_ok=True)
    pk = os.path.join(WORK, "us.pkl")
    import us_data  # noqa: F401  (registers the 'data' module the pickle refers to)
    if os.path.exists(pk):
        D = pickle.load(open(pk, "rb"))
    else:
        import us_data
        D = us_data.build(START, END)
        pickle.dump(D, open(pk, "wb"))
    print("DATA", json.dumps(D.info), flush=True)
    todo = [n for n in names if not os.path.exists(os.path.join(WORK, n + ".json"))]
    n = max(1, (os.cpu_count() or 2) - 1)
    print(f"configs to run {len(todo)}, workers {n}", flush=True)
    done = len(names) - len(todo)
    os.makedirs(OUT, exist_ok=True)
    for f in os.listdir(WORK):   # results from earlier runs go out at once: a timeout must not lose them again
        if f.endswith(".json"):
            put(WORK, f, OUT)
    with mp.get_context("fork").Pool(n, maxtasksperchild=1) as p:
        for r in p.imap_unordered(one, todo):
            done += 1
            print(f"PROGRESS {done}/{len(names)} configs", r, flush=True)
            put(WORK, r[0] + ".json", OUT)
    for f in os.listdir(WORK):
        if f.endswith(".json"):
            put(WORK, f, OUT)
    print("done", flush=True)
