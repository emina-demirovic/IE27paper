"""Replay a dispatch using remaining work at the last committed reservation event."""


def is_matrix(job):
    return job["Algorithm"] == "numeric-matmul"


def cost(job, total_matrices):
    costs = job.get("DurationByMatrices") or []
    index = total_matrices - is_matrix(job)
    return costs[index] if index < len(costs) else job["K"]


def advance(active, elapsed_ms):
    matrices = sum(is_matrix(j) for j, _ in active.values())
    for name, (job, left) in active.items():
        active[name] = (job, max(0.0, left - elapsed_ms / cost(job, matrices)))


def choose(pending, running, capacity):
    first = pending[0]
    other = next((j for j in pending if is_matrix(j) != is_matrix(first)), None)
    if other is None:
        return first
    return compare(pending, running, capacity, first, [other], lambda queue, active: queue[0])


def choose_group(pending, running, capacity, slots, groups, sizes, total_k, first, critical=False, delay_ms=0, all_groups=False):
    group = groups[first["TaskId"]]
    candidates = {}
    for job in pending:  # Descending K, then arrival order.
        target = groups.get(job["TaskId"], -1)
        if target > group and (all_groups or target == group + 1) and job["K"] > first["K"]:
            candidates.setdefault(target, job)
    if not candidates and not critical:
        return first

    def next_job(queue, active):
        count = sum(name in groups for name in active)
        matrices = [j for j in queue if j["TaskId"] in groups]
        other = next((j for j in queue if not is_matrix(j)), None)
        if not matrices or (count >= slots and other is not None):
            return other
        free = max(1, slots - count)
        active_k = sum(sizes.get(name, 0) for name in active)
        return min(matrices, key=lambda j: (groups[j["TaskId"]], abs((active_k + free * sizes[j["TaskId"]]) *
                           len(sizes) - (count + free) * total_k)))
    return compare(pending, running, capacity, first, candidates.values(), next_job, critical, delay_ms, slots)


def compare(pending, running, capacity, first, alternatives, next_job, critical=False, delay_ms=0, slots=None):

    def finish(candidate, completions=None):
        active = running.copy()
        queue = [j for j in pending if j is not candidate]
        active[candidate["TaskId"]] = candidate, 1.0
        elapsed = 0.0
        ready = None
        while True:
            while queue and len(active) < capacity:
                job = next_job(queue, active)
                if delay_ms and (not is_matrix(job) or sum(is_matrix(j) for j, _ in active.values()) >= slots):
                    if ready is None:
                        ready = elapsed + delay_ms
                    if ready > elapsed:
                        break
                ready = None
                queue.remove(job)
                active[job["TaskId"]] = job, 1.0
            if not active and not queue:
                return elapsed
            matrices = sum(is_matrix(j) for j, _ in active.values())
            step = min((left * cost(j, matrices) for j, left in active.values()), default=float("inf"))
            if ready is not None:
                step = min(step, ready - elapsed)
            elapsed += step
            advance(active, step)
            if completions is not None:
                completions.update((name, elapsed) for name, item in active.items() if item[1] <= 1e-12)
            active = {name: item for name, item in active.items() if item[1] > 1e-12}

    completions = {} if critical else None
    base_finish = finish(first, completions)
    if critical:
        alternatives = [max((j for j in pending if is_matrix(j)), key=lambda j: completions[j["TaskId"]])]
    best = first
    for candidate in alternatives:
        if candidate is first:
            continue
        projected = finish(candidate)
        if projected + 1e-6 < base_finish:
            best, base_finish = candidate, projected
    return best
