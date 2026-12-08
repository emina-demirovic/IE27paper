"""Calibrate normalized throughput for the local worker pool using real worker jobs."""
import json
import random
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from statistics import mean, median
from threading import Barrier

from attempt_history import atomic_write
from benchmark import ENV, PYTHON, REPO
from policy_catalog import core_matrix_slots

FAMILIES = ("numeric-matmul", "random-forest", "q-learning-discrete")
WINDOW = 12
REPEATS = 2


def key(counts):
    return ",".join(map(str, counts))


def measure(counts, probes, *, whole_batch=False):
    slots = [i for i, count in enumerate(counts) for _ in range(count)]
    start = []
    script = REPO / "src/Worker/Scripts/run_experiment.py"

    def run(i):
        job = probes[i]
        # Each slot keeps launching the same worker workload throughout the window.
        barrier.wait()
        begin = start[0]
        stop = begin + WINDOW
        credit = 0.0
        while (before := time.perf_counter()) < stop or whole_batch:
            subprocess.run([str(PYTHON), str(script), "--experiment-id", "mix-calibration",
                            "--algorithm", job["Algorithm"], "--environment", job["Environment"],
                            "--max-steps", str(job["MaxSteps"]), "--seed", str(job["Seed"])],
                           check=True, env=ENV, stdout=subprocess.DEVNULL, timeout=480)
            after = time.perf_counter()
            if whole_batch:
                return i, after - begin
            # Fractional credit for the last job straddling the end of the window.
            credit += (min(stop, after) - before) / (after - before)
        return i, credit / WINDOW

    barrier = Barrier(len(slots), action=lambda: start.append(time.perf_counter()))
    with ThreadPoolExecutor(max_workers=len(slots)) as pool:
        rates = [0.0] * len(FAMILIES)
        measurements = list(pool.map(run, slots))
        if whole_batch:
            elapsed = max(duration for _, duration in measurements)
            return [count / elapsed for count in counts]
        for i, rate in measurements:
            rates[i] += rate
    return rates


def calibrated_scores(root, template, workers, *, reuse_mix=False):
    path = root / "mix-calibration.json"
    probes = [min((j for j in template if j["Algorithm"] == family), key=lambda j: j["K"])
              for family in FAMILIES]
    settings = dict(version=1, workers=workers, seconds=WINDOW, repeats=REPEATS,
                    probes=[{k: j[k] for k in ("Algorithm", "Environment", "MaxSteps", "Seed")} for j in probes])
    data = json.loads(path.read_text()) if path.exists() else dict(settings=settings, samples={})
    if reuse_mix and not path.exists():
        for previous in sorted(root.parent.glob("*-01-22-31-*/mix-calibration.json")):
            cached = json.loads(previous.read_text())
            if cached["settings"] == settings:
                data = dict(cached, reused_from=previous.parent.name)
                atomic_write(path, lambda f: json.dump(data, f))
                break
    if data["settings"] != settings:
        raise ValueError(f"Incompatible calibration: {path}")
    states = [(m, f, c) for m in range(workers + 1) for f in range(workers - m + 1)
              for c in range(workers - m - f + 1) if m + f + c]
    samples = data["samples"]
    rng = random.Random(31)
    for repeat in range(REPEATS):
        rng.shuffle(states)
        for counts in states:
            trials = samples.setdefault(key(counts), [])
            if len(trials) > repeat:
                continue
            print(f"Calibration 31: {counts} ({repeat + 1}/{REPEATS})", flush=True)
            trials.append(measure(counts, probes))
            atomic_write(path, lambda f: json.dump(data, f))
    solo = [median(row[i] for row in samples[key([int(i == j) for j in range(3)])]) for i in range(3)]
    # Units: estimated solo-worker seconds completed per wall-clock second.
    return {"0,0,0": 0, **{state: round(1_000_000 * mean(sum(r / s for r, s in zip(row, solo))
                                                        for row in trials))
                            for state, trials in samples.items()}}


def long_matrix_rates(root, template, workers):
    # Compare sustained long-job throughput at each elastic slot count, giving
    # each distinct long configuration equal weight relative to its base rate.
    base = core_matrix_slots(workers)
    probes = {(j["Environment"], j["MaxSteps"]): j for j in template
              if j["Algorithm"] == FAMILIES[0] and j["Group"] == "long"}
    if not probes:
        raise ValueError("Policy 32 requires long matrix probes")
    path = root / "long-matrix-calibration.json"
    settings = dict(workers=workers, base=base, repeats=REPEATS, method="full-batch",
                    probes=[[env, steps, probes[env, steps]["Seed"]] for env, steps in sorted(probes)])
    data = json.loads(path.read_text()) if path.exists() else dict(settings=settings, samples={})
    if data["settings"] != settings:
        raise ValueError(f"Incompatible calibration: {path}")
    samples = data["samples"]
    order = [(config, n) for config in sorted(probes) for n in range(base, workers + 1)]
    rng = random.Random(32)
    for repeat in range(REPEATS):
        rng.shuffle(order)
        for (env, steps), n in order:
            trials = samples.setdefault(f"{env}/{steps}/{n}", [])
            if len(trials) <= repeat:
                print(f"Calibration 32: {n} x {env}/{steps} ({repeat + 1}/{REPEATS})", flush=True)
                trials.append(measure((n, 0, 0), [probes[env, steps]], whole_batch=True)[0])
                atomic_write(path, lambda f: json.dump(data, f))
    return {str(n): mean(mean(samples[f"{env}/{steps}/{n}"]) / mean(samples[f"{env}/{steps}/{base}"])
                         for env, steps in probes) for n in range(base, workers + 1)}


def choose(pending, active, scores):
    counts = [sum(j["Algorithm"] == family for j in active) for family in FAMILIES]
    baseline = scores[key(counts)]
    gain = {}
    for i, family in enumerate(FAMILIES):
        if any(j["Algorithm"] == family for j in pending):
            after = counts.copy()
            after[i] += 1
            gain[family] = scores[key(after)] - baseline
    return max((j for j in pending if gain[j["Algorithm"]] >= 0),
               key=lambda j: (gain[j["Algorithm"]], j["K"], -j["ArrivalIndex"]), default=None)
