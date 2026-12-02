"""Fit and freeze K and per-configuration progress rates from past measured batches."""
import argparse
import csv
import hashlib
import io
import json
import tempfile
from collections import defaultdict
from pathlib import Path

import numpy as np
from scipy.optimize import lsq_linear

import attempt_history as history
from compare_fifo50 import BASELINE, CRITICAL_FORECAST, PROGRESS_FORECAST, WITH_CARTPOLE, load_workload


def training_runs(jobs):
    runs = defaultdict(dict)
    paths = {}
    with history.DATASET.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        stream.seek(0)
        for row in csv.DictReader(io.TextIOWrapper(stream, encoding="utf-8-sig", newline="")):
            if (row["source"], row["host_id"], row["budget"], row["p"], row["worker_count"],
                    row["attempt"], row["status"]) != ("scheduling", history.HOST, "10", "1", "10", "1", "Completed"):
                continue
            path = Path(row["source_result"])
            if path.parent.name == BASELINE.name or row["policy"] == "MatrixProgress" or not row["pair"]:
                continue
            run = row["run_id"]
            name = row["task_id"]
            if not run or name in runs[run] or paths.setdefault(run, path) != path:
                raise ValueError(f"Ambiguous attempt in {path}")
            runs[run][name] = (row["algorithm"], row["environment"], int(row["max_steps"]), int(row["seed"]))
    expected = {j["TaskId"]: (j["Algorithm"], j["Environment"], j["MaxSteps"], j["Seed"]) for j in jobs}
    return digest, {run: paths[run] for run, tasks in runs.items() if tasks == expected}


def exposures(raw, jobs):
    """Milliseconds in each *other-active-matrices* bin over the entire reservation."""
    bins = {name: np.zeros(10) for name in jobs}
    active, started = set(), set()
    prior = raw["events"][0]["Ticks"]
    for event in raw["events"]:
        name, tick = event["Task"], event["Ticks"]
        elapsed = (tick - prior) * 1000 / raw["ticksPerSecond"]
        if elapsed < 0 or event["Attempt"] != 1:
            raise ValueError("Invalid reservation timeline")
        matrices = sum(jobs[n] for n in active)
        for n in active:
            bins[n][matrices - jobs[n]] += elapsed
        if event["Delta"] == 1 and name not in started and len(active) < 10:
            started.add(name)
            active.add(name)
        elif event["Delta"] == -1 and name in active:
            active.remove(name)
        else:
            raise ValueError(f"Invalid reservation for {name}")
        prior = tick
    if active or started != jobs.keys() or any(v.sum() <= 0 for v in bins.values()):
        raise ValueError("Incomplete reservation timeline")
    return bins


def fit_costs(samples):
    # Solve sum(exposure_ms[m] * rate[m]) = 1 per completed task.
    # Scale by a typical duration; pull sparse bins toward a common rate
    # (two prior observations per bin) and smooth adjacent bins.
    x = np.asarray(samples)
    scale = np.median(x.sum(axis=1))
    identity = np.eye(10)
    design = np.vstack([x / scale, np.sqrt(2) * identity, np.diff(identity, axis=0)])
    target = np.r_[np.ones(len(x)), np.full(10, np.sqrt(2)), np.zeros(9)]
    result = lsq_linear(design, target, bounds=(0.05, 20))
    if not result.success:
        raise ValueError(result.message)
    return (scale / result.x).tolist()


def train(critical=False):
    jobs = json.loads(load_workload()[0])
    digest, runs = training_runs(jobs)
    if not runs:
        raise ValueError("No matching measured batches")
    target = CRITICAL_FORECAST if critical else PROGRESS_FORECAST
    excluded_orders = set()
    if critical:
        series = WITH_CARTPOLE / "fifo-vs-matrix-elastic-cores-22-50pairs-b10-p1"
        for number in range(11):
            name = f"r{number:02}.json" if number else "warmup.json"
            excluded_orders.add(tuple(j["TaskId"] for j in json.loads((series / name).read_bytes())))
        selected = {}
        for run, path in runs.items():
            manifest = path.with_name(path.name.split("-")[0] + ".json")
            order = tuple(j["TaskId"] for j in json.loads(manifest.read_bytes()))
            if order not in excluded_orders:
                selected[run] = path
        runs = selected
    matrix = {j["TaskId"]: j["Algorithm"] == "numeric-matmul" for j in jobs}
    observations = defaultdict(list)
    for run, path in sorted(runs.items()):
        raw = json.loads(path.read_bytes())
        run_id = raw.get("runId") or hashlib.sha256(json.dumps(raw["events"], sort_keys=True).encode()).hexdigest()
        if run_id != run or raw["budget"] != 10 or len(set(raw["workers"])) != 10:
            raise ValueError(f"Run identity mismatch for {path}")
        for name, times in exposures(raw, matrix).items():
            observations[name.rsplit("-", 1)[0]].append(times)
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "predictions.json"
        solo = json.loads((WITH_CARTPOLE / "predictions.json").read_bytes())
        history.freeze(path, solo, 10, training_runs=set(runs))
        snapshot = json.loads(path.read_bytes())
    if digest != snapshot["dataset_sha256"]:
        raise RuntimeError("Attempts changed during training. Retry with the same data.")
    for config in snapshot["configurations"]:
        config["duration_by_matrices_ms"] = fit_costs(observations[config["config"]])
    snapshot.update(policy="MatrixProgress", rate_method="regularized positive rate fit to reservation exposure",
                    training_runs=sorted(runs), training_tasks=sum(map(len, observations.values())),
                    excluded="historical FIFO-50, warm-ups and MatrixProgress")
    if critical:
        snapshot["excluded"] += ", saved first ten task orders and their warm-up across all policies"
    target.parent.mkdir(parents=True, exist_ok=True)
    history.atomic_write(target, lambda f: json.dump(snapshot, f, indent=2))
    print(f"Trained on {len(runs)} measured batches, {snapshot['training_tasks']} tasks. Saved {target}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--critical-first10", action="store_true")
    train(parser.parse_args().critical_first10)
