"""Multi-computer versions of the policy-22 rule, MixRollout (33) and the fluid-LP bound.

Mirrors src/Coordinator/Scheduling/ClusterRollout.cs. Every host h has its own worker
count b_h, matrix base slots and slowdown curve s_hF(m) (m = matrix tasks running on h).
With one host everything reduces to mix_model.py.
"""
import math
import statistics
from collections import Counter, defaultdict

from mix_model import MATRIX, _isotonic, core_matrix_slots, states

IMPROVEMENT_S = 1e-6


def matrix_positions(tasks, slots):
    """Balanced longest-first matrix order (Admission.MatrixPositions) with the cluster's total slots."""
    ranked = sorted((t for t in tasks if t["Algorithm"] == MATRIX), key=lambda t: (-t["K"], t["ArrivalIndex"]))
    if not ranked:
        return {}
    groups = (len(ranked) + slots - 1) // slots
    count, total = [0] * groups, [0.0] * groups
    positions = {}
    for task in ranked:
        group = min((i for i in range(groups) if count[i] < slots), key=lambda i: (total[i], i))
        positions[task["ArrivalIndex"]] = group * slots + count[group]
        count[group] += 1
        total[group] += math.floor(task["K"] + 0.5)
    return positions


class Cluster:
    """hosts: [(host_id, workers, model or None)] in the coordinator's (ordinal) order."""

    def __init__(self, tasks, hosts):
        self.tasks = {t["ArrivalIndex"]: t for t in tasks}
        self.hosts = [(h, b, core_matrix_slots(b), model) for h, b, model in hosts]
        self.positions = matrix_positions(tasks, sum(s for _, _, s, _ in self.hosts))

    def is_matrix(self, a):
        return self.tasks[a]["Algorithm"] == MATRIX

    def first_of(self, family, pending):
        members = [a for a in pending if self.tasks[a]["Algorithm"] == family]
        if family == MATRIX:
            return min(members, key=lambda a: (self.positions[a], a))
        return min(members, key=lambda a: (-self.tasks[a]["K"], a))

    def base_choice(self, pending, host, running_matrices):
        """Policy 22 on one host, without the CPU gate."""
        others = [a for a in pending if not self.is_matrix(a)]
        matrices = [a for a in pending if self.is_matrix(a)]
        if matrices and (running_matrices < self.hosts[host][2] or not others):
            return min(matrices, key=lambda a: (self.positions[a], a))
        return min(others, key=lambda a: (-self.tasks[a]["K"], a))

    def finish(self, pending, running):
        """Seconds until the batch ends when the 22 rule makes every later decision on every host."""
        pending = set(pending)
        running = [dict(r) for r in running]
        t = 0.0
        while True:
            for h, (_, workers, _, _) in enumerate(self.hosts):
                while len(running[h]) < workers and pending:
                    a = self.base_choice(pending, h, sum(map(self.is_matrix, running[h])))
                    pending.remove(a)
                    running[h][a] = 1.0
            cost, step = {}, math.inf
            for h, (_, _, _, model) in enumerate(self.hosts):
                m = sum(map(self.is_matrix, running[h]))
                for a, left in running[h].items():
                    task = self.tasks[a]
                    cost[a] = task["K"] / 1000 * model[task["Algorithm"]][m]
                    step = min(step, left * cost[a])
            if step == math.inf:
                return t
            t += step
            for h in range(len(self.hosts)):
                for a in list(running[h]):
                    running[h][a] -= step / cost[a]
                    if running[h][a] <= 1e-9:
                        del running[h][a]

    def decide(self, pending, host, running):
        """running: per host {arrival: fraction left}. Returns (base, chosen, {candidate: seconds})."""
        base = self.base_choice(pending, host, sum(map(self.is_matrix, running[host])))
        candidates = {base} | {self.first_of(f, pending) for f in {self.tasks[a]["Algorithm"] for a in pending}}
        predicted = {}
        for c in sorted(candidates):
            state = [dict(r) for r in running]
            state[host][c] = 1.0
            predicted[c] = self.finish([a for a in pending if a != c], state)
        chosen, best = base, predicted[base]
        for c in sorted(predicted):
            if predicted[c] < best - IMPROVEMENT_S:
                chosen, best = c, predicted[c]
        return base, chosen, predicted


def check_decisions(result, tasks, models):
    """Replay every logged policy-33 decision from its logged inputs."""
    hosts = [(h["hostId"], h["workers"], models[h["hostId"]]) for h in result["hosts"]]
    cluster = Cluster(tasks, hosts)
    index = {h["hostId"]: i for i, h in enumerate(result["hosts"])}
    for d in result["decisions"]:
        running = [{int(a): left for a, left in host} for host in d["running"]]
        base, chosen, predicted = cluster.decide(d["pending"], index[d["hostId"]], running)
        logged = {int(a): t for a, t in d["candidates"]}
        if base != d["base"] or chosen != d["chosen"] or set(logged) != set(predicted) or any(
                not math.isclose(logged[a], t, rel_tol=1e-6, abs_tol=1e-6) for a, t in predicted.items()):
            raise ValueError(f"Policy 33 decision {d['seq']} differs from the Python replay")
    return len(result["decisions"])


# --------------------------------------------------------------------------- model fit

def samples(result):
    """(host, family, seconds/K, time-averaged matrices on that host) per finished task."""
    by_host = defaultdict(list)
    for r in result["tasks"]:
        if r["startedSeconds"] is not None and r["finishedSeconds"] is not None and r["hostId"]:
            by_host[r["hostId"]].append(r)
    for host, rows in by_host.items():
        events = sorted([(r["startedSeconds"], 1, r) for r in rows] + [(r["finishedSeconds"], -1, r) for r in rows],
                        key=lambda e: (e[0], e[1]))
        timeline, m = [], 0
        for t, delta, r in events:
            m += delta * (r["algorithm"] == MATRIX)
            timeline.append((t, m))
        for r in rows:
            s, e = r["startedSeconds"], r["finishedSeconds"]
            if e <= s:
                continue
            area, prev, current = 0.0, s, 0
            for t, level in timeline:
                if t <= s:
                    current = level
                    continue
                if t >= e:
                    break
                area += current * (t - prev)
                prev, current = t, level
            area += current * (e - prev)
            yield host, r["algorithm"], (e - s) / (r["kMs"] / 1000), area / (e - s)


def fit_curve(points_by_m, budget, family, min_samples=10):
    low, high = (1, budget) if family == MATRIX else (0, budget - 1)
    observed = sorted((m, statistics.median(v), len(v)) for m, v in points_by_m.items()
                      if low <= m <= high and len(v) >= min_samples)
    if not observed:
        observed = sorted((m, statistics.median(v), len(v)) for m, v in points_by_m.items() if low <= m <= high)
    if not observed:
        raise ValueError(f"No executions of {family}")
    smooth = _isotonic([v for _, v, _ in observed], [n for _, _, n in observed])
    points = {m: v for (m, _, _), v in zip(observed, smooth)}
    ms = sorted(points)
    slope = max(0.0, (points[ms[-1]] - points[ms[-2]]) / (ms[-1] - ms[-2])) if len(ms) >= 2 else 0.0
    curve = []
    for m in range(budget + 1):
        if m in points:
            curve.append(points[m])
        elif m < ms[0]:
            curve.append(points[ms[0]])
        elif m > ms[-1]:
            curve.append(points[ms[-1]] + slope * (m - ms[-1]))
        else:
            left, right = max(x for x in ms if x < m), min(x for x in ms if x > m)
            curve.append(points[left] + (points[right] - points[left]) * (m - left) / (right - left))
    return [round(v, 6) for v in curve], {str(m): n for m, _, n in observed}


def fit(results, workers_of, pool=True):
    """Per-host curves from lab runs. pool=True shares one curve among hosts with the same worker count."""
    bins = defaultdict(lambda: defaultdict(list))
    families = set()
    for result in results:
        for host, family, ratio, m in samples(result):
            key = workers_of[host] if pool else host
            bins[key, family][round(m)].append(ratio)
            families.add(family)
    models = {}
    for host, workers in workers_of.items():
        key = workers if pool else host
        model, counts = {}, {}
        for family in sorted(families):
            model[family], counts[family] = fit_curve(bins[key, family], workers, family)
        models[host] = dict(workers=workers, model=model, samples=counts, pooled=pool)
    return models


def resample(curve, workers):
    """Map a curve measured with len(curve)-1 workers onto `workers` by the busy-core fraction."""
    old = len(curve) - 1
    out = []
    for m in range(workers + 1):
        x = m * old / workers
        i = min(int(x), old - 1)
        out.append(round(curve[i] + (curve[i + 1] - curve[i]) * (x - i), 6))
    return out


# --------------------------------------------------------------------------- bound

def lower_bound(tasks, hosts):
    """Fluid-LP bound for several hosts. hosts: [(host_id, workers, model)].

    min C  s.t.  sum_s t_hs <= C for every host,  sum_h sum_s t_hs R_hsF >= W_F,  t >= 0.
    """
    import numpy as np
    from scipy.optimize import linprog

    work, counts = Counter(), Counter()
    for t in tasks:
        work[t["Algorithm"]] += t["K"] / 1000
        counts[t["Algorithm"]] += 1
    families = sorted(work)
    columns = []  # (host index, state)
    for h, (_, workers, _) in enumerate(hosts):
        columns += [(h, s) for s in states(dict(counts), workers)]
    n = len(columns) + 1  # last variable is C
    rows, rhs = [], []
    for f in families:
        row = np.zeros(n)
        for j, (h, s) in enumerate(columns):
            model = hosts[h][2]
            if s.get(f):
                row[j] = -s[f] / model[f][s.get(MATRIX, 0)]
        rows.append(row)
        rhs.append(-work[f])
    for h in range(len(hosts)):
        row = np.zeros(n)
        for j, (hj, _) in enumerate(columns):
            if hj == h:
                row[j] = 1.0
        row[-1] = -1.0
        rows.append(row)
        rhs.append(0.0)
    cost = np.zeros(n)
    cost[-1] = 1.0
    res = linprog(cost, A_ub=np.array(rows), b_ub=np.array(rhs), bounds=(0, None), method="highs")
    if res.status != 0:
        raise ValueError(f"Lower-bound LP failed: {res.message}")
    longest = max(t["K"] / 1000 * min(min(model[t["Algorithm"]][1 if t["Algorithm"] == MATRIX else 0:])
                                      for _, _, model in hosts) for t in tasks)
    return dict(lp_s=float(res.fun), longest_s=longest, bound_s=max(float(res.fun), longest))
