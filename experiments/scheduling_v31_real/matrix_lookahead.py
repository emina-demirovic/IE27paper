"""Frozen launch-conditioned estimates and an independent replay of the dispatcher."""
import csv
import json
import math
from collections import defaultdict
from itertools import chain
from pathlib import Path
from statistics import median

import attempt_history as history


def fitted_manifest(source, training_files):
    jobs = json.loads(source)
    by_name = {j["TaskId"]: j for j in jobs}
    seen = defaultdict(set)
    ids = {}
    buckets = defaultdict(lambda: defaultdict(list))
    configs = defaultdict(lambda: defaultdict(list))
    with history.DATASET.open(newline="") as stream:
        for row in csv.DictReader(stream):
            if "selected-policies-8runs/" not in row["source_result"]:
                continue
            path = Path(row["source_result"])
            if path.parent.name != "selected-policies-8runs" or path.name not in training_files:
                continue
            if row["status"] != "Completed" or row["attempt"] != "1":
                continue
            name = row["task_id"]
            job = by_name[name]
            run = row["run_id"]
            count = int(row["active_matrices_before"])
            duration = float(row["execution_duration_ms"])
            if (not run or ids.setdefault(path.name, run) != run or name in seen[run]
                    or (row["host_id"], row["budget"], row["p"], row["worker_count"]) != (history.HOST, "10", "1", "10")
                    or (row["algorithm"], row["environment"], int(row["max_steps"]), int(row["seed"]), int(row["arrival_index"])) !=
                       (job["Algorithm"], job["Environment"], job["MaxSteps"], job["Seed"], job["ArrivalIndex"])
                    or not 0 <= count < 10 or not math.isfinite(duration) or duration <= 0):
                raise ValueError(f"Invalid matrix training observation in {path.name}: {name}")
            seen[run].add(name)
            config = name.rsplit("-", 1)[0]
            configs[config][run].append(duration)
            buckets[config, count][run].append(duration)
    if (set(ids) != training_files or len(seen) != len(training_files)
            or any(names != by_name.keys() for names in seen.values())):
        raise ValueError("Incomplete selected-policies-8runs training history")
    for job in jobs:
        config = job["TaskId"].rsplit("-", 1)[0]
        prior = median(median(v) for v in configs[config].values())
        job["K"] = prior
        costs = []
        for count in range(10):
            cells = buckets[config, count]
            # Weight each run once, and shrink sparse cells toward the configuration median.
            observed = median(median(v) for v in cells.values()) if cells else prior
            costs.append((len(cells) * observed + 2 * prior) / (len(cells) + 2))
        job["DurationByMatrices"] = costs
    return (json.dumps(jobs, indent=2) + "\n").encode()


def choose(pending, active_slots, capacity):
    """Replay the two candidate continuations. Times are milliseconds from the last ledger event."""
    first = pending[0]
    def is_matrix(job):
        return job["Algorithm"] == "numeric-matmul"

    other = next((j for j in pending if is_matrix(j) != is_matrix(first)), None)
    if other is None:
        return first

    def finish(candidate):
        active = list(active_slots)
        now = 0
        for job in chain([candidate], (j for j in pending if j is not candidate)):
            if len(active) == capacity:
                now = min(end for end, _ in active)
                active = [(end, matrix) for end, matrix in active if end > now]
            cost = job["DurationByMatrices"][sum(matrix for _, matrix in active)]
            active.append((now + cost, is_matrix(job)))
        return max(end for end, _ in active)

    return other if finish(other) + 1e-6 < finish(first) else first
