"""Paired, scenario-stratified FIFO (01), MatrixNextGroup (23), MatrixAllGroups (23b) benchmark."""
import argparse
import mix_model
import mix_throughput
import csv
from benchmark_locks import exclusive
import json
import os
import random
import subprocess
from collections import Counter
from itertools import permutations
from statistics import mean

from matrix_progress import advance, cost, is_matrix
from policy_catalog import trial
from real_v31 import DOTNET, DLL, ENV, WITH_CARTPOLE, history, read, run_arm, write_table

POLICIES = ("FIFO", "MatrixNextGroup", "MatrixAllGroups")
LABEL = {p: trial(p)[0] for p in (*POLICIES, "MatrixElasticCores", "MixThroughput", "BalancedMix", "MixRollout")}
MASTER = 738612049
POOL = 100


def scaled_jobs(template, size):
    # Largest deficit first, with one copy per configuration when feasible.
    counts = Counter(j["TaskId"].rsplit("-", 1)[0] for j in template)
    prototype = {j["TaskId"].rsplit("-", 1)[0]: j for j in template}
    copies = Counter()
    for _ in range(size):
        choices = sorted(counts)
        if size >= len(counts) and len(copies) < len(counts):
            choices = [c for c in choices if c not in copies]
        c = max(choices, key=lambda c: size * counts[c] - len(template) * copies[c])
        copies[c] += 1
    return [dict(prototype[c], TaskId=f"{c}-{i:02}") for c in sorted(copies) for i in range(copies[c])]


def shuffle(jobs, seed):
    result = list(jobs)
    random.Random(seed).shuffle(result)
    return [dict(j, ArrivalIndex=i) for i, j in enumerate(result)]


def projected_fifo(jobs, workers):
    active = {}
    next_index = 0
    ms = 0.0
    while active or next_index < len(jobs):
        while len(active) < workers and next_index < len(jobs):
            job = jobs[next_index]
            active[job["TaskId"]] = job, 1.0
            next_index += 1
        matrices = sum(is_matrix(j) for j, _ in active.values())
        step = min(left * cost(j, matrices) for j, left in active.values())
        advance(active, step)
        ms += step
        active = {name: item for name, item in active.items() if item[1] > 1e-12}
    return ms / 1000


def design(jobs, seed, workers, policies=POLICIES, quantiles=None):
    rng = random.Random(f"{seed}/{len(jobs)}")
    # Use a separate seed space from the historical 32-bit order seeds.
    seeds = rng.sample(range(2**32, 2**48), POOL + 1)
    ranked = sorted((projected_fifo(shuffle(jobs, s), workers), s) for s in seeds[1:])
    if quantiles:
        orders = list(permutations(policies))
        blocks = []
        for i in range(quantiles):
            if i % len(orders) == 0:
                rng.shuffle(orders)
            start = i * POOL // quantiles
            stop = (i + 1) * POOL // quantiles
            rank = rng.randrange(start, stop)
            forecast, s = ranked[rank]
            scenario = ("favorable", "neutral", "unfavorable")[3 * i // quantiles]
            blocks.append((scenario, s, rank + 1, forecast, orders[i % len(orders)]))
        rng.shuffle(blocks)
        return [("warmup", seeds[0], None, None, tuple(rng.sample(policies, len(policies)))), *blocks]
    # Each stratum gets a random permutation and its reverse. All six policy
    # permutations occur exactly once, balancing period and predecessor.
    orders = [p for p in permutations(policies) if p < p[::-1]]
    rng.shuffle(orders)
    blocks = []
    for scenario, window, order in zip(("favorable", "neutral", "unfavorable"),
                                       (range(10), range(45, 55), range(90, 100)), orders, strict=True):
        if rng.getrandbits(1):
            order = order[::-1]
        for rank, sequence in zip(rng.sample(window, 2), (order, order[::-1]), strict=True):
            forecast, s = ranked[rank]
            blocks.append((scenario, s, rank + 1, forecast, sequence))
    rng.shuffle(blocks)
    warm_order = tuple(rng.sample(policies, len(policies)))
    return [("warmup", seeds[0], None, None, warm_order), *blocks]


def benchmark(root, sizes, seed, template, refs, workers, check, policies=POLICIES, quantiles=None, seed_size=None):
    results, pairs, summary = [], [], []
    balanced_mix = "BalancedMix" in policies
    compare_mix = balanced_mix or "MixThroughput" in policies
    scores = rates = model = None
    if "MixRollout" in policies and not check:
        # Fitted on earlier executions of this template on this host, then frozen.
        model = mix_model.frozen_model(root, template, workers, [root.parent])
    if compare_mix and not check:
        scores = mix_throughput.calibrated_scores(root, template, workers, reuse_mix=balanced_mix)
        if balanced_mix:
            rates = mix_throughput.long_matrix_rates(root, template, workers)
    for size in sizes:
        jobs = scaled_jobs(template, size)
        if seed_size is None:
            blocks = design(jobs, seed, workers, policies, quantiles)
        else:
            reference = design(scaled_jobs(template, seed_size), seed, workers, policies, quantiles)
            blocks = [("warmup" if i == 0 else f"n{seed_size}-{scenario}", s, None,
                       projected_fifo(shuffle(jobs, s), workers) if i else None, order)
                      for i, (scenario, s, _, _, order) in enumerate(reference)]
        folder = root / f"n{size}"
        plan = []
        for i, (scenario, s, rank, forecast, order) in enumerate(blocks):
            filename = f"r{i:02}.json" if i else "warmup.json"
            plan.append(dict(size=size, round=i, scenario=scenario, shuffle_seed=s, manifest=filename,
                             forecast_rank=rank, fifo_forecast_s=forecast, order=" / ".join(LABEL[p] for p in order)))
        print(f"{size} tasks", flush=True)
        for row in plan:
            print(row["manifest"], row["scenario"], row["shuffle_seed"], row["order"], flush=True)
        if check:
            continue
        folder.mkdir(exist_ok=True)
        for entry in plan:
            path = folder / entry["manifest"]
            manifest = shuffle(jobs, entry["shuffle_seed"])
            if scores is not None:
                manifest[0]["MixScores"] = scores
            if rates is not None:
                manifest[0]["LongMatrixRates"] = rates
            if model is not None:
                manifest[0]["MixSlowdown"] = model
            if path.exists():
                if read(path) != manifest:
                    raise ValueError(f"Existing workload differs: {path}")
            else:
                history.atomic_write(path, lambda f: json.dump(manifest, f, indent=2))
        plan_file = folder / "plan.csv"
        if plan_file.exists():
            with plan_file.open() as stream:
                saved = list(csv.DictReader(stream))
            if [(r["scenario"], int(r["shuffle_seed"]), r["order"]) for r in saved] != [
                    (r["scenario"], r["shuffle_seed"], r["order"]) for r in plan]:
                raise ValueError(f"Existing plan differs: {plan_file}")
        write_table(plan_file, plan)
        for entry, (_, _, _, _, order) in zip(plan, blocks, strict=True):
            path = folder / entry["manifest"]
            manifest = read(path)
            times = {}
            middle_times = {}
            for slot, policy in enumerate(order, 1):
                print(size, path.stem, LABEL[policy], flush=True)
                stats = run_arm(folder, path, manifest, policy, workers, refs, physical_fifo=policy == "FIFO")
                times[policy] = stats["makespan_s"]
                if entry["round"]:
                    results.append(dict(**entry, slot=slot, policy=LABEL[policy], workers=workers,
                                        makespan_s=times[policy], tail_s=stats["tail_s"]))
                    if compare_mix:
                        middle_times[policy] = stats["middle_25_75_s"]
                        results[-1]["middle_25_75_s"] = middle_times[policy]
                    write_table(root / "runs.csv", results)
            if entry["round"]:
                fifo, first, second = (times[p] for p in policies)
                a, b = (LABEL[p].split("(")[-1].rstrip(")") for p in policies[1:])
                measurements = {"fifo_s": fifo, f"policy{a}_s": first, f"policy{b}_s": second,
                                f"saved_{a}_vs_fifo_s": fifo-first, f"saved_{b}_vs_fifo_s": fifo-second,
                                f"saved_{b}_vs_{a}_s": first-second}
                if model is not None:
                    # Fluid-LP lower bound under the frozen model (mix_model.lower_bound).
                    bound = mix_model.lower_bound(manifest, model, workers)["bound_s"]
                    measurements.update(bound_s=bound, fifo_above_bound_pct=100 * (fifo / bound - 1),
                                        **{f"policy{a}_above_bound_pct": 100 * (first / bound - 1),
                                           f"policy{b}_above_bound_pct": 100 * (second / bound - 1)})
                if compare_mix:
                    for label, policy in zip(("01", a, b), policies, strict=True):
                        measurements[f"middle_{label}_s"] = middle_times[policy]
                pairs.append(dict(**entry, **measurements))
                write_table(root / "pairs.csv", pairs)
                current = [r for r in pairs if r["size"] == size]
                aggregate = dict(size=size, completed_seeds=len(current))
                aggregate.update({f"mean_{k}": mean(r[k] for r in current) for k in measurements})
                write_table(root / "summary.csv", [*summary, aggregate])
        summary.append(aggregate)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", nargs="+", type=int, default=[24, 48, 96, 192])
    parser.add_argument("--seed", type=int, default=MASTER)
    parser.add_argument("--seed-size", type=int, help="Reuse the shuffle seeds and policy order designed for this size.")
    parser.add_argument("--quantiles", type=int, choices=[1, 2, 4, 5, 10, 15, 20, 25, 50, 100],
                        help="Measure one random arrival order per approximately equal-width FIFO forecast rank band.")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--policies", choices=["01-23-23b", "01-22-23", "01-22-31", "01-22-32", "01-22-33"], default="01-23-23b")
    args = parser.parse_args()
    policies = POLICIES if args.policies == "01-23-23b" else ("FIFO", "MatrixElasticCores", "MatrixNextGroup")
    if args.policies == "01-22-31":
        policies = ("FIFO", "MatrixElasticCores", "MixThroughput")
    if args.policies == "01-22-32":
        policies = ("FIFO", "MatrixElasticCores", "BalancedMix")
    if args.policies == "01-22-33":
        policies = ("FIFO", "MatrixElasticCores", "MixRollout")
    if min(args.sizes) <= 0 or len(set(args.sizes)) != len(args.sizes):
        parser.error("--sizes requires distinct positive task counts")
    if args.seed_size is not None and args.seed_size <= 0:
        parser.error("--seed-size requires a positive task count")
    template = read(WITH_CARTPOLE / "matrix-next-group-23-first10-b10-p1/r01.json")
    refs = {c: read(WITH_CARTPOLE / f"reference-{c}.json") for c in {j["TaskId"].rsplit("-", 1)[0] for j in template}}
    workers = int(subprocess.check_output([DOTNET, DLL, "--physical-cores"], env=ENV, text=True))
    if any(len(j["DurationByMatrices"]) < min(workers, max(args.sizes)) for j in template):
        print("Unobserved matrix concurrency levels use the frozen per-task K estimate.", flush=True)
    root = WITH_CARTPOLE / ("length-study-" + "-".join(map(str,args.sizes)) + f"-seed{args.seed}-b{workers}")
    if policies != POLICIES:
        root = root.with_name(root.name + "-" + args.policies)
    if args.quantiles:
        root = root.with_name(root.name + f"-q{args.quantiles}")
    if args.seed_size:
        root = root.with_name(root.name + f"-from{args.seed_size}")
    if host := os.getenv("IE27_STUDY_HOST"):
        root = root.parent / "hosts" / host / root.name
    print("Results:", root, flush=True)
    if args.check:
        return benchmark(root, args.sizes, args.seed, template, refs, workers, True, policies, args.quantiles, args.seed_size)
    ENV["IE27_SAMPLE_RAM"] = "1"
    root.mkdir(exist_ok=True, parents=True)
    with (root / ".run.lock").open("a") as lock:
        exclusive(lock, blocking=False)
        benchmark(root, args.sizes, args.seed, template, refs, workers, False, policies, args.quantiles, args.seed_size)


if __name__ == "__main__":
    main()
