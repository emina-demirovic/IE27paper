"""Replay saved manifests in a fluid simulator built from the fitted mix model.

Checks the model against measured FIFO (01) and MatrixElasticCores (22) makespans, then
forecasts MixRollout (33), the rejected LP mix-tracking variant and the LP lower bound.

    python mix_simulation.py HOST_STUDY_DIR [HOST_STUDY_DIR ...] [--sizes 96 192]
"""
import argparse
import csv
import json
import statistics
from collections import Counter, defaultdict
from pathlib import Path

import mix_model as mt

POLICIES = {"FIFO-no-cpu": "FIFO (01)", "MatrixElasticCores": "MatrixElasticCores (22)",
            "MatrixNextGroup": "MatrixNextGroup (23)", "MixThroughput": "MixThroughput (31)",
            "GreedyMix": "greedy model mix (~31, approx.)",
            "BalancedMix": "BalancedMix (32)", "LPMix": "LP mix tracking (rejected)",
            "MixRollout": "MixRollout (33)"}


def simulate(jobs, model, budget, choose):
    by_arrival = {j["ArrivalIndex"]: j for j in jobs}
    pending = sorted(by_arrival)
    running = {}  # arrival -> fraction left
    ledger, t = [], 0.0
    while pending or running:
        while pending and len(running) < budget:
            a = choose(pending, running, ledger)
            pending.remove(a)
            running[a] = 1.0
            ledger.append((a, 1, t))
        m = sum(by_arrival[a]["Algorithm"] == mt.MATRIX for a in running)
        cost = {a: by_arrival[a]["K"] / 1000 * model[by_arrival[a]["Algorithm"]][m] for a in running}
        step = min(left * cost[a] for a, left in running.items())
        t += step
        for a in list(running):
            running[a] -= step / cost[a]
            if running[a] <= 1e-9:
                del running[a]
                ledger.append((a, -1, t))
    return t


def policies(jobs, model, budget):
    by_arrival = {j["ArrivalIndex"]: j for j in jobs}
    slots = mt.core_matrix_slots(budget)
    positions = mt.matrix_positions(jobs, slots)

    def matrices(running):
        return sum(by_arrival[a]["Algorithm"] == mt.MATRIX for a in running)

    def fifo(pending, running, ledger):
        return pending[0]

    def elastic_cores(pending, running, ledger):
        mats = [a for a in pending if by_arrival[a]["Algorithm"] == mt.MATRIX]
        others = [a for a in pending if by_arrival[a]["Algorithm"] != mt.MATRIX]
        if mats and (matrices(running) < slots or not others):
            return min(mats, key=lambda a: positions[by_arrival[a]["TaskId"]])
        return min(others, key=lambda a: (-by_arrival[a]["K"], a))

    def throughput(state):
        return sum(mt.rates(state, model).values())

    def greedy(pending, running, ledger):
        state = Counter(by_arrival[a]["Algorithm"] for a in running)
        base = throughput(state)
        best = None
        for f in sorted({by_arrival[a]["Algorithm"] for a in pending}):
            after = Counter(state)
            after[f] += 1
            gain = throughput(after) - base
            job = min((by_arrival[a] for a in pending if by_arrival[a]["Algorithm"] == f),
                      key=lambda j: (-j["K"], j["ArrivalIndex"]))
            key = (gain, job["K"], -job["ArrivalIndex"])
            if best is None or key > best[0]:
                best = (key, job["ArrivalIndex"])
        return best[1]

    arrival_positions = mt.arrival_positions(jobs, budget)

    def lp_mix(pending, running, ledger):
        return mt.lp_mix_choice(pending, ledger, jobs, model, budget, 1.0, arrival_positions)

    def mix_rollout(pending, running, ledger):
        return mt.rollout(pending, running, jobs, model, budget, arrival_positions, slots)[0]

    return {"FIFO-no-cpu": fifo, "MatrixElasticCores": elastic_cores, "GreedyMix": greedy,
            "LPMix": lp_mix, "MixRollout": mix_rollout}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("studies", nargs="+", type=Path)
    parser.add_argument("--sizes", nargs="*", type=int)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    template = None
    manifests = []
    for study in args.studies:
        for folder in sorted(study.glob("n*")):
            size = int(folder.name[1:])
            if args.sizes and size not in args.sizes:
                continue
            for manifest in sorted(folder.glob("r[0-9][0-9].json")):
                manifests.append((study, size, manifest))
    if not manifests:
        raise SystemExit("No manifests found")
    first = json.loads(manifests[0][2].read_text())
    budget = len(json.loads(next(manifests[0][2].parent.glob("r??-*.json")).read_text())["workers"])
    runs = mt.load_runs(args.studies, first)
    model, samples, used = mt.fit(runs, budget, sorted({j["Algorithm"] for j in first}))
    print(f"Model fitted on {used} executions, {budget} workers")
    for f, curve in model.items():
        print(f"  {f:22s} " + " ".join(f"{v:5.2f}" for v in curve))
    table = defaultdict(lambda: defaultdict(list))
    rows = []
    seen = set()
    for study, size, manifest in manifests:
        jobs = json.loads(manifest.read_text())
        key = (size, json.dumps([j["TaskId"] for j in jobs]))
        if key in seen:
            continue
        seen.add(key)
        bound = mt.lower_bound(jobs, model, budget)
        row = dict(study=study.name, size=size, manifest=manifest.name, bound_s=bound["bound_s"])
        for name, choose in policies(jobs, model, budget).items():
            row[f"sim_{name}"] = simulate(jobs, model, budget, choose)
        for result in manifest.parent.glob(manifest.stem + "-*.json"):
            policy = result.stem.split("-", 1)[1]
            row[f"real_{policy}"] = max(r["completion"] for r in json.loads(result.read_text())["rows"])
        rows.append(row)
        for k, v in row.items():
            if k.startswith(("sim_", "real_", "bound")):
                table[size][k].append(v)
    for size in sorted(table):
        print(f"\nN={size} ({len(table[size]['bound_s'])} orders)  bound {statistics.mean(table[size]['bound_s']):7.1f} s")
        for policy, label in POLICIES.items():
            sim, real = table[size].get(f"sim_{policy}"), table[size].get(f"real_{policy}")
            if not sim and not real:
                continue
            text = f"  {label:26s}"
            text += f" sim {statistics.mean(sim):7.1f}" if sim else " " * 12
            text += f"  real {statistics.mean(real):7.1f} (n={len(real)})" if real else ""
            print(text)
    if args.out:
        fields = sorted({k for r in rows for k in r}, key=lambda k: (k not in ("study", "size", "manifest"), k))
        with args.out.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)


if __name__ == "__main__":
    main()
