"""Fluid-LP makespan lower bound for saved length studies of one host.

    python lower_bound.py STUDY_DIR [STUDY_DIR ...] [--out bound.csv]

The slowdown model is fitted on the given studies' own executions (mix_model.fit), so the
bound is "the best any dispatch order could do if tasks slowed down as they did here".
It is a bound only under that model: rates depend on the running mix, no task changes
its own work, and one task per worker (see mix_model.py).
"""
import argparse
import csv
import json
import statistics
from collections import defaultdict
from pathlib import Path

import mix_model


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("studies", nargs="+", type=Path)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    manifests = sorted(m for study in args.studies for pattern in ("n*/r[0-9][0-9].json", "r[0-9][0-9].json")
                       for m in study.glob(pattern))
    if not manifests:
        raise SystemExit("No manifests found")
    template = json.loads(manifests[0].read_text())
    budget = len(json.loads(next(manifests[0].parent.glob("r??-*.json")).read_text())["workers"])
    runs = mix_model.load_runs(args.studies, template)
    model, _, used = mix_model.fit(runs, budget, sorted({j["Algorithm"] for j in template}))
    print(f"Model: {used} executions, {budget} workers")
    rows, by_size = [], defaultdict(lambda: defaultdict(list))
    for manifest in manifests:
        jobs = json.loads(manifest.read_text())
        bound = mix_model.lower_bound(jobs, model, budget)
        size = len(jobs)
        row = dict(study=manifest.parent.name, size=size, manifest=manifest.name,
                   bound_s=bound["bound_s"], lp_s=bound["lp_s"], longest_s=bound["longest_s"])
        for result in manifest.parent.glob(manifest.stem + "-*.json"):
            policy = result.stem.split("-", 1)[1]
            makespan = max(r["completion"] for r in json.loads(result.read_text())["rows"])
            row[f"{policy}_s"] = makespan
            row[f"{policy}_above_bound_pct"] = 100 * (makespan / bound["bound_s"] - 1)
            by_size[size][policy].append((makespan, bound["bound_s"]))
        rows.append(row)
    for size in sorted(by_size):
        print(f"\nN={size}")
        for policy, pairs in sorted(by_size[size].items()):
            real = statistics.mean(m for m, _ in pairs)
            bound = statistics.mean(b for _, b in pairs)
            print(f"  {policy:22s} n={len(pairs):3d}  makespan {real:8.1f} s  bound {bound:8.1f} s  "
                  f"above bound {100 * (real / bound - 1):5.1f}%")
    if args.out:
        fields = sorted({k for r in rows for k in r}, key=lambda k: (k not in ("study", "size", "manifest"), k))
        with args.out.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)


if __name__ == "__main__":
    main()
