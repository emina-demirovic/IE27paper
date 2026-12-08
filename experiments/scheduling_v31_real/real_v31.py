"""Compare fixed-budget FIFO with CPU-adaptive V3.1 on the expanded CartPole workload."""
import argparse
from benchmark_locks import exclusive, writer_lock
import hashlib
import json
import math
import os
import re
import shutil
import statistics
import tempfile
import uuid
from pathlib import Path
from datetime import datetime, timezone

import attempt_history as history
import mix_model
import mix_throughput
import matrix_lookahead
import matrix_progress
from policy_catalog import MATRIX_SLOT_POLICIES, core_matrix_slots
import subprocess
import sys

from benchmark import DOTNET, ENV, PYTHON, ROOT, save
from expanded_calibration import WITH_CARTPOLE
from expanded_pairs import manifest, read, write_table

RUNNER = ROOT
DLL = RUNNER / "bin/Debug/net10.0/RealV31.dll"


def matrix_config(job):
    return (job["Environment"], job["MaxSteps"])


def family_candidate(pending, family, active, long_configs, promote_last=False):
    candidates = [j for j in pending if j["Algorithm"] == family]
    if family != "numeric-matmul":
        return candidates[0]
    if promote_last:
        long_pending = [j for j in candidates if matrix_config(j) in long_configs]
        if len(long_pending) == 1:
            return long_pending[0]
    long_running = sum(j["Algorithm"] == family and matrix_config(j) in long_configs for j in active)
    if long_running < 2:
        return max(candidates, key=lambda j: j["K"])
    return next((j for j in candidates if matrix_config(j) not in long_configs), candidates[0])


def band_target(load, no_wait_at_99=False, gate_percent=99):
    if load is None or (not no_wait_at_99 and load >= gate_percent):
        return None
    if load < 60:
        return "long"
    return "medium" if load < 87.5 else "short"


def band_waits(raw, job_count, capacity):
    # Wall time, counted once even when several workers could accept a job.
    # Replay the gate only while there is queued work and spare capacity.
    start = raw["startTicks"]
    frequency = raw["ticksPerSecond"]
    expiry = round(raw["cpu"]["options"]["Stale"] * frequency)
    timeline = [(s["Ticks"], 0, s) for s in raw["cpu"]["samples"]]
    timeline.extend((e["Ticks"], seq, e) for seq, e in enumerate(raw["events"], 1))
    dispatch = {d["Seq"]: d for d in raw["cpu"]["band_dispatch"]}
    last, sample, used = start, None, 0
    active, pending = 0, job_count
    freshness = high = 0
    for tick, seq, item in sorted(timeline, key=lambda x: (x[0], x[1])):
        if tick > last and pending and active < capacity:
            if sample is None or sample["Ticks"] <= used:
                freshness += tick - last
            elif active:
                fresh_end = min(tick, sample["Ticks"] + expiry)
                duration = max(0, fresh_end - last)
                pct = sample["SmoothedHostPercent"]
                if pct is None:
                    freshness += duration
                elif not raw.get("noWaitAt99", False) and pct >= raw.get("bandGatePercent", 99):
                    high += duration
                freshness += tick - last - duration
        last = max(last, tick)
        if seq == 0:
            sample = item
        else:
            active += item["Delta"]
            if item["Delta"] > 0:
                used = dispatch[seq]["SampleTicks"]
                pending -= 1
    return dict(wait_sample_s=freshness/frequency, wait_high_cpu_s=high/frequency)


def balanced_matrix_groups(ranked, slots):
    """Assign the largest remaining K to the lightest group that still has room."""
    counts = [0] * ((len(ranked) + slots - 1) // slots)
    totals = [0] * len(counts)
    groups = {}
    for job in ranked:
        group = min((i for i, n in enumerate(counts) if n < slots), key=totals.__getitem__)
        groups[job["TaskId"]] = group
        counts[group] += 1
        totals[group] += math.floor(job["K"] + 0.5)
    return groups


def middle_duration(rows, jobs):
    weights = {j["TaskId"]: j["K"] for j in jobs}
    total = sum(weights.values())
    done = 0
    first = None
    for row in sorted(rows, key=lambda r: r["completion"]):
        done += weights[row["Name"]]
        if first is None and done >= total / 4:
            first = row["completion"]
        if done >= 3 * total / 4:
            return row["completion"] - first
    raise ValueError("Missing completions for middle interval")


def validate(raw, jobs, digest, policy, budget, references, matrix_cap=None, no_wait_at_99=False, *, physical_fifo=False):
    if (raw["policy"], raw["budget"], raw["manifestHash"]) != (policy, budget, digest):
        raise ValueError("Saved execution does not match this manifest, policy or budget")
    if raw.get("noWaitAt99", False) != no_wait_at_99:
        raise ValueError("Saved execution used a different CPU admission threshold")
    if raw.get("matrixCap") != matrix_cap:
        raise ValueError("Saved execution used a different matrix limit")
    if (physical_fifo or policy in ("MixRollout", "MixThroughput", "MatrixElasticCores", "BalancedMix", "MatrixAllGroups", "MatrixNextGroup", "MatrixCriticalFinish", "MatrixGateForecast")) and len(set(raw["workers"])) != budget:
        raise ValueError("Worker pool does not match the physical core budget")
    by_name = {j["TaskId"]: j for j in jobs}
    rows = raw["rows"]
    if len(rows) != len(jobs) or {r["Name"] for r in rows} != set(by_name):
        raise ValueError("Incomplete or duplicated results")
    expected = jobs if policy in ("FIFO", "FIFOSoft7", "FamilyFIFO", "FamilyFIFOLastLong") else sorted(jobs, key=lambda j: (-j["K"], j["ArrivalIndex"]))
    ranked_matrices = sorted((j for j in jobs if j["Algorithm"] == "numeric-matmul"),
                             key=lambda j: (-j["K"], j["ArrivalIndex"]))
    long_configs = set(list(dict.fromkeys(matrix_config(j) for j in ranked_matrices))[:2])
    block_size = history.BAND_BLOCKS.get(policy)
    bands = policy == "CpuBands" or block_size is not None
    gate_percent = 99.9 if policy == "CpuBandsBlock20MatrixWait999" else 99
    if bands and not no_wait_at_99 and raw.get("bandGatePercent", 99) != gate_percent:
        raise ValueError("Saved execution used a different CPU gate")
    bonus_ms = raw.get("matrixPriorityBonusMs", 0)
    if bonus_ms != (3000 if (block_size or 0) >= 20 else 0):
        raise ValueError("Unexpected matrix priority bonus")
    priority_k = {j["TaskId"]: j["K"] for j in jobs}
    for j in jobs:
        if j["Algorithm"] == "numeric-matmul" and matrix_config(j) in (("matrix-1536", 945), ("matrix-1600", 900)):
            priority_k[j["TaskId"]] += bonus_ms
    without_sampler = policy in ("LPT", "LPT-KP", "MatrixLookahead", "MatrixProgress", "FIFOSoft7", "MixThroughput", "MixRollout") or (policy == "FIFO" and jobs[0].get("Group") is not None)
    cpu = raw["cpu"]
    if without_sampler and cpu is not None:
        raise ValueError("Expected CPU sampling to be disabled")
    matrix_pairs = policy in MATRIX_SLOT_POLICIES
    if matrix_pairs:
        elastic = policy in ("MatrixElastic7", "MatrixEarly8", "MatrixElasticCores", "BalancedMix", "MatrixAllGroups", "MatrixNextGroup", "MatrixCriticalFinish", "MatrixGateForecast")
        base_slots = {"MatrixPairs4": 4, "MatrixBalance6": 6, "MatrixElastic7": 7, "MatrixEarly8": 8,
                      "BalancedMix": core_matrix_slots(budget), "MatrixElasticCores": core_matrix_slots(budget), "MatrixAllGroups": core_matrix_slots(budget), "MatrixNextGroup": core_matrix_slots(budget), "MatrixCriticalFinish": core_matrix_slots(budget), "MatrixGateForecast": core_matrix_slots(budget)}[policy]
        if (matrix_cap != (None if elastic else base_slots) or raw.get("bandGatePercent") != 100
                or (elastic and raw.get("matrixBaseSlots") != base_slots)):
            raise ValueError("Wrong matrix cap or CPU gate")
        if policy != "MatrixPairs4":
            groups = balanced_matrix_groups(ranked_matrices, base_slots)
            sizes = {j["TaskId"]: math.floor(j["K"] + 0.5) for j in ranked_matrices}
            total_k = sum(sizes.values())
            early = set()
            if policy == "MatrixEarly8":
                early = {j["TaskId"] for j in ranked_matrices[:(len(ranked_matrices) + 7) // 8]}
        else:
            remaining = list(ranked_matrices)
            matrix_order = []
            while remaining:
                matrix_order.append(remaining.pop(0))
                if remaining:
                    matrix_order.append(remaining.pop())
        gated_starts = 0
        matrix_starts = 0
        previous_dispatch = 0
    if bands or matrix_pairs:
        opts = raw["cpu"]["options"]
        if (opts["Interval"], opts["Window"], opts["HostOnly"], opts["Stale"]) != (0.05, 1 if matrix_pairs else 4, True, 0.25):
            raise ValueError("Unexpected CPU sampling settings")
        if bands:
            expected = jobs  # FIFO order for ties and exhausted classes
        samples = {}
        recent = []
        for sample in raw["cpu"]["samples"]:
            pct = sample["HostPercent"]
            recent = (recent + [pct])[-opts["Window"]:] if pct is not None else []
            smooth = sample["SmoothedHostPercent"]
            if (smooth is None) != (len(recent) < opts["Window"]) or (
                    smooth is not None and not math.isclose(smooth, statistics.mean(recent), abs_tol=1e-9)):
                raise ValueError("Incorrect rolling host CPU average")
            samples[sample["Ticks"]] = smooth
        band_log = {d["Seq"]: d for d in raw["cpu"]["band_dispatch"]}
        last_sample = 0
    pending = list(expected)
    matrix_active = 0
    matrix_peak = 0
    audit = {} if without_sampler else {r["Seq"]: r for r in cpu["dispatch"]}
    active = {}
    forecasts = {}
    progress = {}
    last_tick = raw.get("startTicks", 0)
    starts = 0
    gate_delay = 0
    observed_waits = []
    accumulated_wait = 0.0
    if policy == "MatrixGateForecast":
        sample_waits = raw["gateSampleWaitMs"]
        if len(sample_waits) != len(raw["events"]) or any(not math.isfinite(v) or v <= 0 for v in sample_waits):
            raise ValueError("Invalid gate observations")
        interval_ms = opts["Interval"] * 1000
    promotions = 0
    peak = 0
    rollout_log = {d["Seq"]: json.loads(d["Decision"]) for d in raw.get("mixRollout") or []}
    rollout_ledger = []
    if policy == "MixRollout" and "MixSlowdown" not in jobs[0]:
        raise ValueError("Policy 33 manifest lacks its MixSlowdown model")
    for seq, e in enumerate(raw["events"], 1):
        name, worker = e["Task"], e["Worker"]
        if worker not in raw["workers"] or e["Attempt"] != 1:
            raise ValueError("Unexpected worker or attempt")
        is_matrix = by_name[name]["Algorithm"] == "numeric-matmul"
        if policy == "MatrixGateForecast":
            gate_delay = max(sample_waits[seq-2] if seq > 1 else interval_ms,
                             statistics.mean(observed_waits) if observed_waits else 0)
            gated = matrix_active >= base_slots or matrix_starts == len(ranked_matrices)
            if seq > 1 and gated and len(active) < budget:
                accumulated_wait += (e["Ticks"] - last_tick) * 1000 / raw["ticksPerSecond"]
            if e["Delta"] == 1:
                if gated and seq > 1:
                    observed_waits.append(accumulated_wait)
                    observed_waits = observed_waits[-budget:]
                accumulated_wait = 0.0
        if e["Delta"] == 1:
            limit = budget if without_sampler else audit[seq]["Effective"]
            if policy == "LPT":
                limit = len(raw["workers"])
            eligible = next((j for j in pending if matrix_cap is None or matrix_active < matrix_cap
                             or j["Algorithm"] != "numeric-matmul"), None)
            if matrix_pairs:
                other = next((j for j in pending if j["Algorithm"] != "numeric-matmul"), None)
                base_start = matrix_active < base_slots and matrix_starts < len(ranked_matrices)
                if base_start or (elastic and other is None):
                    if policy != "MatrixPairs4":
                        active_k = sum(sizes.get(n, 0) for n in active.values())
                        free = max(1, base_slots - matrix_active)
                        target_n = (matrix_active + free) * total_k
                        # pending is already ordered by descending K, then arrival for ties.
                        candidates = [j for j in pending if j["TaskId"] in groups]
                        leaders = [j for j in candidates if j["TaskId"] in early]
                        regular = [j for j in candidates if j["TaskId"] not in early]
                        if leaders and (matrix_starts % 4 == 0 or not regular):
                            eligible = leaders[0]
                        else:
                            eligible = min(regular, key=lambda j: (groups[j["TaskId"]], abs(len(sizes) *
                                           (active_k + free * sizes[j["TaskId"]]) - target_n)))
                    else:
                        eligible = matrix_order[matrix_starts]
                    if policy in ("MatrixAllGroups", "MatrixNextGroup", "MatrixCriticalFinish", "MatrixGateForecast"):
                        baseline = eligible
                        eligible = matrix_progress.choose_group(pending, progress, budget, base_slots, groups,
                                                                sizes, total_k, baseline, critical=policy in ("MatrixCriticalFinish", "MatrixGateForecast"), delay_ms=gate_delay,
                                                                all_groups=(policy == "MatrixAllGroups"))
                        promotions += eligible is not baseline
                    matrix_starts += 1
                else:
                    eligible = other
                if policy == "BalancedMix":
                    if other is None and matrix_active >= base_slots:
                        rates = jobs[0]["LongMatrixRates"]
                        if rates[str(matrix_active + 1)] <= rates[str(matrix_active)]:
                            raise ValueError("Extra matrix dispatch conflicts with long-job calibration")
                    elif not base_start:
                        counts = [sum(by_name[n]["Algorithm"] == family for n in active.values())
                                  for family in mix_throughput.FAMILIES]
                        scores = jobs[0]["MixScores"]
                        priority = {}
                        for i, family in enumerate(mix_throughput.FAMILIES[1:], 1):
                            after = counts.copy()
                            after[i] += 1
                            priority[family] = scores[mix_throughput.key(after)]
                        eligible = max((j for j in pending if j["Algorithm"] in priority),
                                       key=lambda j: priority[j["Algorithm"]])
                if not base_start:
                    gated_starts += 1
                    record = band_log.get(seq, {})
                    tick, pct = record.get("SampleTicks", 0), record.get("HostPercent")
                    if (not previous_dispatch < tick <= e["Ticks"] or pct is None or not 0 <= pct < 100
                            or samples.get(tick) != pct or audit[seq]["Fallback"] is not None):
                        raise ValueError("Extra dispatch requires a fresh host CPU reading below 100%")
                previous_dispatch = e["Ticks"]
            if policy == "FIFOSoft7" and matrix_active >= 7:
                eligible = next((j for j in pending if j["Algorithm"] != "numeric-matmul"), eligible)
            if policy == "MixThroughput":
                eligible = mix_throughput.choose(pending, [by_name[n] for n in active.values()], jobs[0]["MixScores"])
            if policy == "MixRollout":
                if seq not in rollout_log:
                    raise ValueError("Missing MixRollout decision")
                mix_model.check_rollout(rollout_log[seq], [j["ArrivalIndex"] for j in pending], rollout_ledger, jobs,
                                        jobs[0]["MixSlowdown"], budget, raw["ticksPerSecond"], by_name[name]["ArrivalIndex"])
                eligible = by_name[name]
            if policy == "MatrixProgress":
                eligible = matrix_progress.choose(pending, progress, budget)
            if policy == "MatrixLookahead":
                slots = [(max(1, cost - (last_tick - tick) * 1000 / raw["ticksPerSecond"]), matrix)
                         for tick, cost, matrix in forecasts.values()]
                eligible = matrix_lookahead.choose(pending, slots, budget)
                forecasts[worker] = (e["Ticks"], by_name[name]["DurationByMatrices"][matrix_active], is_matrix)
            if policy in ("FamilyFIFO", "FamilyFIFOLastLong"):
                eligible = family_candidate(pending, jobs[starts]["Algorithm"], (by_name[n] for n in active.values()),
                                            long_configs, promote_last=policy == "FamilyFIFOLastLong")
            if bands:
                record = band_log[seq]
                tick, pct = record["SampleTicks"], record["HostPercent"]
                if tick <= last_sample or tick > e["Ticks"] or tick not in samples:
                    raise ValueError("Reused or unknown CPU sample")
                expected_pct = samples[tick] if audit[seq]["Fallback"] is None else None
                if pct != expected_pct:
                    raise ValueError("CPU decision differs from its sampled load")
                target = band_target(pct, no_wait_at_99, gate_percent)
                if target is None and active:
                    raise ValueError("Dispatch during high or unavailable CPU while a worker was active")
                candidates = pending
                if block_size is not None:
                    candidates = [j for j in pending if j["ArrivalIndex"] // block_size == starts // block_size]
                eligible = max((j for j in candidates if j["Group"] == target),
                               key=lambda j: priority_k[j["TaskId"]], default=candidates[0])
                last_sample = tick
            if (bands or matrix_pairs or policy in ("FIFO", "FIFOSoft7", "FamilyFIFO", "FamilyFIFOLastLong")) and limit != budget:
                raise ValueError("Unexpected adaptive budget in fixed-budget run")
            if (eligible is None or eligible["TaskId"] != name or worker in active or
                    limit < 1 or (policy != "LPT" and limit > budget) or len(active) + 1 > limit):
                raise ValueError(f"Invalid dispatch order or P=1 reservation for {name}")
            pending.remove(eligible)
            active[worker] = name
            matrix_active += is_matrix
            matrix_peak = max(matrix_peak, matrix_active)
            starts += 1
            peak = max(peak,len(active))
        else:
            if e["Delta"] != -1 or active.pop(worker, None) != name:
                raise ValueError(f"Incorrect release for {name}")
            matrix_active -= is_matrix
            forecasts.pop(worker, None)
        if policy in ("MatrixProgress", "MatrixAllGroups", "MatrixNextGroup", "MatrixCriticalFinish", "MatrixGateForecast"):
            elapsed = (e["Ticks"] - last_tick) * 1000 / raw["ticksPerSecond"]
            matrix_progress.advance(progress, elapsed)
            if e["Delta"] == 1:
                progress[name] = (by_name[name], 1.0)
            else:
                del progress[name]
        rollout_ledger.append((by_name[name]["ArrivalIndex"], e["Delta"], e["Ticks"]))
        last_tick = e["Ticks"]
    if matrix_pairs and len(band_log) != gated_starts:
        raise ValueError("Unexpected number of CPU-gated dispatches")
    if pending or active or matrix_active or starts != len(rows) or (not without_sampler and len(audit) != starts):
        raise ValueError("Incomplete reservation ledger")
    errors = []
    for r in rows:
        name = r["Name"]
        if references is not None:
            actual = dict(r["metrics"])
            expected = references[name.rsplit("-", 1)[0]]["metrics"]
            # BLAS implementations can sum a dot product in different orders.
            if by_name[name]["Algorithm"] == "numeric-matmul" and math.isclose(
                    actual["checksum"], expected["checksum"], rel_tol=1e-12):
                actual["checksum"] = expected["checksum"]
            if actual != expected:
                raise ValueError(f"Workload result differs for {name}")
        errors.append(abs(by_name[name]["K"] - r["ExecutionDurationMs"]) / 1000)
    usable = None if without_sampler else sum(r["Fallback"] is None for r in audit.values())
    makespan = max(r["completion"] for r in rows)
    timing = {}
    if "startTicks" in raw:
        last_dispatch = max(e["Ticks"] for e in raw["events"] if e["Delta"] > 0)
        last_s = (last_dispatch - raw["startTicks"]) / raw["ticksPerSecond"]
        # Integrate active worker count to the last accepted completion.
        last_t = 0.0
        area = 0.0
        count = 0
        matrices = 0
        high_matrix_s = 0.0
        for e in raw["events"]:
            t = min(makespan, (e["Ticks"] - raw["startTicks"]) / raw["ticksPerSecond"])
            if matrices >= 8:
                high_matrix_s += t - last_t
            if by_name[e["Task"]]["Algorithm"] == "numeric-matmul":
                matrices += e["Delta"]
            area += count * (t - last_t)
            last_t = t
            count += e["Delta"]
        timing = dict(tail_s=makespan-last_s, mean_active_workers=area/makespan, matrices_8plus_s=high_matrix_s)
    if bands:
        if len(band_log) != starts:
            raise ValueError("Incomplete CPU band decisions")
        timing.update(band_waits(raw, len(jobs), min(budget, len(raw["workers"]))))
    elif without_sampler:
        timing.update(wait_sample_s=0.0, wait_high_cpu_s=0.0)  # These policies never wait on CPU readings
    high_dispatches = sum(d["HostPercent"] is not None and d["HostPercent"] >= gate_percent
                          for d in band_log.values()) if bands else None
    if policy in ("MatrixAllGroups", "MatrixNextGroup", "MatrixCriticalFinish", "MatrixGateForecast"):
        timing["group_promotions"] = promotions
    if jobs[0].get("MixScores") is not None:
        timing["middle_25_75_s"] = middle_duration(rows, jobs)
    return dict(**timing, high_cpu_dispatches=high_dispatches, makespan_s=makespan, mae_s=statistics.mean(errors),
                dispatches=starts, valid_cpu_dispatches=usable, peak_reserved_p=peak,
                deferred_decisions=0 if without_sampler else len(cpu["deferred"]), peak_active_matrices=matrix_peak)


def flush_pending(directory):
    """Replay a stopped runner; a surviving worker process holds the same lock."""
    try:
        with writer_lock(directory / "writer.lock"):
            meta_path = directory / "run.json"
            if meta_path.exists():
                meta = read(meta_path)
                final = directory.parent / meta["result_name"]
                raw = read(final) if final.exists() else {}
                if raw.get("runId") == meta["runId"]:
                    history.record(history.scheduling_rows(raw, meta["jobs"], final, meta["pair"]))
                else:
                    history.recover_interrupted(directory, final)
    except BlockingIOError:
        return False
    shutil.rmtree(directory)
    return True


def recover_series(series_root):
    for folder in {p.parent for p in series_root.glob("*/*/.*.pending")}:
        with (folder / ".run.lock").open("a") as lock:
            try:
                exclusive(lock, blocking=False)
            except BlockingIOError:
                continue
            for directory in folder.glob(".*.pending"):
                flush_pending(directory)


def arm_filename(path, policy, matrix_cap=None, no_wait_at_99=False, plain_fifo=False):
    suffix = f"-m{matrix_cap}" if matrix_cap is not None else ""
    if no_wait_at_99:
        suffix = "-no-wait-99"
    if plain_fifo:
        suffix = "-no-cpu"
    return f"{path.stem}-{policy}{suffix}.json"


def run_arm(out, path, jobs, policy, budget, refs, matrix_cap=None, no_wait_at_99=False, *, physical_fifo=False):
    plain_fifo = policy == "FIFO" and jobs[0].get("Group") is not None
    final = out / arm_filename(path, policy, matrix_cap, no_wait_at_99, plain_fifo)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    pair = int(path.stem[1:]) if re.fullmatch(r"r[0-9]+", path.stem) else None
    # Keep Windows paths short enough for the runner and SQLite sidecar files.
    prefix = "." + hashlib.sha256(final.name.encode()).hexdigest()[:16] + "-"
    pending = set(out.glob(f"{prefix}*.pending")) | set(out.glob(f".{final.stem}-*.pending"))
    for directory in sorted(pending):
        if not flush_pending(directory):
            raise RuntimeError(f"Runner still active in {directory}")
    if final.exists():
        raw = read(final)
        stats = validate(raw, jobs, digest, policy, budget, refs, matrix_cap, no_wait_at_99, physical_fifo=physical_fifo)
        history.record(history.scheduling_rows(raw, jobs, final, pair))
    else:
        run_id = uuid.uuid4().hex
        directory = Path(tempfile.mkdtemp(dir=out, prefix=prefix, suffix=".pending"))
        temp = directory / "result.json"
        bands = policy.startswith("CpuBands")
        options = {} if plain_fifo or policy in ("LPT", "LPT-KP", "MatrixLookahead", "MatrixProgress", "FIFOSoft7", "MixThroughput", "MixRollout") else dict(Interval=0.05 if bands else 1, Window=4 if bands else 3)
        if policy in MATRIX_SLOT_POLICIES:
            options = dict(Interval=0.05, Window=1)
        meta = dict(runId=run_id, result_name=final.name, policy=policy, pair=pair, jobs=jobs, budget=budget, matrixCap=matrix_cap,
                    noWaitAt99=no_wait_at_99, manifestHash=digest, workers=list(range(budget if physical_fifo or policy in ("MixRollout", "MixThroughput", "MatrixElasticCores", "BalancedMix", "MatrixAllGroups", "MatrixNextGroup", "MatrixCriticalFinish", "MatrixGateForecast") else 10)), options=options,
                    bandGatePercent=100 if policy in MATRIX_SLOT_POLICIES else None if no_wait_at_99 else (99.9 if policy == "CpuBandsBlock20MatrixWait999" else 99),
                    matrixPriorityBonusMs=3000 if history.BAND_BLOCKS.get(policy, 0) >= 20 else 0)
        with writer_lock(directory / "writer.lock") as inherit:
            history.atomic_write(directory / "run.json", lambda f: json.dump(meta, f))
            try:
                batch_seconds = 1800 * max(1, (len(jobs) + 191) // 192)
                subprocess.run([str(DOTNET), str(DLL), str(path), policy, str(temp), str(PYTHON),
                                str(budget), str(os.cpu_count() or 1),
                                *([str(matrix_cap)] if matrix_cap is not None else []),
                                *(["--no-cpu-sampling"] if plain_fifo else []),
                                *(["--no-wait-99"] if no_wait_at_99 else []),
                                *(["--physical-core-workers"] if physical_fifo else [])],
                               env=dict(ENV, IE27_RUN_ID=run_id, IE27_ATTEMPT_DB=str(directory/"attempts.db"),
                                        IE27_BATCH_SECONDS=str(batch_seconds)),
                               cwd=RUNNER, check=True, timeout=batch_seconds + 150, **inherit)
                raw = read(temp)
                stats = validate(raw, jobs, digest, policy, budget, refs, matrix_cap, no_wait_at_99, physical_fifo=physical_fifo)
            except BaseException:
                history.recover_interrupted(directory, final)
                raise
            temp.replace(final)
            history.record(history.scheduling_rows(raw, jobs, final, pair))
        shutil.rmtree(directory)
    if policy == "V31" and stats["valid_cpu_dispatches"] == 0:
        print("Upozorenje: V3.1 (04) je koristio rezervni budžet pri svakoj dodeli; CPU telemetrija nije bila dostupna.")
    return stats


def compare_matrix_cap(out, args, refs):
    pairs = []
    name = f"matrix-cap-{args.matrix_cap}-{args.pairs}"
    for i in range(1, args.pairs + 1):
        path = out / f"r{i:02}.json"
        jobs = read(path)
        baseline = {}
        for policy in ("FIFO", "V31"):
            saved = out / f"{path.stem}-{policy}.json"
            if not saved.is_file():
                raise FileNotFoundError(f"Missing baseline for {path.name}: {saved}")
            baseline[policy] = validate(read(saved), jobs, hashlib.sha256(path.read_bytes()).hexdigest(),
                                        policy, args.budget, refs)
        cap_label = history.CATALOG.get(("V31", args.matrix_cap, False), f"V3.1 (04), cap {args.matrix_cap}")
        print(f"Par {i}/{args.pairs}: {cap_label}", flush=True)
        limited = run_arm(out, path, jobs, "V31", args.budget, refs, args.matrix_cap)
        elapsed = limited["makespan_s"]
        row = dict(pair=i, limited_s=elapsed, limited_mae_s=limited["mae_s"],
                   peak_matrices=limited["peak_active_matrices"], cpu_valid=limited["valid_cpu_dispatches"],
                   dispatches=limited["dispatches"])
        for label, stats in baseline.items():
            prefix = label.lower()
            original = stats["makespan_s"]
            row.update({f"{prefix}_s": original, f"{prefix}_mae_s": stats["mae_s"],
                        f"saved_vs_{prefix}_s": original - elapsed,
                        f"reduction_vs_{prefix}_pct": 100 * (original - elapsed) / original})
        pairs.append(row)
        write_table(out / f"{name}.csv", pairs)
        print(f"Limit {elapsed:.2f} s, V3.1 (04) {row['v31_s']:.2f} s, FIFO (01) {row['fifo_s']:.2f} s, "
              f"MAE {row['limited_mae_s']:.2f} s, maksimum matrica {row['peak_matrices']}", flush=True)
    for baseline_name in ("v31", "fifo"):
        change = statistics.median(r[f"reduction_vs_{baseline_name}_pct"] for r in pairs)
        print(f"Medijana uštede prema {baseline_name.upper()}: {change:+.2f}%")
    print("Rezultati:", out / f"{name}.csv")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--series", help="Reuse a named series and its frozen predictions (default: new series)")
    parser.add_argument("--budget", type=int)
    parser.add_argument("--pairs", type=int, default=2, help="Total number of paired repetitions, including saved pairs")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--cpu-bands", action="store_true", help="Compare FIFO with total host CPU bands at a fixed budget (default 10)")
    mode.add_argument("--cpu-bands-block10", action="store_true",
                      help="Apply CPU bands within FIFO blocks of 10, reusing matching FIFO runs when available")
    mode.add_argument("--cpu-bands-block20-matrix", action="store_true",
                      help="Apply CPU bands within FIFO blocks of 20 with a 3 s priority bonus for the two long matrix configurations")
    mode.add_argument("--family-fifo", action="store_true", help="Compare FIFO with FIFO family slots and matrix promotion at fixed budget")
    mode.add_argument("--matrix-cap", type=int,
                        help="Compare a capped V3.1 run against both saved baselines on each frozen manifest")
    parser.add_argument("--no-wait-99", action="store_true",
                        help="Use the short-task band even at 99–100%% and compare with the original block-20 run")
    args = parser.parse_args()
    if args.series and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", args.series):
        parser.error("--series must be a simple folder name")
    if args.no_wait_99 and not args.cpu_bands_block20_matrix:
        parser.error("--no-wait-99 requires --cpu-bands-block20-matrix")
    blocked_bands = args.cpu_bands_block10 or args.cpu_bands_block20_matrix
    host_bands = args.cpu_bands or blocked_bands
    if args.budget is None:
        args.budget = 10 if host_bands else 12
    if min(args.pairs,args.budget) < 1:
        parser.error("--budget and --pairs must be positive")
    if args.matrix_cap is not None and args.matrix_cap < 1:
        parser.error("--matrix-cap must be positive")
    WITH_CARTPOLE.mkdir(exist_ok=True)
    experiment = "family-fifo" if args.family_fifo else "v31"
    if host_bands:
        experiment = "cpu-bands-block10" if args.cpu_bands_block10 else "cpu-bands"
    if args.cpu_bands_block20_matrix:
        experiment = "cpu-bands-block20-matrix"
    series_name = args.series or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    series_dir = WITH_CARTPOLE / "series" / series_name
    series_dir.mkdir(parents=True, exist_ok=True)
    recover_series(series_dir.parent)
    gated_dir = series_dir / f"{experiment}-b{args.budget}-p1"
    if args.no_wait_99:
        experiment += "-no-wait-99"
    out = series_dir / f"{experiment}-b{args.budget}-p1"
    out.mkdir(exist_ok=True)
    with (out / ".run.lock").open("a") as lock:
        try:
            exclusive(lock, blocking=False)
        except BlockingIOError:
            parser.exit(1, f"Test already running in {out}\n")
        with (WITH_CARTPOLE / ".calibration.lock").open("a") as calibration_lock:
            exclusive(calibration_lock)
            subprocess.run([sys.executable, "-B", str(ROOT / "expanded_calibration.py")], check=True)
        solo = read(WITH_CARTPOLE / "predictions.json")
        configs = history.freeze(series_dir / f"predictions-b{args.budget}-p1.json", solo, args.budget)
        print(f"Serija {series_name}, K iz istorije: {sum(c['history_runs'] > 0 for c in configs)}/{len(configs)} konfiguracija", flush=True)
        refs = {c["config"]:read(WITH_CARTPOLE / f"reference-{c['config']}.json") for c in configs}
        solo_mae = statistics.mean(abs(c["solo_predicted_ms"]-refs[c["config"]]["duration_ms"]) / 1000 for c in configs)
        challenger = "FamilyFIFO" if args.family_fifo else "V31"
        prefix = "family_fifo" if args.family_fifo else "v31"
        if args.cpu_bands:
            challenger, prefix = "CpuBands", "cpu_bands"
        if args.cpu_bands_block10:
            challenger, prefix = "CpuBandsBlock10", "cpu_bands_block10"
        if args.cpu_bands_block20_matrix:
            challenger = "CpuBandsBlock20Matrix"
            prefix = "cpu_bands_block20_matrix"
        label = history.CATALOG[challenger, None, args.no_wait_99]
        groups = {c["config"]: c["group"] for c in configs}
        pairs, runs = [], []
        print("Rezultati:", out, flush=True)
        for i in range(1, args.pairs+1):
            jobs = []
            for original in manifest(configs,2700+i):
                job = dict(original)
                job["TaskId"] = job.pop("Id")
                job["P"] = 1
                if host_bands:
                    job["Group"] = groups[job["TaskId"].rsplit("-", 1)[0]]
                jobs.append(job)
            path = out / f"r{i:02}.json"
            if path.exists() and read(path) != jobs:
                raise ValueError(f"Frozen job manifest changed: {path}")
            if not path.exists():
                save(path, jobs)
            if args.matrix_cap is not None:
                for baseline in ("FIFO", "V31"):
                    run_arm(out, path, jobs, baseline, args.budget, refs)
                continue
            order = ("FIFO",challenger) if i % 2 else (challenger,"FIFO")
            fifo_source = out
            if blocked_bands:
                prior = series_dir / f"cpu-bands-b{args.budget}-p1"
                fifo_name = f"{path.stem}-FIFO-no-cpu.json"
                if not (out / fifo_name).exists() and (prior / fifo_name).is_file():
                    fifo_source = prior
            if args.no_wait_99:
                gated_file = gated_dir / f"{path.stem}-{challenger}.json"
                if gated_file.is_file():
                    digest = hashlib.sha256(path.read_bytes()).hexdigest()
                    gated = validate(read(gated_file), jobs, digest, challenger, args.budget, refs)
                    print(f"Par {i}/{args.pairs}: sa čekanjem na 99% (prethodno merenje)", flush=True)
                else:
                    print(f"Par {i}/{args.pairs}: merenje sa čekanjem na 99%", flush=True)
                    gated = run_arm(out, path, jobs, challenger, args.budget, refs)
            result = {}
            for policy in order:
                source = fifo_source if policy == "FIFO" else out
                note = " (prethodno merenje)" if source != out else ""
                policy_label = "FIFO (01)" if policy == "FIFO" else label
                print(f"Par {i}/{args.pairs}: {policy_label}{note}",flush=True)
                result[policy] = run_arm(source, path, jobs, policy, args.budget, refs,
                                         no_wait_at_99=args.no_wait_99 and policy == challenger)
                runs.append(dict(pair=i,policy=policy,policy_label=policy_label,**result[policy]))
                write_table(out / f"runs-{args.pairs}.csv", runs)
            fifo = result["FIFO"]["makespan_s"]
            candidate = result[challenger]["makespan_s"]
            pct = 100*(fifo-candidate)/fifo
            row = dict(pair=i,first=order[0],fifo_s=fifo,saved_s=fifo-candidate,
                       reduction_pct=pct,speedup=fifo/candidate,fifo_mae_s=result["FIFO"]["mae_s"])
            row[prefix+"_s"] = candidate
            row[prefix+"_mae_s"] = result[challenger]["mae_s"]
            if blocked_bands:
                row["fifo_from_previous_run"] = fifo_source != out
                if fifo_source != out:
                    row["first"] = "FIFO (historical)"
            if args.family_fifo or host_bands:
                for key in ("tail_s", "mean_active_workers"):
                    row["fifo_"+key] = result["FIFO"][key]
                    row[prefix+"_"+key] = result[challenger][key]
            if host_bands:
                for key in ("wait_sample_s", "wait_high_cpu_s"):
                    row[key] = result[challenger][key]
                print(f"Čekanje na CPU uzorak {row['wait_sample_s']:.2f} s, "
                      f"na pad CPU ispod 99% {row['wait_high_cpu_s']:.2f} s", flush=True)
            if blocked_bands:
                print(f"Od poslednje dodele do kraja: FIFO (01) {row['fifo_tail_s']:.2f} s, "
                      f"CPU grupe {row[prefix+'_tail_s']:.2f} s", flush=True)
            if args.no_wait_99:
                saved = gated["makespan_s"] - candidate
                row.update(with_wait_s=gated["makespan_s"], saved_vs_wait_s=saved,
                           reduction_vs_wait_pct=100 * saved / gated["makespan_s"],
                           high_cpu_dispatches=result[challenger]["high_cpu_dispatches"])
                print(f"Sa čekanjem {gated['makespan_s']:.2f} s, bez čekanja {candidate:.2f} s, "
                      f"ušteda prema politici sa čekanjem {row['reduction_vs_wait_pct']:+.2f}%, "
                      f"dodela pri CPU ≥99%: {row['high_cpu_dispatches']}", flush=True)
            pairs.append(row)
            write_table(out / f"pairs-{args.pairs}.csv", pairs)
            print(f"FIFO (01) {fifo:.2f} s, {label} {candidate:.2f} s, ušteda {pct:+.2f}%",flush=True)
        if args.matrix_cap is not None:
            compare_matrix_cap(out, args, refs)
            return
        summary = dict(budget=args.budget,p=1,pairs=len(pairs),jobs_per_arm=len(jobs),workers=10,
                       median_paired_reduction_pct=statistics.median(r["reduction_pct"] for r in pairs),
                       median_paired_speedup=statistics.median(r["speedup"] for r in pairs),
                       heldout_solo_mae_s=solo_mae,
                       fifo_execution_mae_s=statistics.mean(r["fifo_mae_s"] for r in pairs))
        summary[prefix+"_wins"] = sum(r["saved_s"]>0 for r in pairs)
        summary[prefix+"_execution_mae_s"] = statistics.mean(r[prefix+"_mae_s"] for r in pairs)
        summary[prefix+"_valid_cpu_dispatches"] = sum(r["valid_cpu_dispatches"] for r in runs if r["policy"]==challenger)
        summary[prefix+"_total_dispatches"] = len(pairs)*len(jobs)
        if args.no_wait_99:
            summary["median_reduction_vs_wait_pct"] = statistics.median(r["reduction_vs_wait_pct"] for r in pairs)
            print(f"Medijana uštede prema politici sa čekanjem: {summary['median_reduction_vs_wait_pct']:+.2f}%")
        save(out / f"summary-{args.pairs}.json", summary)
        print(f"Medijana uštede prema FIFO (01): {summary['median_paired_reduction_pct']:+.2f}%")
        print(f"MAE (sekunde): pojedinačno {solo_mae:.2f}, pod FIFO (01) {summary['fifo_execution_mae_s']:.2f}, "
              f"pod {label}: {summary[prefix+'_execution_mae_s']:.2f}")
        print(f"{label}, validna CPU telemetrija: {summary[prefix+'_valid_cpu_dispatches']}/{summary[prefix+'_total_dispatches']}")


if __name__ == "__main__":
    main()
