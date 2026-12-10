using System.Text.Json.Serialization;
using Contracts;
using Coordinator.Data;
using Coordinator.Services;
using Microsoft.EntityFrameworkCore;

namespace Coordinator.Scheduling;

// Host: the computer a PinnedPlan task must run on (policy 35); null for every other policy.
public sealed record ClusterTask(string Name, int Arrival, string Algorithm, double KMs, string? Host = null);

public sealed record ClusterHost(string HostId, int Workers, int MatrixSlots,
    [property: JsonIgnore] Dictionary<string, double[]>? Model);

// Pending and Running are the rollout's inputs (Running: per host, [arrival, fraction left]),
// logged so cluster_model.py can replay every decision.
public sealed record ClusterDecision(int Seq, double AtSeconds, string WorkerId, string HostId,
    int Base, int Chosen, double[][] Candidates, int[] Pending, double[][][] Running);

// Runs one measured batch at a time across all registered hosts.
//   FIFO                arrival order
//   MatrixElasticCores  policy 22 per host: matrices up to the host's base slots (balanced
//                       longest-first order), otherwise the longest other task; no CPU gate
//   MixRollout          policy 33: one-step rollout over the 22 rule, simulating every host
//   PinnedPlan          policy 35: lab_study.py plans a host and an order for every task; a
//                       worker takes the first pending task planned for its own host
// Without an active batch the coordinator keeps its normal priority/FIFO order.
public sealed class ClusterScheduler(
    IDbContextFactory<CoordinatorDbContext> dbContextFactory,
    WorkerRegistry workerRegistry,
    ILogger<ClusterScheduler> logger) : IPendingExperimentPolicy
{
    public static readonly string[] Policies = ["FIFO", "MatrixElasticCores", "MixRollout", "PinnedPlan"];

    private readonly Lock _gate = new();
    private Batch? _batch;

    public sealed class Batch
    {
        public required Guid Id { get; init; }
        public required string Policy { get; init; }
        public required ClusterTask[] Tasks { get; init; }
        public required ClusterHost[] Hosts { get; init; }
        public required Dictionary<string, string> HostOfWorker { get; init; }
        public Dictionary<Guid, int> ArrivalOf { get; } = [];
        public DateTimeOffset? ReleasedAtUtc { get; set; }
        public List<ClusterDecision> Decisions { get; } = [];
        internal ClusterRollout Rollout { get; set; } = null!;
        public HashSet<string> IgnoredWorkers { get; } = [];
    }

    public Batch? Current
    {
        get { lock (_gate) return _batch; }
    }

    public static int CoreMatrixSlots(int workers)
    {
        if (workers > 10)
            return workers - (2 + workers / 8);
        return workers == 1 ? 1 : Math.Clamp((7 * workers + 5) / 10, 1, workers - 1);
    }

    // Balanced longest-first matrix order of policy 22 (Admission.MatrixPositions), with the
    // cluster's total base slots as the group size.
    public static Dictionary<int, int> MatrixPositions(IEnumerable<ClusterTask> tasks, int slots)
    {
        var ranked = tasks.Where(t => t.Algorithm == ClusterRollout.Matrix)
            .OrderByDescending(t => t.KMs).ThenBy(t => t.Arrival).ToArray();
        var positions = new Dictionary<int, int>();
        if (ranked.Length == 0) return positions;
        int groups = (ranked.Length + slots - 1) / slots;
        var count = new int[groups];
        var total = new double[groups];
        foreach (var task in ranked)
        {
            int group = Enumerable.Range(0, groups).Where(i => count[i] < slots).MinBy(i => total[i]);
            positions[task.Arrival] = group * slots + count[group];
            count[group]++;
            total[group] += Math.Floor(task.KMs + 0.5);
        }
        return positions;
    }

    // Snapshot the online workers, validate the models and hold dispatch until Release.
    public Batch Prepare(string policy, ClusterTask[] tasks, IReadOnlyDictionary<string, Dictionary<string, double[]>>? models)
    {
        if (!Policies.Contains(policy))
            throw new ArgumentException($"Policy must be one of {string.Join(", ", Policies)}.");
        if (tasks.Length == 0 || !tasks.Select(t => t.Arrival).Order().SequenceEqual(Enumerable.Range(0, tasks.Length)))
            throw new ArgumentException("Tasks need arrival indices 0..N-1.");
        if (tasks.Any(t => !double.IsFinite(t.KMs) || t.KMs <= 0))
            throw new ArgumentException("Every task needs a positive K (milliseconds).");
        var online = workerRegistry.GetOnlineWorkers();
        if (online.Count == 0)
            throw new ArgumentException("No online workers.");
        if (online.FirstOrDefault(w => string.IsNullOrWhiteSpace(w.HostId)) is { } anonymous)
            throw new ArgumentException($"Worker '{anonymous.WorkerId}' has no HostId; start workers with the lab launcher.");
        var hosts = online.GroupBy(w => w.HostId!).OrderBy(g => g.Key, StringComparer.Ordinal).Select(g =>
        {
            Dictionary<string, double[]>? model = null;
            if (policy == "MixRollout")
            {
                if (models is null || !models.TryGetValue(g.Key, out model))
                    throw new ArgumentException($"Policy 33 needs a slowdown model for host '{g.Key}'.");
                foreach (var family in tasks.Select(t => t.Algorithm).Distinct())
                    if (!model.TryGetValue(family, out var curve) || curve.Length != g.Count() + 1 ||
                        curve.Any(v => !double.IsFinite(v) || v <= 0))
                        throw new ArgumentException(
                            $"Host '{g.Key}' has {g.Count()} workers: its model needs {g.Count() + 1} positive values for {family}.");
            }
            return new ClusterHost(g.Key, g.Count(), CoreMatrixSlots(g.Count()), model);
        }).ToArray();
        if (policy == "PinnedPlan")
        {
            var known = hosts.Select(h => h.HostId).ToHashSet(StringComparer.Ordinal);
            if (tasks.FirstOrDefault(t => t.Host is null || !known.Contains(t.Host)) is { } lost)
                throw new ArgumentException(
                    $"PinnedPlan: task '{lost.Name}' is planned for host '{lost.Host}', which has no online workers.");
        }
        else if (tasks.Any(t => t.Host is not null))
            throw new ArgumentException("Only the PinnedPlan policy takes a host per task.");
        var batch = new Batch
        {
            Id = Guid.NewGuid(),
            Policy = policy,
            Tasks = [.. tasks.OrderBy(t => t.Arrival)],
            Hosts = hosts,
            HostOfWorker = online.ToDictionary(w => w.WorkerId, w => w.HostId!)
        };
        var positions = MatrixPositions(batch.Tasks, hosts.Sum(h => h.MatrixSlots));
        batch.Rollout = new ClusterRollout(batch.Tasks, hosts, positions, policy == "MixRollout");
        lock (_gate)
        {
            if (_batch is { } previous && !IsFinished(previous))
                throw new InvalidOperationException($"Batch {previous.Id} is still running.");
            _batch = batch;
        }
        return batch;
    }

    public void Register(Batch batch, Guid experimentId, int arrival)
    {
        lock (_gate) batch.ArrivalOf[experimentId] = arrival;
    }

    public void Release(Batch batch)
    {
        lock (_gate)
        {
            if (batch.ArrivalOf.Count != batch.Tasks.Length)
                throw new InvalidOperationException("Not every task of the batch was created.");
            batch.ReleasedAtUtc = DateTimeOffset.UtcNow;
        }
        logger.LogInformation("Cluster batch {BatchId}: {Count} tasks, policy {Policy}, hosts {Hosts}.",
            batch.Id, batch.Tasks.Length, batch.Policy,
            string.Join(", ", batch.Hosts.Select(h => $"{h.HostId}={h.Workers}w/{h.MatrixSlots}m")));
    }

    public void Abort()
    {
        lock (_gate) _batch = null;
    }

    public bool IsFinished(Batch batch)
    {
        if (batch.ReleasedAtUtc is null) return false;
        var ids = batch.ArrivalOf.Keys.ToArray();
        using var db = dbContextFactory.CreateDbContext();
        return !db.Experiments.AsNoTracking().Any(e => ids.Contains(e.Id) &&
            (e.Status == ExperimentStatus.Pending || e.Status == ExperimentStatus.Running));
    }

    public ExperimentEntity? SelectNext(IEnumerable<ExperimentEntity> pending)
    {
        lock (_gate)
            if (_batch is not null)
                return null; // A batch dispatches only per worker.
        return pending.OrderByDescending(t => t.Priority).ThenBy(t => t.CreatedAtUtc).FirstOrDefault();
    }

    public ExperimentEntity? SelectNext(IEnumerable<ExperimentEntity> pending, WorkerStatusResponse worker)
    {
        lock (_gate)
        {
            var batch = _batch;
            if (batch is null)
                return pending.OrderByDescending(t => t.Priority).ThenBy(t => t.CreatedAtUtc).FirstOrDefault();
            if (batch.ReleasedAtUtc is not DateTimeOffset released)
                return null;
            if (!batch.HostOfWorker.TryGetValue(worker.WorkerId, out var hostId))
            {
                if (batch.IgnoredWorkers.Add(worker.WorkerId))
                    logger.LogWarning("Worker {WorkerId} joined after the batch started and stays idle.", worker.WorkerId);
                return null;
            }
            var candidates = pending.Where(e => batch.ArrivalOf.ContainsKey(e.Id)).ToDictionary(e => batch.ArrivalOf[e.Id]);
            if (candidates.Count == 0)
                return null;
            if (batch.Policy == "FIFO")
                return candidates[candidates.Keys.Min()];
            if (batch.Policy == "PinnedPlan")
            {
                // Arrival order is the planned order; a host with nothing left keeps its workers idle.
                var mine = candidates.Keys.Where(a => batch.Tasks[a].Host == hostId).ToArray();
                return mine.Length == 0 ? null : candidates[mine.Min()];
            }
            int host = Array.FindIndex(batch.Hosts, h => h.HostId == hostId);
            var rollout = batch.Rollout;
            var queue = rollout.NewPending(candidates.Keys);
            var (running, history) = LoadHosts(batch, released);
            if (batch.Policy == "MatrixElasticCores")
                return candidates[rollout.BaseChoice(queue, host, running[host].Count(rollout.IsMatrix))];

            double now = (DateTimeOffset.UtcNow - released).TotalSeconds;
            var remaining = Enumerable.Range(0, batch.Hosts.Length)
                .Select(h => rollout.Remaining(h, history[h], now)).ToArray();
            var decision = rollout.Decide(queue, host, remaining);
            lock (batch.Decisions) batch.Decisions.Add(new ClusterDecision(batch.Decisions.Count, now, worker.WorkerId, hostId,
                decision.Base, decision.Chosen, decision.Candidates, [.. candidates.Keys.Order()],
                [.. remaining.Select(r => r.OrderBy(p => p.Key).Select(p => new double[] { p.Key, p.Value }).ToArray())]));
            return candidates[decision.Chosen];
        }
    }

    // Running tasks and the start/finish history of every host, from the coordinator's own records.
    private (List<int>[] Running, List<(double, int, bool)>[] History) LoadHosts(Batch batch, DateTimeOffset released)
    {
        var running = batch.Hosts.Select(_ => new List<int>()).ToArray();
        var history = batch.Hosts.Select(_ => new List<(double, int, bool)>()).ToArray();
        var hostIndex = batch.Hosts.Select((h, i) => (h.HostId, i)).ToDictionary(p => p.HostId, p => p.i);
        var ids = batch.ArrivalOf.Keys.ToArray();
        using var db = dbContextFactory.CreateDbContext();
        var experiments = db.Experiments.AsNoTracking()
            .Where(e => ids.Contains(e.Id) && e.Status != ExperimentStatus.Pending && e.AssignedWorkerId != null)
            .ToList();
        var startedIds = experiments.Select(e => e.Id).ToArray();
        var starts = db.ExperimentEvents.AsNoTracking()
            .Where(ev => startedIds.Contains(ev.ExperimentId) && ev.Type == ExperimentEventType.Assigned)
            .AsEnumerable()
            .GroupBy(ev => (ev.ExperimentId, ev.Attempt))
            .ToDictionary(g => g.Key, g => g.Max(ev => ev.OccurredAtUtc));
        foreach (var e in experiments)
        {
            if (!batch.HostOfWorker.TryGetValue(e.AssignedWorkerId!, out var hostId) ||
                !starts.TryGetValue((e.Id, e.Attempt), out var startedAt))
                continue;
            int h = hostIndex[hostId];
            int arrival = batch.ArrivalOf[e.Id];
            if (e.Status == ExperimentStatus.Running)
                running[h].Add(arrival);
            else if (e.FinishedAtUtc is { } finished)
                history[h].Add(((finished - released).TotalSeconds, arrival, false));
            else
                continue;
            history[h].Add(((startedAt - released).TotalSeconds, arrival, true));
        }
        return (running, history);
    }
}
