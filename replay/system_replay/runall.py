"""python3 runall.py <out_dir> <data.pkl> name [name ...] | --all  (4 processes; one JSON per config)"""
import json
import multiprocessing as mp
import os
import pickle
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def one(args):
    out, pkl, name, changes, extra = args
    import loaddata  # noqa: F401  (puts wod_replay/data on the path for the pickle)
    import sysreplay as SR
    from configs import make
    d = pickle.load(open(pkl, "rb"))
    s, ex = make(changes, extra)
    t = time.time()
    r = SR.run(s, d, extra=ex, dt=0.25, lat=0.5, bal=500.0, keep_events=True)
    r["name"], r["changes"], r["extra"], r["secs"] = name, changes, extra, round(time.time() - t)
    json.dump(r, open(os.path.join(out, name + ".json"), "w"))
    return name, round(sum(w["pnl"] for w in r["windows"]), 2), r["secs"]


if __name__ == "__main__":
    from configs import ABLATIONS
    out, pkl = sys.argv[1], sys.argv[2]
    os.makedirs(out, exist_ok=True)
    names = list(ABLATIONS) if sys.argv[3] == "--all" else sys.argv[3:]
    extra_cfg = {}
    if os.path.exists(os.path.join(out, "combos.json")):
        extra_cfg = json.load(open(os.path.join(out, "combos.json")))
    jobs = []
    for n in names:
        if os.path.exists(os.path.join(out, n + ".json")):
            continue
        ch, ex = ABLATIONS[n] if n in ABLATIONS else extra_cfg[n]
        jobs.append((out, pkl, n, ch, ex))
    with mp.Pool(4, maxtasksperchild=1) as p:
        for r in p.imap_unordered(one, jobs):
            print(*r, flush=True)
