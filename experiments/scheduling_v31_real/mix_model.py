"""MixRollout (33) and the fluid-LP makespan lower bound.

Model
-----
A task of family F progresses at 1 / (K * s_F(m)) of its work per second, where K is
the manifest estimate and m is the number of matrix tasks running on the host (a
matrix task counts itself). s_F is fitted from earlier executions on the same host.

A "state" is the number of running tasks per family. In state s family F completes
R_sF = s_F / s_F(m_s) K-seconds of work per wall-clock second. Any schedule spends
some time t_s in each state and must finish all work, so

    makespan >= min sum_s t_s   s.t.  sum_s t_s R_sF >= W_F  for every family F,  t >= 0.

That linear program is a lower bound on the makespan of *every* policy under the model
(a fluid / configuration-LP relaxation).

Policy 33 (MixRollout) uses the same model differently: at every dispatch it simulates
the rest of the batch for a few candidates and starts the one with the earliest
predicted finish (see rollout()).
"""
import json
import math
import statistics
from collections import Counter, defaultdict
from itertools import product
from pathlib import Path

MATRIX = "numeric-matmul"
VERSION = 1


# --------------------------------------------------------------------------- model fit

def _job_concurrency(raw, jobs):
    """Yield (job, reservation_seconds, time-averaged running matrices) per finished task."""
    by_name = {j["TaskId"]: j for j in jobs}
    hz, origin = raw["ticksPerSecond"], raw["startTicks"]
    events = sorted(raw["events"], key=lambda e: e["Ticks"])
    timeline, matrices = [], 0
    for e in events:
        matrices += e["Delta"] * (by_name[e["Task"]]["Algorithm"] == MATRIX)
        timeline.append(((e["Ticks"] - origin) / hz, matrices))
    start = {e["Task"]: (e["Ticks"] - origin) / hz for e in events if e["Delta"] > 0}
    end = {e["Task"]: (e["Ticks"] - origin) / hz for e in events if e["Delta"] < 0}
    for task, s in start.items():
        e_ = end[task]
        area, prev, current = 0.0, s, 0
        for t, m in timeline:
            if t <= s:
                current = m
                continue
            if t >= e_:
                break
            area += current * (t - prev)
            prev, current = t, m
        area += current * (e_ - prev)
        if e_ > s:
            yield by_name[task], e_ - s, area / (e_ - s)


def _isotonic(values, weights):
    """Weighted pool-adjacent-violators, nondecreasing."""
    blocks = [[v, w, 1] for v, w in zip(values, weights)]
    i = 0
    while i < len(blocks) - 1:
        if blocks[i][0] > blocks[i + 1][0]:
            v1, w1, n1 = blocks[i]
            v2, w2, n2 = blocks[i + 1]
            blocks[i] = [(v1 * w1 + v2 * w2) / (w1 + w2), w1 + w2, n1 + n2]
            del blocks[i + 1]
            i = max(i - 1, 0)
        else:
            i += 1
    return [v for v, _, n in blocks for _ in range(n)]


def template_signature(jobs):
    return sorted({(j["Algorithm"], j["Environment"], j["MaxSteps"], round(j["K"], 6)) for j in jobs})


def fit(runs, budget, families, min_samples=20):
    """runs: iterable of (raw_result, manifest_jobs). Returns {family: [s(0..budget)]}."""
    bins = defaultdict(list)
    used = 0
    for raw, jobs in runs:
        used += 1
        for job, seconds, matrices in _job_concurrency(raw, jobs):
            bins[job["Algorithm"], round(matrices)].append(seconds / (job["K"] / 1000))
    model, samples = {}, {}
    for family in families:
        low = 1 if family == MATRIX else 0
        high = budget if family == MATRIX else budget - 1
        observed = sorted((m, statistics.median(v), len(v)) for (f, m), v in bins.items()
                          if f == family and low <= m <= high and len(v) >= min_samples)
        if not observed:
            observed = sorted((m, statistics.median(v), len(v)) for (f, m), v in bins.items()
                              if f == family and low <= m <= high)
        if not observed:
            raise ValueError(f"No executions of {family} to fit the mix model")
        smooth = _isotonic([v for _, v, _ in observed], [n for _, _, n in observed])
        points = {m: v for (m, _, _), v in zip(observed, smooth)}
        ms = sorted(points)
        slope = 0.0
        if len(ms) >= 2:
            slope = max(0.0, (points[ms[-1]] - points[ms[-2]]) / (ms[-1] - ms[-2]))
        curve = []
        for m in range(budget + 1):
            if m in points:
                curve.append(points[m])
            elif m < ms[0]:
                curve.append(points[ms[0]])
            elif m > ms[-1]:
                curve.append(points[ms[-1]] + slope * (m - ms[-1]))
            else:  # interior gap: linear interpolation
                left = max(x for x in ms if x < m)
                right = min(x for x in ms if x > m)
                curve.append(points[left] + (points[right] - points[left]) * (m - left) / (right - left))
        model[family] = [round(v, 6) for v in curve]
        samples[family] = {str(m): n for m, _, n in observed}
    return model, samples, used


def load_runs(paths, template):
    """Collect saved executions whose manifest uses the same K values as `template`."""
    signature = template_signature(template)
    runs = []
    for folder in paths:
        for result in sorted(Path(folder).rglob("r[0-9][0-9]-*.json")):
            # Results under hosts/<name>/ come from other machines.
            if "hosts" in result.relative_to(folder).parts:
                continue
            manifest = result.with_name(result.name[:3] + ".json")
            if not manifest.exists():
                continue
            jobs = json.loads(manifest.read_text())
            if template_signature(jobs) != signature:
                continue
            raw = json.loads(result.read_text())
            if "startTicks" not in raw or len(raw.get("rows", [])) != len(jobs):
                continue
            runs.append((raw, jobs))
    return runs


def frozen_model(root, template, budget, sources):
    """Fit once per study and keep the model next to its results."""
    path = Path(root) / "mix-model.json"
    families = sorted({j["Algorithm"] for j in template})
    if path.exists():
        data = json.loads(path.read_text())
        if data["budget"] != budget or sorted(data["model"]) != families:
            raise ValueError(f"Incompatible mix model: {path}")
        return data["model"]
    runs = load_runs(sources, template)
    if not runs:
        raise ValueError("Policy 33 needs earlier executions of this template on this host "
                         "(for example a 01-22-23 or 01-22-31 length study).")
    model, samples, used = fit(runs, budget, families)
    data = dict(version=VERSION, budget=budget, model=model, samples=samples, runs=used,
                sources=[str(s) for s in sources])
    Path(root).mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2))
    return model


# --------------------------------------------------------------------------- LP

def states(counts, budget):
    """All running-count vectors s with s_F <= counts[F] and 1 <= sum(s) <= budget."""
    families = sorted(counts)
    ranges = [range(min(counts[f], budget) + 1) for f in families]
    for s in product(*ranges):
        if 1 <= sum(s) <= budget:
            yield dict(zip(families, s))


def rates(state, model):
    m = state.get(MATRIX, 0)
    return {f: n / model[f][m] for f, n in state.items() if n}


def solve(work, counts, model, budget):
    """Minimum total time and the time spent per state. work in K-seconds."""
    import numpy as np  # Only the lower bound needs NumPy and SciPy.
    from scipy.optimize import linprog

    need = {f: w for f, w in work.items() if w > 1e-12}
    if not need:
        return 0.0, []
    candidates = list(states(counts, budget))
    families = sorted(need)
    a = np.array([[-rates(s, model).get(f, 0.0) for s in candidates] for f in families])
    b = np.array([-need[f] for f in families])
    res = linprog(np.ones(len(candidates)), A_ub=a, b_ub=b, bounds=(0, None), method="highs")
    if res.status != 0:
        raise ValueError(f"Lower-bound LP failed: {res.message}")
    plan = [(s, float(x)) for s, x in zip(candidates, res.x) if x > 1e-9]
    return float(res.fun), plan


def targets(plan, families):
    total = sum(x for _, x in plan)
    if total <= 0:
        return {f: 0.0 for f in families}
    return {f: sum(x * s.get(f, 0) for s, x in plan) / total for f in families}


def lower_bound(jobs, model, budget):
    """Fluid-LP bound and the single-longest-task bound, in seconds."""
    work, counts = Counter(), Counter()
    for j in jobs:
        work[j["Algorithm"]] += j["K"] / 1000
        counts[j["Algorithm"]] += 1
    lp, plan = solve(work, counts, model, budget)
    longest = max(j["K"] / 1000 * min(model[j["Algorithm"]][1 if j["Algorithm"] == MATRIX else 0:])
                  for j in jobs)
    return dict(lp_s=lp, longest_s=longest, bound_s=max(lp, longest),
                plan=[dict(state=s, seconds=x) for s, x in plan])


# --------------------------------------------------------------------------- policy

def core_matrix_slots(workers):
    if workers > 10:
        return workers - (2 + workers // 8)
    return 1 if workers == 1 else max(1, min(workers - 1, (7 * workers + 5) // 10))


def matrix_positions(jobs, slots):
    """Same balanced longest-first order as Admission.MatrixPositions (policy 22)."""
    ranked = sorted((j for j in jobs if j["Algorithm"] == MATRIX), key=lambda j: (-j["K"], j["ArrivalIndex"]))
    groups = (len(ranked) + slots - 1) // slots
    count, total = [0] * groups, [0.0] * groups
    positions = {}
    for job in ranked:
        group = min((i for i in range(groups) if count[i] < slots), key=lambda i: (total[i], i))
        positions[job["TaskId"]] = group * slots + count[group]
        count[group] += 1
        total[group] += math.floor(job["K"] + 0.5)
    return positions


def remaining(ledger, by_arrival, model, hz):
    """Running task -> fraction of work left, integrating the model along the ledger.

    ledger: [(arrival, delta, ticks), ...] in order; time stops at the last event.
    """
    running, prev = {}, None
    for arrival, delta, ticks in ledger:
        if prev is not None and running:
            dt = (ticks - prev) / hz
            m = sum(by_arrival[a]["Algorithm"] == MATRIX for a in running)
            for a in running:
                job = by_arrival[a]
                running[a] += dt / (job["K"] / 1000 * model[job["Algorithm"]][m])
        prev = ticks
        if delta > 0:
            running[arrival] = 0.0
        else:
            running.pop(arrival, None)
    return {a: min(1.0, max(0.02, 1.0 - done)) for a, done in running.items()}


def lp_mix_choice(pending, ledger, jobs, model, budget, hz, positions):
    """Rejected variant (kept for mix_simulation.py): track the LP's average occupancy.

    In simulation it matched policy 22 because the fluid LP cannot see the finishing tail.
    """
    by_arrival = {j["ArrivalIndex"]: j for j in jobs}
    left = remaining(ledger, by_arrival, model, hz)
    families = sorted({j["Algorithm"] for j in jobs})
    work = {f: 0.0 for f in families}
    counts, active = Counter(), Counter()
    for a in pending:
        work[by_arrival[a]["Algorithm"]] += by_arrival[a]["K"] / 1000
        counts[by_arrival[a]["Algorithm"]] += 1
    for a, fraction in left.items():
        f = by_arrival[a]["Algorithm"]
        work[f] += by_arrival[a]["K"] / 1000 * fraction
        counts[f] += 1
        active[f] += 1
    _, plan = solve(work, dict(counts), model, budget)
    goal = targets(plan, families)
    waiting = {by_arrival[a]["Algorithm"] for a in pending}
    family = max(sorted(waiting), key=lambda f: (round(goal[f] - active[f], 9), round(work[f], 9)))
    return first_of(family, pending, by_arrival, positions)


# --------------------------------------------------------------------------- MixRollout (33)
# One-step rollout (Bertsekas, Tsitsiklis & Wu 1997) over the policy-22 rule. For each
# candidate the rest of the batch is simulated with the model, finishing with policy 22.
# In the model the result is never worse than policy 22 itself.

IMPROVEMENT_S = 1e-6


def first_of(family, pending, by_arrival, positions):
    members = [by_arrival[a] for a in pending if by_arrival[a]["Algorithm"] == family]
    if family == MATRIX:
        return min(members, key=lambda j: positions[j["ArrivalIndex"]])["ArrivalIndex"]
    return min(members, key=lambda j: (-j["K"], j["ArrivalIndex"]))["ArrivalIndex"]


def base_choice(pending, running, by_arrival, positions, slots):
    """Policy 22 without its CPU gate: matrices up to the base slots, then longest others."""
    matrices = sum(by_arrival[a]["Algorithm"] == MATRIX for a in running)
    has_matrix = any(by_arrival[a]["Algorithm"] == MATRIX for a in pending)
    has_other = any(by_arrival[a]["Algorithm"] != MATRIX for a in pending)
    if has_matrix and (matrices < slots or not has_other):
        return first_of(MATRIX, pending, by_arrival, positions)
    others = [by_arrival[a] for a in pending if by_arrival[a]["Algorithm"] != MATRIX]
    return min(others, key=lambda j: (-j["K"], j["ArrivalIndex"]))["ArrivalIndex"]


def finish(pending, running, by_arrival, model, budget, positions, slots):
    """Seconds until the batch ends if policy 22 makes every later decision."""
    pending = sorted(pending)
    running = dict(running)
    t = 0.0
    while pending or running:
        while pending and len(running) < budget:
            a = base_choice(pending, running, by_arrival, positions, slots)
            pending.remove(a)
            running[a] = 1.0
        m = sum(by_arrival[a]["Algorithm"] == MATRIX for a in running)
        cost = {a: by_arrival[a]["K"] / 1000 * model[by_arrival[a]["Algorithm"]][m] for a in running}
        step = min(running[a] * cost[a] for a in running)
        t += step
        for a in list(running):
            running[a] -= step / cost[a]
            if running[a] <= 1e-9:
                del running[a]
    return t


def rollout(pending, running, jobs, model, budget, positions, slots):
    """Return (chosen arrival, log). running: arrival -> fraction of work left."""
    by_arrival = {j["ArrivalIndex"]: j for j in jobs}
    pending = sorted(pending)
    base = base_choice(pending, running, by_arrival, positions, slots)
    candidates = {base} | {first_of(f, pending, by_arrival, positions)
                           for f in {by_arrival[a]["Algorithm"] for a in pending}}
    predicted = {}
    for a in sorted(candidates):
        rest = [x for x in pending if x != a]
        predicted[a] = finish(rest, {**running, a: 1.0}, by_arrival, model, budget, positions, slots)
    chosen = select(base, predicted)
    return chosen, dict(Base=base, Candidates=[[a, predicted[a]] for a in sorted(predicted)], Chosen=chosen)


def select(base, predicted):
    best_a, best_t = base, predicted[base]
    for a in sorted(predicted):
        if predicted[a] < best_t - IMPROVEMENT_S:
            best_a, best_t = a, predicted[a]
    return best_a


def arrival_positions(jobs, budget):
    by_task = matrix_positions(jobs, core_matrix_slots(budget))
    return {j["ArrivalIndex"]: by_task[j["TaskId"]] for j in jobs if j["TaskId"] in by_task}


def check_rollout(log, pending, ledger, jobs, model, budget, hz, chosen_arrival):
    """Validate one logged C# decision against this independent implementation."""
    by_arrival = {j["ArrivalIndex"]: j for j in jobs}
    positions = arrival_positions(jobs, budget)
    slots = core_matrix_slots(budget)
    running = remaining(ledger, by_arrival, model, hz)
    expected, mine = rollout(pending, running, jobs, model, budget, positions, slots)
    logged = {a: t for a, t in log["Candidates"]}
    if log["Base"] != mine["Base"] or set(logged) != {a for a, _ in mine["Candidates"]}:
        raise ValueError("MixRollout candidates differ from the replay")
    for a, t in mine["Candidates"]:
        if not math.isclose(logged[a], t, rel_tol=1e-6, abs_tol=1e-6):
            raise ValueError(f"MixRollout forecast differs for arrival {a}: {logged[a]} vs {t}")
    if log["Chosen"] != chosen_arrival or select(log["Base"], logged) != chosen_arrival:
        raise ValueError("MixRollout did not start its best candidate")
