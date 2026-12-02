"""Compare scheduling policies on the frozen 120-task FIFO workload."""
import argparse
import csv
from benchmark_locks import exclusive
import hashlib
import json
import math
import random
import subprocess
from pathlib import Path
from collections import Counter
from statistics import mean, stdev

from policy_catalog import core_matrix_slots, trial
from matrix_lookahead import fitted_manifest

from real_v31 import DLL, DOTNET, ENV, WITH_CARTPOLE, arm_filename, history, read, run_arm, validate, write_table

BUDGET = 10
REPEATS = 6
FIFO_WARMUP_SEED = 2871645093
FIFO_SHUFFLE_SEEDS = (3611563257, 88314238, 3983995481, 4235570884, 1664698242, 2351215760)
BASELINE = WITH_CARTPOLE / "fifo-50-b10-p1"
FORECAST = WITH_CARTPOLE / "series/fifo50-retrained/predictions-b10-p1.json"
PROGRESS_FORECAST = WITH_CARTPOLE / "series/matrix-progress-retrained/predictions-b10-p1.json"
CRITICAL_FORECAST = WITH_CARTPOLE / "series/matrix-critical-first10-retrained/predictions-b10-p1.json"
BASE = [trial(p) for p in ("LPT", "LPT-KP", "V31", "FamilyFIFO", "CpuBands")]
VARIANTS = [trial("V31", 6), trial("V31", 4), trial("CpuBandsBlock10"),
            trial("CpuBandsBlock20Matrix"), trial("CpuBandsBlock20Matrix", no_wait=True)]
SELECTED = [trial("LPT"), trial("V31"), trial("V31", 6), trial("CpuBands"), trial("CpuBandsBlock10"),
            trial("CpuBandsBlock20Matrix"), trial("CpuBandsBlock20Matrix", no_wait=True),
            trial("CpuBandsBlock20MatrixWait999"), trial("CpuBandsBlock30Matrix"), trial("CpuBandsBlock60Matrix")]


def load_workload():
    source = (BASELINE / "r01.json").read_bytes()
    jobs = json.loads(source)
    if (Counter(j["Algorithm"] for j in jobs) !=
            {"numeric-matmul": 48, "random-forest": 48, "q-learning-discrete": 24}
            or [j["ArrivalIndex"] for j in jobs] != list(range(120))
            or any(j["P"] != 1 for j in jobs)):
        raise ValueError("Unexpected FIFO workload or thread settings")
    configs = {j["TaskId"].rsplit("-", 1)[0] for j in jobs}
    refs = {c: read(WITH_CARTPOLE / f"reference-{c}.json") for c in configs}
    return source, refs


def shuffled_workload(source, seed):
    jobs = json.loads(source)
    random.Random(seed).shuffle(jobs)
    for index, job in enumerate(jobs):
        job["ArrivalIndex"] = index
    return jobs


def randomized_runs(check, policy):
    source, refs = load_workload()
    fifo_dir = WITH_CARTPOLE / "fifo-random-6-b10-p1"
    matrix_policy = policy != "FIFO"
    budget = BUDGET
    out = WITH_CARTPOLE / "matrix-elastic7-20-random-6-b10-p1" if matrix_policy else fifo_dir
    if policy == "MatrixElasticCores":
        budget = int(subprocess.check_output([DOTNET, DLL, "--physical-cores"], env=ENV, text=True))
        slots = core_matrix_slots(budget)
        out = WITH_CARTPOLE / f"matrix-elastic-cores-22-random-6-b{budget}-p1"
        print(f"{budget} physical cores, {budget} workers, {slots} base matrix slots, {budget-slots} remaining slots.")
    compare = matrix_policy and budget == BUDGET
    label = trial(policy)[0]
    fifo_times = {}
    if matrix_policy:
        ENV["IE27_SAMPLE_RAM"] = "1"
        frozen = read(WITH_CARTPOLE / "matrix-elastic7-20-6runs/r01.json")
        predictions = {job["TaskId"]: job for job in frozen}
    plan = []
    for number, seed in enumerate((FIFO_WARMUP_SEED, *FIFO_SHUFFLE_SEEDS)):
        jobs = shuffled_workload(source, seed)
        path = out / (f"r{number:02}.json" if number else "warmup.json")
        if matrix_policy:
            fifo_path = fifo_dir / path.name
            saved = fifo_path.read_bytes()
            if json.loads(saved) != jobs:
                raise ValueError(f"Saved FIFO workload differs for seed {seed}: {fifo_path}")
            if number and compare:
                raw = read(fifo_dir / arm_filename(fifo_path, "FIFO", plain_fifo=True))
                fifo_stats = validate(raw, jobs, hashlib.sha256(saved).hexdigest(), "FIFO", BUDGET, refs)
                fifo_times[number] = fifo_stats["makespan_s"]
            for job in jobs:
                fitted = predictions[job["TaskId"]]
                job.update(K=fitted["K"], DurationByMatrices=fitted["DurationByMatrices"])
        plan.append((number, seed, path, jobs))
        print(f"{path.stem} {label}, shuffle seed {seed}")
    if check:
        return

    out.mkdir(exist_ok=True)
    with (out / ".run.lock").open("a") as lock:
        exclusive(lock, blocking=False)
        for _, _, path, jobs in plan:
            if path.exists():
                if read(path) != jobs:
                    raise ValueError(f"Saved FIFO workload or shuffle differs: {path}")
            else:
                history.atomic_write(path, lambda stream: json.dump(jobs, stream, indent=2))
        write_table(out / "seeds.csv", [dict(round=n, shuffle_seed=s, manifest=p.name)
                                        for n, s, p, _ in plan])
        runs = []
        for number, seed, path, jobs in plan:
            phase = f"{number}/{len(FIFO_SHUFFLE_SEEDS)}" if number else "warm-up"
            print(f"Running {label} {phase} (seed {seed})", flush=True)
            stats = run_arm(out, path, jobs, policy, budget, refs)
            if number == 0:
                print(f"Warm-up finished in {stats['makespan_s']:.2f} s", flush=True)
                continue
            row = dict(round=number, policy=label, shuffle_seed=seed, manifest=path.name,
                       makespan_s=stats["makespan_s"])
            if matrix_policy:
                row.update(peak_active_matrices=stats["peak_active_matrices"], matrices_8plus_s=stats["matrices_8plus_s"],
                           tail_s=stats["tail_s"])
            if policy == "MatrixElasticCores":
                row.update(workers=budget, matrix_base_slots=slots, remaining_slots=budget-slots)
            if compare:
                row.update(fifo_s=fifo_times[number], saved_s=fifo_times[number] - stats["makespan_s"])
            runs.append(row)
            write_table(out / "runs.csv", runs)
            elapsed = mean(r["makespan_s"] for r in runs)
            summary = dict(policy=label, completed_runs=number, mean_makespan_s=elapsed)
            if compare:
                summary.update(mean_fifo_s=mean(r["fifo_s"] for r in runs), mean_saved_s=mean(r["saved_s"] for r in runs),
                               faster_runs=sum(r["saved_s"] > 0 for r in runs))
            write_table(out / "summary.csv", [summary])
            print(f"{path.stem}: {stats['makespan_s']:.2f} s, mean {elapsed:.2f} s", flush=True)


def paired_cores_50(check):
    original, refs = load_workload()
    jobs = json.loads(original)
    frozen = read(WITH_CARTPOLE / "matrix-elastic7-20-6runs/r01.json")
    fitted = {job["TaskId"]: job for job in frozen}
    for job in jobs:
        estimate = fitted[job["TaskId"]]
        job.update(K=estimate["K"], DurationByMatrices=estimate["DurationByMatrices"])
    source = json.dumps(jobs)
    budget = int(subprocess.check_output([DOTNET, DLL, "--physical-cores"], env=ENV, text=True))
    out = WITH_CARTPOLE / f"fifo-vs-matrix-elastic-cores-22-50pairs-b{budget}-p1"
    policies = ("FIFO", "MatrixElasticCores")
    labels = {policy: trial(policy)[0] for policy in policies}

    # Independent reproducible draws for workload permutations and policy order.
    seeds = random.Random(3184735092).sample(range(2**32), 51)
    order_rng = random.Random(1392286735)
    orders = [policies]  # Unmeasured warm-up for each policy on the same extra seed.
    for _ in range(25):
        first = policies if order_rng.getrandbits(1) else policies[::-1]
        orders.extend((first, first[::-1]))
    plan = []
    for number, (seed, order) in enumerate(zip(seeds, orders, strict=True)):
        filename = f"r{number:02}.json" if number else "warmup.json"
        plan.append(dict(pair=number, shuffle_seed=seed, manifest=filename, first=labels[order[0]], second=labels[order[1]]))
    print(f"{budget} workers per policy, one thread per task. Two warm-ups, then 50 pairs. Results: {out}", flush=True)
    if check:
        for row in plan:
            print(row["manifest"], row["shuffle_seed"], row["first"], "->", row["second"])
        return

    ENV["IE27_SAMPLE_RAM"] = "1"
    out.mkdir(exist_ok=True)
    with (out / ".run.lock").open("a") as lock:
        exclusive(lock, blocking=False)
        for row in plan:
            path = out / row["manifest"]
            jobs = shuffled_workload(source, row["shuffle_seed"])
            if path.exists():
                if read(path) != jobs:
                    raise ValueError(f"Saved paired workload differs: {path}")
            else:
                history.atomic_write(path, lambda stream: json.dump(jobs, stream, indent=2))
        write_table(out / "seeds.csv", plan)
        runs, pairs = [], []
        for row, order in zip(plan, orders, strict=True):
            path = out / row["manifest"]
            jobs = read(path)
            times = {}
            for slot, policy in enumerate(order, 1):
                print(f"{path.stem} {slot}/2 {labels[policy]}, seed {row['shuffle_seed']}", flush=True)
                stats = run_arm(out, path, jobs, policy, budget, refs, physical_fifo=(policy == "FIFO"))
                times[policy] = stats["makespan_s"]
                if row["pair"]:
                    runs.append(dict(pair=row["pair"], shuffle_seed=row["shuffle_seed"], slot=slot, policy=labels[policy],
                                     workers=budget, makespan_s=times[policy], tail_s=stats["tail_s"],
                                     peak_active_matrices=stats["peak_active_matrices"]))
                    write_table(out / "runs.csv", runs)
            if row["pair"]:
                fifo, matrix = (times[p] for p in policies)
                pairs.append(dict(**row, fifo_s=fifo, matrix_s=matrix, saved_s=fifo-matrix, saved_pct=100*(fifo-matrix)/fifo))
                write_table(out / "pairs.csv", pairs)
                summary = dict(completed_pairs=len(pairs), fifo_mean_s=mean(p["fifo_s"] for p in pairs),
                               matrix_mean_s=mean(p["matrix_s"] for p in pairs), mean_saved_s=mean(p["saved_s"] for p in pairs),
                               matrix_wins=sum(p["saved_s"] > 0 for p in pairs), fifo_wins=sum(p["saved_s"] < 0 for p in pairs))
                write_table(out / "summary.csv", [summary])
                print(f"Pair {row['pair']}/50: {fifo-matrix:+.2f} s saved, mean {summary['mean_saved_s']:+.2f} s.", flush=True)


def weighted_host_cpu(raw, start, end):
    samples = raw["cpu"]["samples"]
    busy = duration = 0.0
    for prev, curr in zip(samples, samples[1:]):
        if curr["HostPercent"] is not None:
            dt = max(0, min(end, curr["elapsed_s"]) - max(start, prev["elapsed_s"]))
            duration += dt
            busy += dt * curr["HostPercent"]
    return busy / duration if duration else None


def group_series(check, *, critical=False, gated=False, all_groups=False):
    _, refs = load_workload()
    budget = int(subprocess.check_output([DOTNET, DLL, "--physical-cores"], env=ENV, text=True))
    baseline = WITH_CARTPOLE / f"fifo-vs-matrix-elastic-cores-22-50pairs-b{budget}-p1"
    out = WITH_CARTPOLE / f"matrix-next-group-23-first10-b{budget}-p1"
    policy = "MatrixCriticalFinish" if critical else "MatrixNextGroup"
    if critical:
        out = WITH_CARTPOLE / f"matrix-critical-finish-24-retrained-first10-b{budget}-p1"
    if gated:
        prior24 = out
        out = WITH_CARTPOLE / f"matrix-gate-forecast-25-first10-b{budget}-p1"
        policy = "MatrixGateForecast"
    count = 5 if all_groups else 10
    if all_groups:
        prior23 = out
        out = WITH_CARTPOLE / f"matrix-all-groups-23b-first5-b{budget}-p1"
        policy = "MatrixAllGroups"
    with (baseline / "seeds.csv").open() as stream:
        plan = list(csv.DictReader(stream))[:count + 1]
    if [int(r["pair"]) for r in plan] != list(range(count + 1)):
        raise ValueError(f"Expected the warm-up and pairs 1 through {count} from the saved 50-pair series")
    workloads = []
    for r in plan:
        path = baseline / r["manifest"]
        source = path.read_bytes()
        jobs = json.loads(source)
        reference = {}
        if int(r["pair"]):
            for old in ("FIFO", "MatrixElasticCores"):
                raw = read(baseline / arm_filename(path, old, plain_fifo=(old == "FIFO")))
                result = validate(raw, jobs, hashlib.sha256(source).hexdigest(), old, budget, refs, physical_fifo=(old == "FIFO"))
                reference[old] = result["makespan_s"]
                if old == "MatrixElasticCores":
                    reference["cpu"] = weighted_host_cpu(raw, 0, result["makespan_s"])
                    reference["tail"] = result["tail_s"]
        if critical:
            source = with_retrained_predictions(source, CRITICAL_FORECAST)
            jobs = json.loads(source)
        if gated and reference:
            old_path = prior24 / arm_filename(path, "MatrixCriticalFinish")
            if old_path.exists():
                raw = read(old_path)
                if (raw["policy"], raw["manifestHash"], raw["budget"]) != ("MatrixCriticalFinish", hashlib.sha256(source).hexdigest(), budget):
                    raise ValueError(f"Policy 24 reference differs: {old_path}")
                end = max(item["completion"] for item in raw["rows"])
                reference["policy24"] = end
                reference["policy24_cpu"] = weighted_host_cpu(raw, 0, end)
        if all_groups:
            if (prior23 / path.name).read_bytes() != source:
                raise ValueError(f"Input differs from MatrixNextGroup (23): {path.name}")
            if reference:
                raw = read(prior23 / arm_filename(path, "MatrixNextGroup"))
                stats = validate(raw, jobs, hashlib.sha256(source).hexdigest(), "MatrixNextGroup", budget, refs)
                reference["policy23"] = stats["makespan_s"]
                reference["policy23_cpu"] = weighted_host_cpu(raw, 0, stats["makespan_s"])
        workloads.append((path.name, source, jobs, reference))
        print(path.stem, trial(policy)[0], "seed", r["shuffle_seed"], flush=True)
    if check:
        return
    ENV["IE27_SAMPLE_RAM"] = "1"
    out.mkdir(exist_ok=True)
    with (out / ".run.lock").open("a") as lock:
        exclusive(lock, blocking=False)
        write_table(out / "seeds.csv", [{k: r[k] for k in ("pair", "shuffle_seed", "manifest")} for r in plan])
        runs = []
        for r, (filename, source, jobs, reference) in zip(plan, workloads, strict=True):
            path = out / filename
            if path.exists():
                if path.read_bytes() != source:
                    raise ValueError(f"Saved manifest differs: {path}")
            else:
                history.atomic_write(path, lambda stream: stream.write(source.decode()))
            print(f"Running {path.stem} {trial(policy)[0]}", flush=True)
            stats = run_arm(out, path, jobs, policy, budget, refs)
            if not reference:
                continue
            elapsed = stats["makespan_s"]
            raw = read(out / arm_filename(path, policy))
            runs.append(dict(pair=r["pair"], shuffle_seed=r["shuffle_seed"], makespan_s=elapsed,
                             fifo_s=reference["FIFO"], policy22_s=reference["MatrixElasticCores"],
                             saved_vs_fifo_s=reference["FIFO"]-elapsed, saved_vs_22_s=reference["MatrixElasticCores"]-elapsed,
                             tail_s=stats["tail_s"], policy22_tail_s=reference["tail"], promotions=stats["group_promotions"],
                             cpu_pct=weighted_host_cpu(raw, 0, elapsed), policy22_cpu_pct=reference["cpu"],
                             tail_cpu_pct=weighted_host_cpu(raw, elapsed-stats["tail_s"], elapsed)))
            if all_groups:
                runs[-1].update(policy23_s=reference["policy23"], saved_vs_23_s=reference["policy23"]-elapsed,
                                policy23_cpu_pct=reference["policy23_cpu"])
            if gated:
                old_s = reference.get("policy24")
                runs[-1].update(policy24_s=old_s, saved_vs_24_s=old_s-elapsed if old_s is not None else None,
                                policy24_cpu_pct=reference.get("policy24_cpu"))
            write_table(out / "runs.csv", runs)
            summary = {f"mean_{k}": mean(values) if (values := [v[k] for v in runs if v[k] is not None]) else None
                       for k in ("makespan_s", "saved_vs_fifo_s", "saved_vs_22_s", "tail_s", "policy22_tail_s", "cpu_pct",
                                 "policy22_cpu_pct", "tail_cpu_pct")}
            if all_groups:
                summary.update(mean_saved_vs_23_s=mean(v["saved_vs_23_s"] for v in runs),
                               wins_vs_23=sum(v["saved_vs_23_s"] > 0 for v in runs))
            if gated:
                matched = [v["saved_vs_24_s"] for v in runs if v["saved_vs_24_s"] is not None]
                summary.update(matched_24=len(matched), mean_saved_vs_24_s=mean(matched) if matched else None)
            summary.update(completed_runs=len(runs), wins_vs_22=sum(v["saved_vs_22_s"] > 0 for v in runs))
            write_table(out / "summary.csv", [summary])
            print(f"{elapsed:.2f} s, saved vs MatrixElasticCores (22): {runs[-1]['saved_vs_22_s']:+.2f} s", flush=True)


def load_baseline():
    source, refs = load_workload()
    jobs = json.loads(source)
    digest = hashlib.sha256(source).hexdigest()
    times, run_ids = [], set()
    for i in range(1, 51):
        raw = read(BASELINE / f"r{i:02}-FIFO-no-cpu.json")
        if len(set(raw["workers"])) != 10 or raw["runId"] in run_ids:
            raise ValueError(f"Invalid FIFO reference run {i}")
        run_ids.add(raw["runId"])
        times.append(validate(raw, jobs, digest, "FIFO", BUDGET, refs)["makespan_s"])
    return source, refs, times


def with_retrained_predictions(source, forecast=FORECAST):
    snapshot = read(forecast)
    if (snapshot["budget"], snapshot["p"]) != (BUDGET, 1):
        raise ValueError("Prediction snapshot has a different thread configuration")
    estimates = {c["config"]: c for c in snapshot["configurations"]}
    jobs = json.loads(source)
    for job in jobs:
        c = estimates[job["TaskId"].rsplit("-", 1)[0]]
        if ((c["algorithm"], c["environment"], c["maxSteps"], c["seed"], c["group"]) !=
                (job["Algorithm"], job["Environment"], job["MaxSteps"], job["Seed"], job["Group"])
                or not math.isfinite(c["predicted_ms"]) or c["predicted_ms"] <= 0):
            raise ValueError(f"Prediction does not match task {job['TaskId']}")
        job["K"] = c["predicted_ms"]
        if forecast in (PROGRESS_FORECAST, CRITICAL_FORECAST):
            costs = c["duration_by_matrices_ms"]
            if (snapshot.get("policy") != "MatrixProgress" or len(costs) != BUDGET or
                    not all(math.isfinite(value) and value > 0 for value in costs)):
                raise ValueError(f"Invalid progress model for {job['TaskId']}")
            job["DurationByMatrices"] = costs
    return (json.dumps(jobs, indent=2) + "\n").encode()


def report(out, runs, historical, baseline_times=None):
    write_table(out / "runs.csv", runs)
    summary = []
    for label in dict.fromkeys(r["policy"] for r in runs):
        records = [r for r in runs if r["policy"] == label]
        elapsed = mean(r["makespan_s"] for r in records)
        summary.append(dict(policy=label, completed_runs=len(records), mean_makespan_s=elapsed,
                            fifo50_mean_s=historical, seconds_saved_vs_fifo50=historical-elapsed,
                            percent_saved_vs_fifo50=100*(historical-elapsed)/historical))
        if baseline_times is not None:
            n = len(records)
            sd = stdev(r["makespan_s"] for r in records) if n > 1 else None
            fifo_sd = stdev(baseline_times)
            summary[-1].update(fifo_runs=len(baseline_times), fifo_sd_s=fifo_sd, policy_sd_s=sd,
                               unpaired_difference_se_s=math.sqrt(sd**2/n + fifo_sd**2/len(baseline_times))
                               if sd is not None else None)
    write_table(out / "summary.csv", summary)
    return summary


def compare_paired(source, refs, rounds, check, *, forecast, out, policies):
    manifest = source if forecast is None else with_retrained_predictions(source, forecast)
    jobs = json.loads(manifest)
    labels = {p: trial(p)[0] for p in policies}
    print(f"One {labels[policies[0]]} warm-up, then {rounds} alternating pairs of {labels[policies[0]]} and {labels[policies[1]]}. "
          f"Host RAM every 5 s. Results: {out}", flush=True)
    if check:
        return
    ENV["IE27_SAMPLE_RAM"] = "1"
    out.mkdir(exist_ok=True)
    with (out / ".run.lock").open("a") as lock:
        exclusive(lock, blocking=False)
        records = []
        pairs = []
        ram = []
        for i in range(rounds + 1):
            phase = f"r{i:02}" if i else "warmup"
            path = out / f"{phase}.json"
            if path.exists() and path.read_bytes() != manifest:
                raise ValueError(f"Frozen manifest changed: {path}")
            if not path.exists():
                history.atomic_write(path, lambda f: f.write(manifest.decode()))
            order = policies if i % 2 else policies[::-1]
            if i == 0:
                order = policies[:1]
            times = {}
            for policy in order:
                label = labels[policy]
                print(phase, label, flush=True)
                stats = run_arm(out, path, jobs, policy, BUDGET, refs)
                filename = arm_filename(path, policy, plain_fifo=(policy == "FIFO" and jobs[0].get("Group") is not None))
                raw = read(out / filename)
                samples = raw["hostRam"]
                peak = max(sample["UsedPercent"] for sample in samples)
                for sample in samples:
                    ram.append(dict(phase=phase, policy=label, run_id=raw["runId"], **sample))
                write_table(out / "host-ram.csv", ram)
                times[policy] = stats["makespan_s"]
                print(f"{phase} {label}: {times[policy]:.2f} s, peak host RAM {peak:.2f}%", flush=True)
                if i:
                    records.append(dict(pair=i, policy=label, run_id=raw["runId"], makespan_s=times[policy],
                                        tail_s=stats["tail_s"], peak_host_ram_pct=peak, samples=len(samples)))
                    if "FIFOSoft7" in policies:
                        records[-1]["matrices_8plus_s"] = stats["matrices_8plus_s"]
                    write_table(out / "runs.csv", records)
            if i:
                saved = times[policies[0]] - times[policies[1]]
                pairs.append(dict(pair=i, first=labels[order[0]], original_s=times[policies[0]], new_s=times[policies[1]],
                                  saved_s=saved, saved_pct=100 * saved / times[policies[0]]))
                write_table(out / "pairs.csv", pairs)
                summary = []
                for policy in policies:
                    rows = [r for r in records if r["policy"] == labels[policy]]
                    summary.append(dict(policy=labels[policy], runs=len(rows), mean_makespan_s=mean(r["makespan_s"] for r in rows),
                                        mean_tail_s=mean(r["tail_s"] for r in rows),
                                        max_host_ram_pct=max(r["peak_host_ram_pct"] for r in rows)))
                    if "FIFOSoft7" in policies:
                        summary[-1]["mean_matrices_8plus_s"] = mean(r["matrices_8plus_s"] for r in rows)
                write_table(out / "summary.csv", summary)
                print(f"Pair {i}: {saved:+.2f} s saved by {labels[policies[1]]} vs {labels[policies[0]]}. "
                      f"Mean over {len(pairs)} pairs: {mean(p['saved_s'] for p in pairs):+.2f} s.", flush=True)


def critical_manifest(path, check, *, gated=False):
    source = path.read_bytes()
    jobs = json.loads(source)
    if not isinstance(jobs, list) or not jobs:
        raise ValueError("Expected a nonempty list of jobs")
    algorithms = {"numeric-matmul", "random-forest", "q-learning-discrete"}
    for i, job in enumerate(jobs):
        if (job["ArrivalIndex"] != i or job["P"] != 1 or job["Algorithm"] not in algorithms or
                not math.isfinite(job["K"]) or job["K"] <= 0 or
                any(not math.isfinite(v) or v <= 0 for v in (job.get("DurationByMatrices") or []))):
            raise ValueError(f"Invalid workload or duration estimate at arrival {i}")
    if len({j["TaskId"] for j in jobs}) != len(jobs):
        raise ValueError("Task IDs must be unique")
    budget = int(subprocess.check_output([DOTNET, DLL, "--physical-cores"], env=ENV, text=True))
    policy = "MatrixGateForecast" if gated else "MatrixCriticalFinish"
    folder = "matrix-gate-forecast-25" if gated else "matrix-critical-finish-24"
    out = WITH_CARTPOLE / f"{folder}-b{budget}" / hashlib.sha256(source).hexdigest()
    print(f"{trial(policy)[0]}, {len(jobs)} tasks, {budget} workers. Results: {out}", flush=True)
    if check:
        return
    out.mkdir(parents=True, exist_ok=True)
    ENV["IE27_SAMPLE_RAM"] = "1"
    with (out / ".run.lock").open("a") as lock:
        exclusive(lock, blocking=False)
        manifest = out / "workload.json"
        if not manifest.exists():
            history.atomic_write(manifest, lambda stream: stream.write(source.decode()))
        if manifest.read_bytes() != source:
            raise ValueError(f"Saved manifest differs: {manifest}")
        stats = run_arm(out, manifest, jobs, policy, budget, None)
        raw = read(out / arm_filename(manifest, policy))
        stats["cpu_pct"] = weighted_host_cpu(raw, 0, stats["makespan_s"])
        write_table(out / "summary.csv", [stats])
        print(f"Completed in {stats['makespan_s']:.2f} s", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--all-variants", action="store_true", help="Include the five tested variants")
    parser.add_argument("--original-predictions", action="store_true", help="Use K values from the original FIFO manifest")
    parser.add_argument("--check", action="store_true", help="Verify inputs and show the plan without running any tasks")
    parser.add_argument("--matrix-critical-retrained-10", action="store_true", help="Retrained MatrixCriticalFinish (24), warm-up and saved pairs 1–10")
    parser.add_argument("--gate-forecast-10", action="store_true", help="MatrixGateForecast (25) on the ten historical comparison seeds")
    parser.add_argument("--gate-forecast-manifest", type=Path, help="MatrixGateForecast (25) on an arbitrary workload manifest")
    parser.add_argument("--critical-manifest", type=Path, help="Run MatrixCriticalFinish (24) on a supplied workload JSON")
    parser.add_argument("--fifo-vs-matrix-cores-50", action="store_true",
                        help="50 randomized, order-balanced pairs of FIFO (01) and MatrixElasticCores (22)")
    parser.add_argument("--matrix-all-groups-5", action="store_true", help="MatrixAllGroups (23b) on the first five saved MatrixNextGroup (23) inputs after warm-up")
    parser.add_argument("--matrix-next-group-10", action="store_true",
                        help="One warm-up and the first ten saved paired seeds for MatrixNextGroup (23)")
    parser.add_argument("--fifo-random-six", action="store_true",
                        help="One FIFO (01) warm-up followed by six measured runs, each with its own shuffle seed")
    parser.add_argument("--matrix-elastic7-random-six", action="store_true",
                        help="One MatrixElastic7 (20) warm-up and six runs matched to saved shuffled FIFO (01) runs")
    parser.add_argument("--matrix-elastic-cores-random-six", action="store_true",
                        help="MatrixElasticCores (22): one worker per physical core, one warm-up and six shuffled runs")
    parser.add_argument("--family-last-long", action="store_true", help="Compare FamilyFIFO (07) and FamilyFIFOLastLong (08) with host RAM sampling")
    parser.add_argument("--block20-only", action="store_true",
                        help="One CpuBandsBlock20Matrix (11) warm-up and three timed runs against the saved FIFO mean")
    parser.add_argument("--fifo-vs-12b", action="store_true", help="FIFO (01) versus CpuBandsBlock20MatrixWait999 (12b) after a FIFO (01) warm-up")
    parser.add_argument("--pairs", type=int, help="Number of measured pairs (default 6 for FamilyFIFO (07) or 10 for FIFO (01) vs 12b)")
    parser.add_argument("--selected-eight", action="store_true",
                        help="One block-20 warm-up, then eight measured runs per selected policy")
    parser.add_argument("--matrix-lookahead", action="store_true",
                        help="One MatrixLookahead (15) warm-up and six timed runs versus the historical FIFO (01), 50 runs")
    parser.add_argument("--matrix-progress", action="store_true",
                        help="One MatrixProgress (16) warm-up and six timed runs versus historical FIFO")
    parser.add_argument("--fifo-soft7", action="store_true", help="One FIFO (01) warm-up, then eight pairs of FIFO (01) and FIFOSoft7 (17)")
    matrix_slots = parser.add_mutually_exclusive_group()
    matrix_slots.add_argument("--matrix-pairs4", action="store_true",
                              help="One MatrixPairs4 (18) warm-up and six measured runs versus historical FIFO (01)")
    matrix_slots.add_argument("--matrix-balance6", action="store_true",
                              help="One MatrixBalance6 (19) warm-up and six measured runs versus historical FIFO (01)")
    matrix_slots.add_argument("--matrix-elastic7", action="store_true",
                              help="One MatrixElastic7 (20) warm-up and six measured runs versus historical FIFO (01)")
    matrix_slots.add_argument("--matrix-early8", action="store_true",
                              help="One MatrixEarly8 (21) warm-up and six measured runs versus historical FIFO (01)")
    args = parser.parse_args()
    if args.gate_forecast_10 or args.gate_forecast_manifest:
        option = "gate_forecast_10" if args.gate_forecast_10 else "gate_forecast_manifest"
        if any(v is not None and v is not False for k, v in vars(args).items() if k not in (option, "check")):
            parser.error("Choose a single gate forecast mode, optionally with --check")
        if args.gate_forecast_10:
            return group_series(args.check, critical=True, gated=True)
        return critical_manifest(args.gate_forecast_manifest, args.check, gated=True)
    if args.matrix_critical_retrained_10:
        if any(v is not None and v is not False for k, v in vars(args).items() if k not in ("matrix_critical_retrained_10", "check")):
            parser.error("--matrix-critical-retrained-10 can only be combined with --check")
        return group_series(args.check, critical=True)
    if args.critical_manifest:
        if any(v is not None and v is not False for k, v in vars(args).items() if k not in ("critical_manifest", "check")):
            parser.error("--critical-manifest can only be combined with --check")
        return critical_manifest(args.critical_manifest, args.check)
    if args.matrix_all_groups_5:
        if any(v is not None and v is not False for k, v in vars(args).items() if k not in ("matrix_all_groups_5", "check")):
            parser.error("--matrix-all-groups-5 can only be combined with --check")
        return group_series(args.check, all_groups=True)
    if args.matrix_next_group_10:
        if any(v is not None and v is not False for k, v in vars(args).items() if k not in ("matrix_next_group_10", "check")):
            parser.error("--matrix-next-group-10 can only be combined with --check")
        return group_series(args.check)
    if args.fifo_vs_matrix_cores_50:
        if any(v is not None and v is not False for k, v in vars(args).items() if k not in ("fifo_vs_matrix_cores_50", "check")):
            parser.error("--fifo-vs-matrix-cores-50 can only be combined with --check")
        return paired_cores_50(args.check)
    for option, policy in (("fifo_random_six", "FIFO"), ("matrix_elastic7_random_six", "MatrixElastic7"),
                           ("matrix_elastic_cores_random_six", "MatrixElasticCores")):
        if getattr(args, option):
            if any(v is not None and v is not False for k, v in vars(args).items() if k not in (option, "check")):
                parser.error(f"--{option.replace('_', '-')} can only be combined with --check")
            return randomized_runs(args.check, policy)
    matrix_suite = args.matrix_pairs4 or args.matrix_balance6 or args.matrix_elastic7 or args.matrix_early8
    if matrix_suite and (args.pairs is not None or any(value for name, value in vars(args).items()
                         if name not in ("matrix_pairs4", "matrix_balance6", "matrix_elastic7", "matrix_early8", "check", "pairs"))):
        parser.error("The matrix-slot policies use their own six-run schedule")
    if args.fifo_soft7:
        if any((args.all_variants, args.original_predictions, args.family_last_long, args.block20_only,
                args.selected_eight, args.fifo_vs_12b, args.matrix_progress, args.matrix_lookahead, args.pairs is not None)):
            parser.error("--fifo-soft7 uses eight pairs and the original FIFO workload")
        return compare_paired(*load_workload(), 8, args.check, forecast=None,
                              out=WITH_CARTPOLE / "fifo-vs-soft7-8pairs", policies=["FIFO", "FIFOSoft7"])
    lookahead = args.matrix_progress or args.matrix_lookahead
    if args.matrix_progress and args.matrix_lookahead:
        parser.error("Select a single lookahead policy")
    if lookahead and any((args.all_variants, args.original_predictions, args.family_last_long,
                                      args.block20_only, args.selected_eight, args.fifo_vs_12b, args.pairs is not None)):
        parser.error("The lookahead comparisons use a fixed six-run schedule")
    if args.selected_eight and (args.block20_only or args.all_variants or args.original_predictions or args.family_last_long or args.pairs is not None):
        parser.error("--selected-eight uses its own fixed schedule and prediction snapshot")
    if args.block20_only and (args.all_variants or args.original_predictions or args.family_last_long or args.pairs is not None):
        parser.error("--block20-only uses the fixed three-run comparison and the fifo50-retrained predictions")
    if args.pairs is not None and (not (args.family_last_long or args.fifo_vs_12b) or args.pairs < 1):
        parser.error("--pairs requires a paired comparison and a positive count")
    if args.family_last_long and (args.original_predictions or args.all_variants):
        parser.error("The family comparison uses the two FamilyFIFO rules and the policy30 snapshot")
    if args.fifo_vs_12b:
        if args.all_variants or args.original_predictions or args.block20_only or args.selected_eight or args.family_last_long:
            parser.error("--fifo-vs-12b uses the two specified policies and the fifo50-retrained snapshot")
        return compare_paired(*load_workload(), args.pairs or 10, args.check, forecast=FORECAST,
                              out=FORECAST.parent / "fifo-vs-12b", policies=["FIFO", "CpuBandsBlock20MatrixWait999"])
    if args.family_last_long:
        series = WITH_CARTPOLE / "series/policy30-retrained"
        return compare_paired(*load_workload(), args.pairs or REPEATS, args.check,
                              forecast=series / "predictions-b10-p1.json", out=series / "family-last-long",
                              policies=["FamilyFIFO", "FamilyFIFOLastLong"])
    source, refs, baseline_times = load_baseline()
    historical = mean(baseline_times)
    model = "original" if args.original_predictions else "retrained"
    if args.matrix_lookahead:
        files = {arm_filename(BASELINE / f"r{i:02}.json", policy, cap, no_wait)
                 for i in range(1, 9) for _, policy, cap, no_wait in SELECTED}
        manifest = fitted_manifest(source, files)
        model = "matrix-conditioned"
    elif args.matrix_progress or matrix_suite:
        manifest = with_retrained_predictions(source, PROGRESS_FORECAST)
        model = "retrained"
    else:
        manifest = source if args.original_predictions else with_retrained_predictions(source)
    jobs = json.loads(manifest)
    suite = BASE + VARIANTS if args.all_variants else BASE
    out = WITH_CARTPOLE / f"policy-comparison-{len(suite)}x{REPEATS}-{model}"
    repeats = REPEATS
    if args.block20_only:
        suite = [variant for variant in VARIANTS if variant[1:] == ("CpuBandsBlock20Matrix", None, False)]
        repeats = 3
        out = FORECAST.parent / "cpu-bands-block20-matrix-3runs"
        ENV["IE27_SAMPLE_RAM"] = "1"
        print("CpuBandsBlock20Matrix (11) only, one warm-up excluded from the mean, host RAM sampled every 5 s.")
    if args.selected_eight:
        suite = SELECTED
        repeats = 8
        out = FORECAST.parent / "selected-policies-8runs"
        ENV["IE27_SAMPLE_RAM"] = "1"
        print("One block-20 warm-up, excluded from the means. Host RAM sampled every 5 s.")
        print("Policies: " + ", ".join(config[0] for config in suite))
    if lookahead:
        policy = "MatrixProgress" if args.matrix_progress else "MatrixLookahead"
        suite = [trial(policy)]
        out = WITH_CARTPOLE / ("matrix-progress-6runs" if args.matrix_progress else "matrix-lookahead-6runs")
        ENV["IE27_SAMPLE_RAM"] = "1"
        print(f"One {suite[0][0]} warm-up excluded. Host RAM sampled every 5 s.")
    if matrix_suite:
        if args.matrix_early8:
            suite, folder = [trial("MatrixEarly8")], "matrix-early8-21-6runs"
        elif args.matrix_elastic7:
            suite, folder = [trial("MatrixElastic7")], "matrix-elastic7-20-6runs"
        elif args.matrix_balance6:
            suite, folder = [trial("MatrixBalance6", 6)], "matrix-balance6-19-6runs"
        else:
            suite, folder = [trial("MatrixPairs4", 4)], "matrix-pairs4-18-6runs"
        out = WITH_CARTPOLE / folder
        ENV["IE27_SAMPLE_RAM"] = "1"
        print(f"One {suite[0][0]} warm-up excluded. Host RAM sampled every 5 s.")
    warmed = matrix_suite or args.selected_eight or args.block20_only or lookahead
    print(f"{len(suite)} policies × {repeats} measured runs, 120 tasks per run, 10 workers, P=1, {model} K.")
    print(f"Historical FIFO (01) mean: {historical:.2f} s (50 runs). Results: {out}")
    if args.check:
        return
    out.mkdir(exist_ok=True)
    with (out / ".run.lock").open("a") as lock:
        try:
            exclusive(lock, blocking=False)
        except BlockingIOError:
            raise SystemExit(f"Comparison already running in {out}")
        runs = []
        ram = []
        for number in range(0 if warmed else 1, repeats + 1):
            phase = f"r{number:02}" if number else "warmup"
            path = out / f"{phase}.json"
            if path.exists() and path.read_bytes() != manifest:
                raise ValueError(f"Frozen workload or predictions changed: {path}")
            if not path.exists():
                history.atomic_write(path, lambda stream: stream.write(manifest.decode()))
            # Rotate the first policy each round to spread early/late timing effects.
            offset = (number - 1) % len(suite)
            order = suite[offset:] + suite[:offset]
            if number == 0:
                order = suite if lookahead or matrix_suite else [config for config in suite if config[1:] == ("CpuBandsBlock20Matrix", None, False)]
            for slot, (label, policy, cap, no_wait) in enumerate(order, 1):
                print(f"{phase}, {label}", flush=True)
                stats = run_arm(out, path, jobs, policy, BUDGET, refs, cap, no_wait)
                row = dict(round=number, slot=slot, policy=label, makespan_s=stats["makespan_s"])
                if warmed:
                    raw = read(out / arm_filename(path, policy, cap, no_wait))
                    samples = raw["hostRam"]
                    if matrix_suite:
                        row.update(peak_active_matrices=stats["peak_active_matrices"], tail_s=stats["tail_s"])
                    if args.matrix_elastic7 or args.matrix_early8:
                        row["matrices_8plus_s"] = stats["matrices_8plus_s"]
                    row["peak_host_ram_pct"] = max(sample["UsedPercent"] for sample in samples)
                    ram.extend(dict(phase=phase, policy=label, run_id=raw["runId"], **sample) for sample in samples)
                    write_table(out / "host-ram.csv", ram)
                if number:
                    runs.append(row)
                    summary = report(out, runs, historical, baseline_times if lookahead or matrix_suite else None)
                print(f"{label}: {stats['makespan_s']:.2f} s", flush=True)
        for item in summary:
            print(f"{item['policy']}: {item['mean_makespan_s']:.2f} s mean; "
                  f"{item['seconds_saved_vs_fifo50']:+.2f} s saved vs historical FIFO (01)")


if __name__ == "__main__":
    main()
