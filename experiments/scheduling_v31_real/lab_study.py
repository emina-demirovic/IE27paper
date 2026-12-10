"""Paired FIFO (01) / policy 22 / policy 33 / policy 34 / policy 35 study on several computers.

The coordinator runs FIFO, 22 and 33 itself (src/Coordinator/Scheduling); this script
submits one batch per policy run, waits, checks the results and writes the tables.
Policy 34 (planned order) is planned here, right before its batch: a local search in the
fluid simulator orders the whole batch, and the batch is submitted as FIFO in that order.
Policy 35 (pinned plan) is planned here as well, but picks a computer for every task too:
the coordinator gives a task only to a worker of its planned computer.

  python lab_study.py hosts  --url http://COORDINATOR:5031
  python lab_study.py smoke  --url http://COORDINATOR:5031
  python lab_study.py run    --url http://COORDINATOR:5031 --sizes 96 192 --rounds 6   (FIFO, 22, 33, 34)
  python lab_study.py run    --url http://COORDINATOR:5031 --sizes 192 --mix C
  python lab_study.py fit    --study lab-results/NAME [lab-results/NAME2 ...] [--out FILE]
  python lab_study.py record --study lab-results/NAME [...]   (add to benchmarks/data/attempts.csv)
  python lab_study.py fit    --study lab-results/NAME --from-dataset   (learn from all recorded lab runs)
  python lab_study.py report --study lab-results/NAME
  python lab_study.py abort  --url http://COORDINATOR:5031

Only the standard library is needed; SciPy adds the lower-bound columns.
"""
import argparse
import csv
import json
import math
import random
import statistics
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from itertools import permutations
from pathlib import Path

import cluster_model

HERE = Path(__file__).resolve().parent
TEMPLATE = HERE / "expanded-cartpole/matrix-next-group-23-first10-b10-p1/r01.json"
REFERENCES = HERE / "expanded-cartpole"
PRIORS = HERE / "lab_models"
RESULTS = HERE / "lab-results"
CODE = {"01": "FIFO", "22": "MatrixElasticCores", "33": "MixRollout", "34": "PlannedOrder", "35": "PinnedPlan"}
POLICY_SETS = ["01-22-33-34", "01-22-33", "01-22", "01-33", "01-34", "01-33-34",
               "01-22-33-34-35", "01-22-33-35", "01-33-34-35", "01-33-35", "01-34-35", "01-35"]
LABEL = {v: k for k, v in CODE.items()}
SMOKE_CONFIGS = {"cp5000", "cp25000", "rf420", "rf1050", "m832x275", "m960x245"}
MASTER = 738612049


# --------------------------------------------------------------------------- HTTP

def call(url, path, body=None, timeout=60):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url.rstrip("/") + path, data=data, method="GET" if body is None else "POST",
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            text = response.read().decode()
            return json.loads(text) if text else None
    except urllib.error.HTTPError as error:
        raise SystemExit(f"{path}: HTTP {error.code}: {error.read().decode()[:500]}") from None
    except urllib.error.URLError as error:
        raise SystemExit(f"Cannot reach the coordinator at {url}: {error.reason}") from None


def hosts_of(url):
    return {h["hostId"]: h["workers"] for h in call(url, "/api/scheduling/hosts")}


# --------------------------------------------------------------------------- workload

def config(task):
    return task["TaskId"].rsplit("-", 1)[0]


def scaled_jobs(template, size):
    """Same proportional scaling as length_study.scaled_jobs."""
    from collections import Counter
    counts = Counter(config(j) for j in template)
    prototype = {config(j): j for j in template}
    copies = Counter()
    for _ in range(size):
        choices = sorted(counts)
        if size >= len(counts) and len(copies) < len(counts):
            choices = [c for c in choices if c not in copies]
        c = max(choices, key=lambda c: size * counts[c] - len(template) * copies[c])
        copies[c] += 1
    return [dict(prototype[c], TaskId=f"{c}-{i:02}") for c in sorted(copies) for i in range(copies[c])]


MIXES = {
    "A": "the template's proportions (about 80% of the work is matrix multiplication)",
    "B": "A without the two largest matrix configurations, refilled with matrix and RF tasks",
    "C": "A with half the matrix tasks, refilled with RF and Q-learning tasks",
}
GIANT_K = 100_000  # K above this: the two largest matrix configurations (149k and 183k)


def mix_jobs(template, size, mix="A"):
    """Workload for --mix. B and C keep the total work K of mix A at the same size.

    The tasks removed from A are replaced by extra copies of the allowed configurations,
    one copy of each in turn (sorted by configuration name) until the work is matched,
    so a size-192 B or C batch has more than 192 tasks.
    """
    from collections import Counter
    jobs = scaled_jobs(template, size)
    if mix == "A":
        return jobs
    prototype = {config(j): j for j in jobs}
    counts = Counter(config(j) for j in jobs)
    target = sum(j["K"] for j in jobs)
    matrix = lambda c: prototype[c]["Algorithm"] == cluster_model.MATRIX
    if mix == "B":
        counts = Counter({c: n for c, n in counts.items() if not (matrix(c) and prototype[c]["K"] > GIANT_K)})
        refill = [c for c in sorted(counts) if prototype[c]["Algorithm"] in (cluster_model.MATRIX, "random-forest")]
    elif mix == "C":
        counts = Counter({c: (n // 2 if matrix(c) else n) for c, n in counts.items()})
        refill = [c for c in sorted(prototype) if not matrix(c)]
    else:
        raise ValueError(f"Unknown mix {mix}")
    i = 0
    while sum(prototype[c]["K"] * n for c, n in counts.items()) < target - 1e-9:
        counts[refill[i % len(refill)]] += 1
        i += 1
    return [dict(prototype[c], TaskId=f"{c}-{k:02}") for c in sorted(counts) for k in range(counts[c])]


def shuffle(jobs, seed):
    result = list(jobs)
    random.Random(seed).shuffle(result)
    return [{k: v for k, v in dict(j, ArrivalIndex=i).items() if k in
             ("TaskId", "ArrivalIndex", "Algorithm", "Environment", "MaxSteps", "Seed", "K")}
            for i, j in enumerate(result)]


def template(smoke=False):
    jobs = json.loads(TEMPLATE.read_text())
    return [j for j in jobs if config(j) in SMOKE_CONFIGS] if smoke else jobs


# --------------------------------------------------------------------------- models

def load_models(hosts, path=None):
    """{host: {workers, model, source}} for every host, from a file or the bundled priors."""
    priors = {}
    for file in sorted(PRIORS.glob("*.json")):
        data = json.loads(file.read_text())
        priors.setdefault(data["workers"], (file.name, data["model"]))
    given = json.loads(Path(path).read_text()) if path else {}
    models = {}
    for host, workers in hosts.items():
        if host in given:
            entry = given[host]
            if entry["workers"] != workers:
                raise SystemExit(f"{path}: {host} was fitted with {entry['workers']} workers, now {workers}.")
            models[host] = dict(workers=workers, model=entry["model"], source=f"{Path(path).name}:{host}")
            if entry.get("k_factors"):
                models[host]["k_factors"] = entry["k_factors"]
        elif given.get("workers") == workers and "model" in given:
            models[host] = dict(workers=workers, model=given["model"], source=Path(path).name)
        elif workers in priors:
            name, model = priors[workers]
            models[host] = dict(workers=workers, model=model, source=name)
        elif priors:
            nearest = min(priors, key=lambda b: (abs(b - workers), b))
            name, model = priors[nearest]
            print(f"WARNING: no model for {workers} workers on {host}; resampling {name}. "
                  "Fit a lab model after a few FIFO/22 rounds (lab_study.py fit).", flush=True)
            models[host] = dict(workers=workers, model={f: cluster_model.resample(c, workers) for f, c in model.items()},
                                source=f"{name} resampled to {workers}")
        else:
            raise SystemExit(f"No slowdown model for {host}.")
    return models


def k_factors(models):
    """Retrained K factors (from lab_study.py fit), shared by all hosts; {} when absent."""
    return next((m["k_factors"] for m in (models or {}).values() if m.get("k_factors")), {})


def model_tasks(manifest, models):
    """The manifest with K as the model sees it (template K times the retrained factor)."""
    return cluster_model.with_k_factors(manifest, k_factors(models))


def bound(tasks, models, hosts):
    tasks = model_tasks(tasks, models)
    try:
        return cluster_model.lower_bound(tasks, [(h, hosts[h], models[h]["model"]) for h in sorted(hosts)],
                                         time_limit=10)["bound_s"]
    except ImportError:
        return None


# --------------------------------------------------------------------------- one run

def run_batch(url, manifest, policy, models, timeout_s, quiet=False, plan_seconds=10.0):
    tasks = model_tasks(manifest, models)
    plan = None
    if policy == "PlannedOrder":
        # Hosts in the order the coordinator visits workers (by WorkerId '<host>-wNN').
        hosts = [(h, models[h]["workers"], models[h]["model"]) for h in sorted(models)]
        began = time.time()
        order, predicted, evaluations = cluster_model.plan_order(tasks, hosts, plan_seconds)
        rank = {a: k for k, a in enumerate(order)}
        tasks = sorted(tasks, key=lambda j: rank[j["ArrivalIndex"]])
        plan = dict(seconds=round(time.time() - began, 3), predicted_s=round(predicted, 3), evaluations=evaluations,
                    order=[j["TaskId"] for j in tasks])
        if not quiet:
            print(f"  plan: {evaluations} orders in {plan['seconds']:.1f} s, predicted {predicted:.1f} s", flush=True)
    elif policy == "PinnedPlan":
        hosts = [(h, models[h]["workers"], models[h]["model"]) for h in sorted(models)]
        began = time.time()
        host_of, order, predicted, evaluations = cluster_model.plan_pinned(tasks, hosts, plan_seconds)
        rank = {a: k for k, a in enumerate(order)}
        tasks = [dict(j, Host=host_of[j["ArrivalIndex"]]) for j in sorted(tasks, key=lambda j: rank[j["ArrivalIndex"]])]
        plan = dict(seconds=round(time.time() - began, 3), predicted_s=round(predicted, 3), evaluations=evaluations,
                    order=[j["TaskId"] for j in tasks], hosts={j["TaskId"]: j["Host"] for j in tasks})
        if not quiet:
            per_host = {h: sum(j["Host"] == h for j in tasks) for h, _, _ in hosts}
            print(f"  plan: {evaluations} plans in {plan['seconds']:.1f} s, predicted {predicted:.1f} s, "
                  f"tasks per computer {per_host}", flush=True)
    body = dict(policy="FIFO" if policy == "PlannedOrder" else policy,
                tasks=[dict(name=j["TaskId"], algorithm=j["Algorithm"], environment=j["Environment"],
                            seed=j["Seed"], maxSteps=j["MaxSteps"], kMs=j["K"], timeoutSeconds=900,
                            **({"host": j["Host"]} if "Host" in j else {})) for j in tasks])
    if policy == "MixRollout":
        body["models"] = {h: m["model"] for h, m in models.items()}
    started = time.time()
    call(url, "/api/scheduling/batches", body, timeout=120)
    last = -1
    while True:
        time.sleep(2)
        state = call(url, "/api/scheduling/batches/current", timeout=60)
        if state["done"] != last and not quiet:
            print(f"  {state['done']}/{state['total']} done, {time.time() - started:.0f} s", end="\r", flush=True)
            last = state["done"]
        if state["finished"]:
            if not quiet:
                print(" " * 60, end="\r")
            if plan:
                state = dict(state, policy=policy, submitted_as=body["policy"], plan=plan)
            return state
        if time.time() - started > timeout_s:
            raise SystemExit(f"Batch did not finish within {timeout_s} s; inspect the coordinator, then run abort.")


def references():
    refs = {}
    for file in REFERENCES.glob("reference-*.json"):
        data = json.loads(file.read_text())
        refs[data["config"]] = data["metrics"]
    return refs


def validate(state, manifest, models, refs, check_all):
    tasks = state["tasks"]
    if len(tasks) != len(manifest):
        raise SystemExit("The batch lost tasks.")
    if "hosts" in state.get("plan", {}):
        moved = [t["name"] for t in tasks if t["hostId"] != state["plan"]["hosts"][t["name"]]]
        if moved:
            raise SystemExit(f"Policy 35: {len(moved)} tasks ran on another computer than planned, e.g. {moved[:3]}")
    bad = [t["name"] for t in tasks if t["status"] != "Completed" or t["attempt"] != 1]
    if bad:
        raise SystemExit(f"Not every task completed on its first attempt: {bad[:5]} "
                         f"({tasks[[t['name'] for t in tasks].index(bad[0])]['resultMessage']})")
    mismatched = []
    for t in tasks:
        expected = refs.get(t["name"].rsplit("-", 1)[0])
        actual = json.loads(t["metricsJson"] or "{}")
        if expected is None:
            continue
        if "checksum" in expected and math.isclose(actual.get("checksum", math.nan), expected["checksum"], rel_tol=1e-9):
            actual["checksum"] = expected["checksum"]
        if actual != expected:
            mismatched.append(t["name"])
    replayed = 0
    if state["policy"] == "MixRollout":
        decisions = state["decisions"]
        if not check_all and len(decisions) > 12:
            picked = sorted({0, len(decisions) - 1, *random.Random(len(decisions)).sample(range(len(decisions)), 10)})
            state = dict(state, decisions=[decisions[i] for i in picked])
        replayed = cluster_model.check_decisions(state, model_tasks(manifest, models),
                                                 {h: m["model"] for h, m in models.items()})
    return mismatched, replayed


def stats(state):
    tasks = state["tasks"]
    makespan = state["makespanSeconds"]
    hosts = {}
    for h in state["hosts"]:
        mine = [t for t in tasks if t["hostId"] == h["hostId"]]
        busy = sum(t["finishedSeconds"] - t["startedSeconds"] for t in mine)
        hosts[h["hostId"]] = dict(tasks=len(mine), busy_pct=round(100 * busy / (h["workers"] * makespan), 1),
                                  last_finish_s=round(max((t["finishedSeconds"] for t in mine), default=0), 2))
    return dict(makespan_s=round(makespan, 3), last_start_s=round(max(t["startedSeconds"] for t in tasks), 3),
                first_idle_s=round(min(h["last_finish_s"] for h in hosts.values()), 3), hosts=hosts)


# --------------------------------------------------------------------------- tables

def write_table(path, rows):
    if not rows:
        return
    keys = list(dict.fromkeys(k for r in rows for k in r))
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, keys)
        writer.writeheader()
        writer.writerows(rows)
    tmp.replace(path)


def summarize(study):
    meta = json.loads((study / "study.json").read_text())
    policies = meta["policies"]
    # The bound is only as good as the model: prefer curves fitted on these computers.
    fitted = study / "fitted-models.json"
    bound_models = json.loads(fitted.read_text()) if fitted.exists() else meta.get("models")
    if bound_models and any(h not in bound_models for h in meta["hosts"]):
        bound_models = None
    runs, pairs = [], []
    for size in meta["sizes"]:
        for manifest_path in sorted((study / f"n{size}").glob("r[0-9][0-9].json")):
            manifest = json.loads(manifest_path.read_text())
            times, row = {}, dict(size=size, round=manifest_path.stem)
            for policy in policies:
                result = manifest_path.with_name(f"{manifest_path.stem}-{LABEL[policy]}.json")
                if not result.exists():
                    continue
                data = json.loads(result.read_text())
                times[policy] = data["stats"]["makespan_s"]
                if manifest_path.stem != "r00":
                    runs.append(dict(size=size, round=manifest_path.stem, slot=data["slot"], policy=LABEL[policy],
                                     makespan_s=times[policy], last_start_s=data["stats"]["last_start_s"],
                                     first_idle_s=data["stats"]["first_idle_s"],
                                     result_mismatches=len(data["mismatched"]),
                                     plan_s=data.get("plan", {}).get("seconds", ""),
                                     plan_predicted_s=data.get("plan", {}).get("predicted_s", "")))
                if "plan" in data:
                    row[f"plan{LABEL[policy]}_s"] = data["plan"]["seconds"]
            if manifest_path.stem == "r00" or len(times) != len(policies):
                continue
            fifo = times["FIFO"]
            for policy in policies[1:]:
                row[f"policy{LABEL[policy]}_s"] = times[policy]
            row["fifo_s"] = fifo
            for policy in policies[1:]:
                row[f"saved_{LABEL[policy]}_vs_fifo_s"] = round(fifo - times[policy], 3)
            if "MatrixElasticCores" in times and "MixRollout" in times:
                row["saved_33_vs_22_s"] = round(times["MatrixElasticCores"] - times["MixRollout"], 3)
            if "MixRollout" in times and "PlannedOrder" in times:
                row["saved_34_vs_33_s"] = round(times["MixRollout"] - times["PlannedOrder"], 3)
            if "PlannedOrder" in times and "PinnedPlan" in times:
                row["saved_35_vs_34_s"] = round(times["PlannedOrder"] - times["PinnedPlan"], 3)
            if "MixRollout" in times and "PinnedPlan" in times:
                row["saved_35_vs_33_s"] = round(times["MixRollout"] - times["PinnedPlan"], 3)
            b = bound(manifest, bound_models, meta["hosts"]) if bound_models else None
            if b:
                row["bound_s"] = round(b, 3)
                for policy in policies:
                    row[f"{LABEL[policy]}_above_bound_pct"] = round(100 * (times[policy] / b - 1), 2)
            pairs.append(row)
    summary = []
    for size in meta["sizes"]:
        current = [r for r in pairs if r["size"] == size]
        if not current:
            continue
        aggregate = dict(size=size, rounds=len(current))
        for key in [k for k in current[0] if k not in ("size", "round")]:
            values = [r[key] for r in current if key in r]
            aggregate[f"mean_{key}"] = round(statistics.mean(values), 3)
            if key.startswith("saved_") and len(values) > 1:
                half = 1.96 * statistics.stdev(values) / math.sqrt(len(values))
                aggregate[f"ci95_{key}"] = f"[{statistics.mean(values) - half:.1f}, {statistics.mean(values) + half:.1f}]"
                aggregate[f"wins_{key}"] = f"{sum(v > 0 for v in values)}/{len(values)}"
        summary.append(aggregate)
    write_table(study / "runs.csv", runs)
    write_table(study / "pairs.csv", pairs)
    write_table(study / "summary.csv", summary)
    return summary


# --------------------------------------------------------------------------- commands

def cmd_hosts(args):
    hosts = call(args.url, "/api/scheduling/hosts")
    if not hosts:
        print("No online workers.")
    for h in hosts:
        print(f"{h['hostId'] or '(no HostId!)':30} {h['workers']:3} workers  {h['matrixSlots']} matrix slots")
    print(f"Total: {sum(h['workers'] for h in hosts)} workers on {len(hosts)} computers")


def cmd_abort(args):
    print(call(args.url, "/api/scheduling/batches/current/abort", {}))


def run_study(args, study, sizes, rounds, smoke):
    policies = [CODE[c] for c in args.policies.split("-")]
    hosts = hosts_of(args.url)
    if not hosts:
        raise SystemExit("No online workers.")
    if "" in hosts:
        raise SystemExit("Some workers have no HostId; start them with scripts/lab/start-workers.*")
    meta_path = study / "study.json"
    if meta_path.exists():
        meta = json.loads(meta_path.read_text())
        if (meta["policies"] != policies or meta["sizes"] != sizes or meta["rounds"] != rounds
                or meta.get("mix", "A") != args.mix):
            raise SystemExit(f"{study} was started with other settings; use another --name.")
        if meta["hosts"] != hosts and not args.allow_host_change:
            raise SystemExit(f"Computers/workers changed since the study started.\n was: {meta['hosts']}\n now: {hosts}\n"
                             "Restart the missing workers, or pass --allow-host-change.")
        print(f"Resuming {study}")
    else:
        models = load_models(hosts, args.models)
        meta = dict(created=datetime.now().isoformat(timespec="seconds"), url=args.url, policies=policies, sizes=sizes,
                    rounds=rounds, mix=args.mix, seed=args.seed, hosts=hosts, models=models, smoke=smoke)
        study.mkdir(parents=True, exist_ok=True)
        meta_path.write_text(json.dumps(meta, indent=1))
    models = meta["models"]
    if any(h not in models for h in hosts):
        models = {**load_models({h: w for h, w in hosts.items() if h not in models}), **models}
    for h, m in models.items():
        print(f"model {h}: {m['source']}")
    refs = references()
    base = template(smoke)
    for size in sizes:
        rng = random.Random(f"{args.seed}/{size}")
        seeds = rng.sample(range(2**32, 2**48), rounds + 1)
        orders = list(permutations(policies))
        rng.shuffle(orders)
        folder = study / f"n{size}"
        folder.mkdir(exist_ok=True)
        jobs = mix_jobs(base, size, args.mix)
        if args.mix != "A":
            print(f"mix {args.mix} at size {size}: {len(jobs)} tasks ({MIXES[args.mix]})")
        for r, seed in enumerate(seeds):
            if smoke and r == 0:
                continue  # no warm-up round in the smoke test
            path = folder / f"r{r:02}.json"
            manifest = shuffle(jobs, seed)
            if path.exists() and json.loads(path.read_text()) != manifest:
                raise SystemExit(f"Existing workload differs: {path}")
            path.write_text(json.dumps(manifest, indent=1))
            order = orders[(r - 1) % len(orders)] if r else tuple(rng.sample(policies, len(policies)))
            for slot, policy in enumerate(order, 1):
                out = folder / f"r{r:02}-{LABEL[policy]}.json"
                tag = f"n{size} r{r:02}{' (warm-up)' if r == 0 else ''} policy {LABEL[policy]}"
                if out.exists():
                    print(f"{tag}: done earlier")
                    continue
                now = hosts_of(args.url)
                if now != meta["hosts"] and not args.allow_host_change:
                    raise SystemExit(f"Computers/workers changed.\n was: {meta['hosts']}\n now: {now}")
                print(f"{tag} ...", flush=True)
                state = run_batch(args.url, manifest, policy, models, args.batch_timeout,
                                  plan_seconds=args.plan_seconds)
                mismatched, replayed = validate(state, manifest, models, refs, args.check_all)
                summary = stats(state)
                out.write_text(json.dumps(dict(slot=slot, stats=summary, mismatched=mismatched,
                                               replayed_decisions=replayed, **state)))
                note = f", {len(mismatched)} results differ from the reference" if mismatched else ""
                note += f", {replayed} decisions replayed OK" if replayed else ""
                print(f"{tag}: {summary['makespan_s']:.1f} s{note}", flush=True)
                for row in summarize(study):
                    if row["size"] == size:
                        print("   ", {k: v for k, v in row.items() if k.startswith(("mean_saved", "wins", "rounds"))})
                if args.cooldown:
                    time.sleep(args.cooldown)
    summary = summarize(study)
    print(f"\nResults: {study}")
    for row in summary:
        print(row)


def cmd_run(args):
    mix = "" if args.mix == "A" else f"mix{args.mix}-"
    name = args.name or f"{datetime.now():%Y%m%d}-{mix}{args.policies}-" + "-".join(map(str, args.sizes))
    run_study(args, RESULTS / name, args.sizes, args.rounds, smoke=False)


def cmd_smoke(args):
    args.cooldown = 0
    args.mix = "A"
    run_study(args, RESULTS / f"smoke-{datetime.now():%Y%m%d-%H%M%S}", [12], 1, smoke=True)


def load_fit_results(study):
    """Finished runs of one study, with each task's kMs reset to the template K."""
    results = []
    for path in sorted(Path(study).glob("n*/r[0-9][0-9]-*.json")):
        result = json.loads(path.read_text())
        # Runs may have been submitted with retrained K: fit against the template K.
        base = {j["TaskId"]: j["K"] for j in json.loads(path.with_name(path.stem[:3] + ".json").read_text())}
        for t in result["tasks"]:
            t["kMs"] = base[t["name"]]
        results.append(result)
    return results


# --------------------------------------------------------------------------- shared dataset

LAB_SOURCE = "lab"


def dataset_rows(study, path, result, manifest, hosts):
    """Rows of benchmarks/data/attempts.csv for one finished lab batch: one per task.

    source 'lab' keeps them apart from the single-computer series (source 'scheduling',
    host 'danilo-mac'), whose frozen forecasts filter on both. host_id is the lab HostId,
    worker_count the workers of that computer, active_*_before what ran on that computer
    when the task started, predicted_ms the template K, dispatch_s / completion_s seconds
    from the batch release. analysis_json is the TaskAnalyzer output, so the runtime
    predictor can train on these rows like on the others.
    """
    import hashlib
    from datetime import timedelta
    import attempt_history
    jobs = {j["TaskId"]: j for j in manifest}
    digest = hashlib.sha256(path.with_name(path.stem[:3] + ".json").read_bytes()).hexdigest()
    released = datetime.fromisoformat(result["releasedAtUtc"])
    at = lambda seconds: None if seconds is None else (released + timedelta(seconds=seconds)).isoformat()
    tasks = sorted(result["tasks"], key=lambda t: (t["startedSeconds"] is None, t["startedSeconds"] or 0))
    rows = []
    for index, t in enumerate(tasks):
        j = jobs[t["name"]]
        before = [o for o in tasks if o["hostId"] == t["hostId"] and o is not t and t["startedSeconds"] is not None
                  and o["startedSeconds"] is not None and o["startedSeconds"] <= t["startedSeconds"]
                  and (o["finishedSeconds"] is None or o["finishedSeconds"] > t["startedSeconds"])]
        rows.append(dict(
            source=LAB_SOURCE, experiment_id=f"{result['batchId']}/{t['name']}", attempt=t["attempt"],
            run_id=result["batchId"], status=t["status"], host_id=t["hostId"], worker_id=t["workerId"],
            worker_count=hosts.get(t["hostId"]), budget=sum(hosts.values()), p=1,
            execution_duration_ms=t["executionDurationMs"], dispatch_s=t["startedSeconds"],
            completion_s=t["finishedSeconds"], dispatched_at_utc=at(t["startedSeconds"]),
            finished_at_utc=at(t["finishedSeconds"]), source_result=str(path.resolve().relative_to(HERE.parents[1])),
            manifest_sha256=digest, pair=int(path.stem[1:3]), task_id=t["name"], algorithm=j["Algorithm"],
            environment=j["Environment"], max_steps=j["MaxSteps"], seed=j["Seed"],
            analysis_json=attempt_history.analysis_json(j["Algorithm"], j["Environment"], j["MaxSteps"], j["Seed"]),
            policy=result["policy"], policy_label=LABEL.get(result["policy"]), arrival_index=j["ArrivalIndex"],
            dispatch_index=index, active_workers_before=len(before),
            active_matrices_before=sum(o["algorithm"] == cluster_model.MATRIX for o in before),
            active_forests_before=sum(o["algorithm"] == "random-forest" for o in before),
            predicted_ms=j["K"], sample_stale="true"))
    return rows


def cmd_record(args):
    import attempt_history
    total = added = 0
    for name in args.study:
        study = Path(name)
        hosts = json.loads((study / "study.json").read_text())["hosts"]
        rows = []
        for path in sorted(study.glob("n*/r[0-9][0-9]-*.json")):
            manifest = json.loads(path.with_name(path.stem[:3] + ".json").read_text())
            rows += dataset_rows(study, path, json.loads(path.read_text()), manifest, hosts)
        total += len(rows)
        print(f"{study}: {len(rows)} task rows", flush=True)
        if not args.dry_run:
            added += attempt_history.record(rows, Path(args.dataset) if args.dataset else None)
    print(f"{total} rows, {added} new" + (" (dry run, nothing written)" if args.dry_run else
                                         f" -> {args.dataset or attempt_history.DATASET}"))


def load_dataset_results(hosts, dataset=None):
    """Lab rows of attempts.csv as fit() input, one result per batch. A row is used when its
    computer has the same number of workers now: the per-host curves depend only on what
    runs on that computer, not on the rest of the cluster."""
    import io
    import attempt_history
    from collections import defaultdict
    csv.field_size_limit(1 << 30)
    runs = defaultdict(list)
    with Path(dataset or attempt_history.DATASET).open(newline="", encoding="utf-8-sig") as stream:
        for row in csv.DictReader(stream):
            if (row["source"] != LAB_SOURCE or row["status"] != "Completed" or row["attempt"] != "1"
                    or str(hosts.get(row["host_id"])) != row["worker_count"]):
                continue
            runs[row["run_id"]].append(dict(name=row["task_id"], algorithm=row["algorithm"], hostId=row["host_id"],
                                            startedSeconds=float(row["dispatch_s"]),
                                            finishedSeconds=float(row["completion_s"]),
                                            kMs=float(row["predicted_ms"])))
    return [dict(tasks=tasks) for _, tasks in sorted(runs.items())]


def cmd_fit(args):
    studies = [Path(s) for s in args.study]
    meta = json.loads((studies[0] / "study.json").read_text())
    results = []
    if args.from_dataset:
        results = load_dataset_results(meta["hosts"], args.dataset)
        print(f"attempts.csv: {len(results)} lab runs on computers with the same worker counts as {studies[0]}")
        studies = []
    for study in studies:
        hosts = json.loads((study / "study.json").read_text())["hosts"]
        if hosts != meta["hosts"]:
            raise SystemExit(f"{study}: computers or worker counts differ from {studies[0]} "
                             f"({hosts} vs {meta['hosts']}); fit them separately.")
        found = load_fit_results(study)
        print(f"{study}: {len(found)} runs")
        results += found
    if not results:
        raise SystemExit("No finished runs in these studies.")
    models = cluster_model.fit(results, meta["hosts"], pool=not args.per_host, k_factors=not args.no_k_factors)
    out = Path(args.out) if args.out else studies[0] / "fitted-models.json"
    out.write_text(json.dumps(models, indent=1))
    for host, m in models.items():
        print(host, {f: [round(v, 2) for v in c] for f, c in m["model"].items()})
    factors = k_factors(models)
    if factors:
        print("retrained K (factor per configuration):", {c: round(v, 3) for c, v in factors.items()})
    print(f"\nFrom {len(results)} runs -> {out}\nUse it with:  lab_study.py run ... --models {out}")


def cmd_report(args):
    for row in summarize(Path(args.study)):
        print(row)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("hosts", "abort", "smoke", "run"):
        p = sub.add_parser(name)
        p.add_argument("--url", required=True, help="http://COORDINATOR-IP:5031")
        if name in ("smoke", "run"):
            p.add_argument("--policies", choices=POLICY_SETS, default="01-22-33-34")
            p.add_argument("--plan-seconds", type=float, default=10.0,
                           help="policies 34 and 35: seconds of local search before each of their batches")
            p.add_argument("--models", help="fitted-models.json or a prior; default: lab_models/ by worker count")
            p.add_argument("--seed", type=int, default=MASTER)
            p.add_argument("--batch-timeout", type=int, default=3 * 3600)
            p.add_argument("--allow-host-change", action="store_true")
            p.add_argument("--check-all", action="store_true", help="replay every policy-33 decision (slow)")
        if name == "run":
            p.add_argument("--sizes", nargs="+", type=int, default=[96])
            p.add_argument("--rounds", type=int, default=6, help="measured rounds per size, after one warm-up")
            p.add_argument("--cooldown", type=int, default=20, help="seconds between runs")
            p.add_argument("--name", help="folder under lab-results/ (reuse it to resume)")
            p.add_argument("--mix", choices=sorted(MIXES), default="A",
                           help="task set: " + "; ".join(f"{k} = {v}" for k, v in MIXES.items()).replace("%", "%%"))
    p = sub.add_parser("fit")
    p.add_argument("--study", required=True, nargs="+", help="one or more study folders with the same computers")
    p.add_argument("--out", help="where to write the models; default: fitted-models.json in the first study")
    p.add_argument("--from-dataset", action="store_true",
                   help="learn from every lab run recorded in attempts.csv (lab_study.py record) instead of "
                        "the study folders; --study then only names the computers and worker counts")
    p.add_argument("--dataset", help="attempts.csv to use; default: benchmarks/data/attempts.csv")
    p.add_argument("--per-host", action="store_true", help="one curve per computer instead of per worker count")
    p.add_argument("--no-k-factors", action="store_true", help="fit only the curves, keep the template K")
    p = sub.add_parser("report")
    p.add_argument("--study", required=True)
    p = sub.add_parser("record", help="add finished lab runs to attempts.csv, the shared training data")
    p.add_argument("--study", required=True, nargs="+")
    p.add_argument("--dataset", help="attempts.csv to write; default: benchmarks/data/attempts.csv")
    p.add_argument("--dry-run", action="store_true", help="build the rows, write nothing")
    args = parser.parse_args()
    globals()[f"cmd_{args.command}"](args)


if __name__ == "__main__":
    sys.exit(main())
