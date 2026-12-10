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
    for host, family, ratio, m, _ in _samples(result):
        yield host, family, ratio, m


def _samples(result):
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
            yield host, r["algorithm"], (e - s) / (r["kMs"] / 1000), area / (e - s), r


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


def task_config(name):
    """Configuration of a lab task name such as 'm1600x900-07' -> 'm1600x900'."""
    return name.rsplit("-", 1)[0]


def fit(results, workers_of, pool=True, k_factors=True, iterations=4):
    """Per-host curves from lab runs. pool=True shares one curve among hosts with the same worker count.

    With k_factors=True the K of every task configuration is retrained as well: the curves
    and one multiplicative factor per configuration (K_model = K * factor) are fitted in
    turn, each factor being the median ratio of measured to predicted duration. The
    curves keep the family's overall speed; the factors fix configurations whose K was
    predicted too high or too low relative to the rest of their family.
    """
    rows = []  # (curve key, family, config, seconds / K, matrices)
    families = set()
    for result in results:
        for host, family, ratio, m, r in _samples(result):
            rows.append((workers_of[host] if pool else host, family, task_config(r["name"]), ratio, m))
            families.add(family)
    factor = defaultdict(lambda: 1.0)
    for step in range(iterations if k_factors else 1):
        bins = defaultdict(lambda: defaultdict(list))
        for key, family, cfg, ratio, m in rows:
            bins[key, family][round(m)].append(ratio / factor[cfg])
        curves = {}
        for key in {r[0] for r in rows}:
            budget = key if pool else workers_of[key]
            for family in sorted(families):
                curves[key, family] = fit_curve(bins[key, family], budget, family)
        if not k_factors:
            break
        ratios = defaultdict(list)
        for key, family, cfg, ratio, m in rows:
            curve = curves[key, family][0]
            low = int(min(max(m, 0), len(curve) - 1))
            high = min(low + 1, len(curve) - 1)
            # The curves were fitted on ratio / factor, so the residual is taken against the
            # current factor too; without it every step would multiply the old factor in again.
            ratios[cfg].append(ratio / factor[cfg] / (curve[low] + (curve[high] - curve[low]) * (m - low)))
        factor = defaultdict(lambda: 1.0, {cfg: round(factor[cfg] * statistics.median(v), 6)
                                           for cfg, v in ratios.items() if len(v) >= 10})
    models = {}
    for host, workers in workers_of.items():
        key = workers if pool else host
        model = {f: curves[key, f][0] for f in sorted(families)}
        counts = {f: curves[key, f][1] for f in sorted(families)}
        models[host] = dict(workers=workers, model=model, samples=counts, pooled=pool)
        if k_factors:
            models[host]["k_factors"] = dict(sorted(factor.items()))
    return models


def with_k_factors(tasks, factors):
    """Copies of the tasks with K scaled by the retrained factor of their configuration."""
    if not factors:
        return tasks
    return [dict(t, K=t["K"] * factors.get(task_config(t["TaskId"]), 1.0)) for t in tasks]


def resample(curve, workers):
    """Map a curve measured with len(curve)-1 workers onto `workers` by the busy-core fraction."""
    old = len(curve) - 1
    out = []
    for m in range(workers + 1):
        x = m * old / workers
        i = min(int(x), old - 1)
        out.append(round(curve[i] + (curve[i + 1] - curve[i]) * (x - i), 6))
    return out


# --------------------------------------------------------------------------- plan (policy 34)

def simulate_order(tasks, hosts, rank, assigned=None):
    """Makespan when every free worker takes the pending task with the lowest rank.

    hosts: [(host_id, workers, model)] in the order the coordinator visits them (it walks
    online workers by WorkerId, '<host>-wNN', so hosts sorted by name). Matches the fluid
    model of Cluster: a task progresses at 1 / (K * s_hF(m)) and m counts matrices on h.
    With a list `assigned`, assigned[i] is set to the index of the host task i ran on.
    """
    pending = sorted(range(len(tasks)), key=lambda i: rank[i])
    return _simulate(tasks, hosts, [pending] * len(hosts), shared=True, assigned=assigned)


def simulate_pinned(tasks, hosts, host_of, rank, busy=None):
    """Makespan when task i may run only on host host_of[i] (an index into hosts) and a free
    worker of host h takes h's pending task with the lowest rank (policy 35). With a list
    `busy`, busy[h] is set to the worker-seconds host h spends running tasks."""
    queues = [[] for _ in hosts]
    for i in sorted(range(len(tasks)), key=lambda i: rank[i]):
        queues[host_of[i]].append(i)
    return _simulate(tasks, hosts, queues, shared=False, busy=busy)


def _simulate(tasks, hosts, queues, shared, assigned=None, busy=None):
    """Fluid simulation. shared=True: queues[0] is one queue for all hosts, visited in host
    order; otherwise queues[h] is host h's own queue."""
    position = [0] * (1 if shared else len(hosts))
    running = [dict() for _ in hosts]
    is_matrix = [t["Algorithm"] == MATRIX for t in tasks]
    now = 0.0
    while True:
        for h, (_, workers, _) in enumerate(hosts):
            q = 0 if shared else h
            queue = queues[h]
            while len(running[h]) < workers and position[q] < len(queue):
                running[h][queue[position[q]]] = 1.0
                if assigned is not None:
                    assigned[queue[position[q]]] = h
                position[q] += 1
        cost, step = {}, math.inf
        for h, (_, _, model) in enumerate(hosts):
            m = sum(is_matrix[i] for i in running[h])
            for i, left in running[h].items():
                cost[i] = tasks[i]["K"] / 1000 * model[tasks[i]["Algorithm"]][m]
                step = min(step, left * cost[i])
        if step == math.inf:
            return now
        now += step
        if busy is not None:
            for h in range(len(hosts)):
                busy[h] += len(running[h]) * step
        for h in range(len(hosts)):
            for i in list(running[h]):
                running[h][i] -= step / cost[i]
                if running[h][i] <= 1e-9:
                    del running[h][i]


def plan_order(tasks, hosts, seconds=10.0, seed=0):
    """Policy 34: an order of the whole batch, planned before it is released.

    Starts from the better of arrival order and longest-K-first, then local search
    (swap two tasks or move one) for `seconds`, keeping a change when the simulated
    makespan is not worse. Returns (ArrivalIndex values in planned order, predicted
    makespan, number of simulated orders).
    """
    import random
    import time
    rng = random.Random(seed)
    n = len(tasks)
    starts = [sorted(range(n), key=lambda i: tasks[i]["ArrivalIndex"]),
              sorted(range(n), key=lambda i: (-tasks[i]["K"], tasks[i]["ArrivalIndex"]))]
    evaluations, best = 0, None
    for order in starts:
        value = simulate_order(tasks, hosts, {i: k for k, i in enumerate(order)})
        evaluations += 1
        if best is None or value < best[0]:
            best = (value, order)
    value, order = best
    deadline = time.monotonic() + seconds
    while n > 1 and time.monotonic() < deadline:
        candidate = list(order)
        i, j = rng.randrange(n), rng.randrange(n)
        if rng.random() < 0.5:
            candidate[i], candidate[j] = candidate[j], candidate[i]
        else:
            candidate.insert(j, candidate.pop(i))
        trial = simulate_order(tasks, hosts, {i: k for k, i in enumerate(candidate)})
        evaluations += 1
        if trial <= value:
            value, order = trial, candidate
    return [tasks[i]["ArrivalIndex"] for i in order], value, evaluations


# --------------------------------------------------------------------------- plan with hosts (policy 35)

def efficiency_assignment(tasks, hosts):
    """Greedy start for policy 35: longest task first, each to the host where the batch would
    end soonest, judged by that host's speed for the task's family.

    A host's speed for family F is K * s_hF at a typical load: the middle of its curve. The
    host's estimated end is max(work assigned / workers, its longest single task), so a big
    matrix goes where it runs fastest unless that host is already full.
    """
    speed = [{f: c[len(c) // 2] for f, c in model.items()} for _, _, model in hosts]
    load = [0.0] * len(hosts)
    longest = [0.0] * len(hosts)
    host_of = [0] * len(tasks)

    def end(h, seconds):
        return max((load[h] + seconds) / hosts[h][1], longest[h], seconds)

    for i in sorted(range(len(tasks)), key=lambda i: (-tasks[i]["K"], tasks[i]["ArrivalIndex"])):
        seconds = [tasks[i]["K"] / 1000 * speed[h][tasks[i]["Algorithm"]] for h in range(len(hosts))]
        best = min(range(len(hosts)), key=lambda h: (end(h, seconds[h]), h))
        host_of[i] = best
        load[best] += seconds[best]
        longest[best] = max(longest[best], seconds[best])
    return host_of


def plan_pinned(tasks, hosts, seconds=10.0, seed=0):
    """Policy 35: a host and an order for every task, planned before the batch is released.

    Unlike policy 34, the coordinator then gives a task only to a worker of its planned
    host, so small timing differences cannot send a big task to a slower computer. Starts
    from the best of: the efficiency assignment above, and the hosts that arrival order or
    longest-first would reach in the simulator. Then local search for `seconds`: move a task
    to another host, swap the hosts of two tasks, or swap/move two tasks in the order;
    a change is kept when the simulated makespan is not worse. Ties go to the plan with the
    lower highest load per worker (busy worker-seconds / workers), so equal makespans do not
    drift into piling work on one computer, which a wrong K would hurt more.
    Returns ({ArrivalIndex: host_id}, ArrivalIndex values in planned order, predicted
    makespan, number of simulated plans).
    """
    import random
    import time
    rng = random.Random(seed)
    n, k = len(tasks), len(hosts)
    lpt = sorted(range(n), key=lambda i: (-tasks[i]["K"], tasks[i]["ArrivalIndex"]))
    starts = [(efficiency_assignment(tasks, hosts), lpt)]
    for order in (sorted(range(n), key=lambda i: tasks[i]["ArrivalIndex"]), lpt):
        assigned = [0] * n
        simulate_order(tasks, hosts, {i: r for r, i in enumerate(order)}, assigned)
        starts.append((assigned, order))
    def objective(host_of, order):
        busy = [0.0] * k
        makespan = simulate_pinned(tasks, hosts, host_of, {i: r for r, i in enumerate(order)}, busy)
        return makespan, max(b / hosts[h][1] for h, b in enumerate(busy))

    evaluations, best = 0, None
    for host_of, order in starts:
        value = objective(host_of, order)
        evaluations += 1
        if best is None or value < best[0]:
            best = (value, list(host_of), list(order))
    value, host_of, order = best
    deadline = time.monotonic() + seconds
    while n > 1 and time.monotonic() < deadline:
        new_hosts, new_order = host_of, order
        move = rng.random()
        i, j = rng.randrange(n), rng.randrange(n)
        if move < 0.4 and k > 1:
            new_hosts = list(host_of)
            new_hosts[i] = (host_of[i] + rng.randrange(1, k)) % k
        elif move < 0.6:
            if host_of[i] == host_of[j]:
                continue
            new_hosts = list(host_of)
            new_hosts[i], new_hosts[j] = host_of[j], host_of[i]
        else:
            new_order = list(order)
            if rng.random() < 0.5:
                new_order[i], new_order[j] = new_order[j], new_order[i]
            else:
                new_order.insert(j, new_order.pop(i))
        trial = objective(new_hosts, new_order)
        evaluations += 1
        if trial <= value:
            value, host_of, order = trial, new_hosts, new_order
    plan_hosts = {tasks[i]["ArrivalIndex"]: hosts[host_of[i]][0] for i in range(n)}
    return plan_hosts, [tasks[i]["ArrivalIndex"] for i in order], value[0], evaluations


# --------------------------------------------------------------------------- bound

def lower_bound(tasks, hosts, pinned=4, time_limit=30.0):
    """Lower bound on the makespan for several hosts. hosts: [(host_id, workers, model)].

    Plain fluid LP (lp_s):
        min C  s.t.  sum_s t_hs <= C for every host,  sum_h sum_s t_hs R_hsF >= W_F,  t >= 0,
    where s runs over the possible running mixes of a host and R_hsF is the rate at which
    mix s on host h finishes family-F work. It lets every task be cut into pieces and
    spread over hosts, so it ends with every host finishing at the same moment.

    Whole-task bound (whole_s), a small mixed-integer program on top of the same LP:
      * every task goes to exactly one host: y_ch copies of each configuration c on host h
        are integers, and each host must finish the work of the tasks it was given;
      * the `pinned` longest tasks run on one worker at a time: each is its own family with
        at most one copy running, and it slows down with the matrices next to it.
    Every real schedule satisfies both, so this is still a valid bound; inside a host the
    work stays fluid. If the solver stops at time_limit the proven dual bound is used.

    longest_s is the longest task alone on an otherwise empty host.
    bound_s = max(lp_s, whole_s, longest_s).
    """
    longest = max(t["K"] / 1000 * min(min(model[t["Algorithm"]][1 if t["Algorithm"] == MATRIX else 0:])
                                      for _, _, model in hosts) for t in tasks)
    plain = _whole_task_bound(tasks, hosts, 0, integral=False, time_limit=time_limit)
    whole = _whole_task_bound(tasks, hosts, pinned, integral=True, time_limit=time_limit)
    return dict(lp_s=plain, whole_s=whole, longest_s=longest, bound_s=max(plain, whole, longest))


def _whole_task_bound(tasks, hosts, pinned, integral, time_limit):
    import numpy as np
    from itertools import combinations
    from scipy.optimize import Bounds, LinearConstraint, milp

    pinned_tasks = sorted(tasks, key=lambda t: (-t["K"], t["ArrivalIndex"]))[:max(0, pinned)]
    pinned_ids = {t["ArrivalIndex"] for t in pinned_tasks}
    configs = Counter((t["Algorithm"], t["K"]) for t in tasks if t["ArrivalIndex"] not in pinned_ids)
    configs = sorted(configs.items())
    counts = Counter()
    for (f, _), n in configs:
        counts[f] += n
    families = sorted(counts)
    H, P = len(hosts), len(pinned_tasks)

    # Variables: t_(h,s,sub) for every column, then y_ch, then z_ih, then C.
    columns = []
    for h, (_, workers, _) in enumerate(hosts):
        subsets = [c for r in range(P + 1) for c in combinations(range(P), r)]
        bases = [{}] + list(states(dict(counts), workers)) if counts else [{}]
        for base in bases:
            for sub in subsets:
                if 1 <= sum(base.values()) + len(sub) <= workers:
                    columns.append((h, base, sub))
    nt, ny, nz = len(columns), len(configs) * H, P * H
    n = nt + ny + nz + 1
    y = lambda c, h: nt + c * H + h
    z = lambda i, h: nt + ny + i * H + h
    C = n - 1

    def matrices(base, sub):
        return base.get(MATRIX, 0) + sum(pinned_tasks[i]["Algorithm"] == MATRIX for i in sub)

    rows, lo, hi = [], [], []

    def add(row, low, high):
        rows.append(row); lo.append(low); hi.append(high)

    for h in range(H):
        model = hosts[h][2]
        for f in families:  # work finished on h >= work of the tasks given to h
            row = np.zeros(n)
            for j, (hj, base, sub) in enumerate(columns):
                if hj == h and base.get(f):
                    row[j] = base[f] / model[f][matrices(base, sub)]
            for c, ((fc, k), _) in enumerate(configs):
                if fc == f:
                    row[y(c, h)] = -k / 1000
            add(row, 0.0, np.inf)
        for i, t in enumerate(pinned_tasks):  # pinned task i, if it is on h, finishes there
            row = np.zeros(n)
            for j, (hj, base, sub) in enumerate(columns):
                if hj == h and i in sub:
                    row[j] = 1.0 / model[t["Algorithm"]][matrices(base, sub)]
            row[z(i, h)] = -t["K"] / 1000
            add(row, 0.0, np.inf)
        row = np.zeros(n)  # time on h <= C
        for j, (hj, _, _) in enumerate(columns):
            if hj == h:
                row[j] = 1.0
        row[C] = -1.0
        add(row, -np.inf, 0.0)
    for c, (_, count) in enumerate(configs):  # every copy goes somewhere
        row = np.zeros(n)
        for h in range(H):
            row[y(c, h)] = 1.0
        add(row, count, count)
    for i in range(P):  # every pinned task goes to one host
        row = np.zeros(n)
        for h in range(H):
            row[z(i, h)] = 1.0
        add(row, 1.0, 1.0)
    # Identical hosts are interchangeable: order them by assigned work (symmetry breaking).
    kinds = [(workers, json_key(model)) for _, workers, model in hosts]
    for h in range(H - 1):
        if kinds[h] == kinds[h + 1]:
            row = np.zeros(n)
            for c, ((_, k), _) in enumerate(configs):
                row[y(c, h)] += k / 1000
                row[y(c, h + 1)] -= k / 1000
            for i, t in enumerate(pinned_tasks):
                row[z(i, h)] += t["K"] / 1000
                row[z(i, h + 1)] -= t["K"] / 1000
            add(row, 0.0, np.inf)

    upper = np.full(n, np.inf)
    for c, (_, count) in enumerate(configs):
        for h in range(H):
            upper[y(c, h)] = count
    upper[nt + ny:nt + ny + nz] = 1.0
    integrality = np.zeros(n)
    if integral:
        integrality[nt:nt + ny + nz] = 1
    cost = np.zeros(n)
    cost[C] = 1.0
    res = milp(cost, constraints=LinearConstraint(np.array(rows), lo, hi), bounds=Bounds(0, upper),
               integrality=integrality, options={"time_limit": time_limit, "disp": False})
    if res.status == 0:
        return float(res.fun)
    dual = getattr(res, "mip_dual_bound", None)
    if dual is not None and np.isfinite(dual):
        return float(dual)
    raise ValueError(f"Lower-bound program failed: {res.message}")


def json_key(model):
    return tuple((f, tuple(model[f])) for f in sorted(model))
