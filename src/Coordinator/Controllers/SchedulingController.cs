using Contracts;
using Coordinator.Commands;
using Coordinator.Data;
using Coordinator.Raft;
using Coordinator.Scheduling;
using Coordinator.Services;
using Microsoft.AspNetCore.Mvc;
using Microsoft.EntityFrameworkCore;
using Microsoft.Extensions.Options;

namespace Coordinator.Controllers;

public sealed class ClusterTaskRequest
{
    public string Name { get; set; } = string.Empty;
    public string Algorithm { get; set; } = string.Empty;
    public string Environment { get; set; } = string.Empty;
    public int Seed { get; set; }
    public int MaxSteps { get; set; }
    public int TimeoutSeconds { get; set; } = 900;
    public double KMs { get; set; }
    // Policy 35 (PinnedPlan) only: the computer this task must run on.
    public string? Host { get; set; }
}

public sealed class ClusterBatchRequest
{
    public string Policy { get; set; } = "FIFO";
    public List<ClusterTaskRequest> Tasks { get; set; } = [];
    public Dictionary<string, Dictionary<string, double[]>>? Models { get; set; }
}

// Measured multi-computer batches: lab_study.py submits one batch per policy run.
[ApiController]
[Route("api/scheduling")]
public sealed class SchedulingController(
    ClusterScheduler scheduler,
    WorkerRegistry workerRegistry,
    CoordinatorCommandProcessor commandProcessor,
    IDbContextFactory<CoordinatorDbContext> dbContextFactory,
    IOptions<RaftOptions> raftOptions) : ControllerBase
{
    [HttpGet("hosts")]
    public ActionResult Hosts() => Ok(workerRegistry.GetOnlineWorkers()
        .GroupBy(w => w.HostId ?? "")
        .OrderBy(g => g.Key, StringComparer.Ordinal)
        .Select(g => new
        {
            hostId = g.Key,
            workers = g.Count(),
            matrixSlots = ClusterScheduler.CoreMatrixSlots(g.Count()),
            workerIds = g.Select(w => w.WorkerId).Order(StringComparer.Ordinal)
        }));

    [HttpPost("batches")]
    public ActionResult Create(ClusterBatchRequest request)
    {
        if (raftOptions.Value.ClientCommandReplicationEnabled)
            return BadRequest("Cluster batches require Raft:ClientCommandReplicationEnabled=false.");
        using (var db = dbContextFactory.CreateDbContext())
        {
            int open = db.Experiments.Count(e => e.Status == ExperimentStatus.Pending || e.Status == ExperimentStatus.Running);
            if (open > 0)
                return Conflict($"{open} experiments are still pending or running. Wait, or abort them first.");
        }
        if (request.Tasks.Any(t => string.IsNullOrWhiteSpace(t.Name) || string.IsNullOrWhiteSpace(t.Algorithm) ||
                                   string.IsNullOrWhiteSpace(t.Environment) || t.MaxSteps <= 0 ||
                                   t.TimeoutSeconds is < 1 or > 86400))
            return BadRequest("Every task needs a name, algorithm, environment, positive MaxSteps and a valid timeout.");
        var tasks = request.Tasks.Select((t, i) => new ClusterTask(t.Name, i, t.Algorithm, t.KMs, t.Host)).ToArray();
        ClusterScheduler.Batch batch;
        try
        {
            batch = scheduler.Prepare(request.Policy, tasks, request.Models);
        }
        catch (ArgumentException exception)
        {
            return BadRequest(exception.Message);
        }
        catch (InvalidOperationException exception)
        {
            return Conflict(exception.Message);
        }
        try
        {
            foreach (var (task, arrival) in request.Tasks.Select((t, i) => (t, i)))
            {
                var command = new CreateExperimentCommand(Guid.NewGuid(), DateTimeOffset.UtcNow, Guid.NewGuid(),
                    Guid.NewGuid(), task.Name, task.Algorithm, task.Environment, task.Seed, task.MaxSteps,
                    Priority: 1, task.TimeoutSeconds, SimulateFailure: false);
                var created = commandProcessor.Apply(command);
                scheduler.Register(batch, created.Value.Id, arrival);
            }
            scheduler.Release(batch);
        }
        catch
        {
            scheduler.Abort();
            throw;
        }
        return Ok(new { batchId = batch.Id, batch.Policy, releasedAtUtc = batch.ReleasedAtUtc, hosts = batch.Hosts });
    }

    [HttpGet("batches/current")]
    public ActionResult Current()
    {
        if (scheduler.Current is not { } batch)
            return NotFound("No cluster batch.");
        var released = batch.ReleasedAtUtc;
        using var db = dbContextFactory.CreateDbContext();
        var ids = batch.ArrivalOf.Keys.ToArray();
        var experiments = db.Experiments.AsNoTracking().Where(e => ids.Contains(e.Id)).ToList();
        var starts = db.ExperimentEvents.AsNoTracking()
            .Where(ev => ids.Contains(ev.ExperimentId) && ev.Type == ExperimentEventType.Assigned)
            .AsEnumerable()
            .GroupBy(ev => (ev.ExperimentId, ev.Attempt))
            .ToDictionary(g => g.Key, g => g.Max(ev => ev.OccurredAtUtc));
        double? Seconds(DateTimeOffset? at) => at is { } t && released is { } r ? (t - r).TotalSeconds : null;
        var rows = experiments.Select(e => new
        {
            arrival = batch.ArrivalOf[e.Id],
            e.Name,
            e.Algorithm,
            kMs = batch.Tasks[batch.ArrivalOf[e.Id]].KMs,
            status = e.Status.ToString(),
            e.Attempt,
            workerId = e.AssignedWorkerId,
            hostId = e.AssignedWorkerId is { } w && batch.HostOfWorker.TryGetValue(w, out var h) ? h : null,
            startedSeconds = Seconds(starts.TryGetValue((e.Id, e.Attempt), out var s) ? s : null),
            finishedSeconds = Seconds(e.FinishedAtUtc),
            e.ExecutionDurationMs,
            e.MetricsJson,
            e.ResultMessage
        }).OrderBy(r => r.arrival).ToList();
        bool finished = released is not null && rows.All(r => r.status is not ("Pending" or "Running"));
        double? makespan = finished && rows.Count > 0 ? rows.Max(r => r.finishedSeconds) : null;
        List<ClusterDecision> decisions;
        lock (batch.Decisions) decisions = [.. batch.Decisions];
        return Ok(new
        {
            batchId = batch.Id,
            batch.Policy,
            releasedAtUtc = released,
            hosts = batch.Hosts,
            finished,
            makespanSeconds = makespan,
            done = rows.Count(r => r.status is not ("Pending" or "Running")),
            total = rows.Count,
            ignoredWorkers = batch.IgnoredWorkers,
            tasks = rows,
            decisions
        });
    }

    // Cancels whatever is left of the current batch and forgets it.
    [HttpPost("batches/current/abort")]
    public ActionResult Abort()
    {
        if (scheduler.Current is not { } batch)
            return NotFound("No cluster batch.");
        scheduler.Abort();
        var ids = batch.ArrivalOf.Keys.ToArray();
        using var db = dbContextFactory.CreateDbContext();
        var open = db.Experiments.AsNoTracking()
            .Where(e => ids.Contains(e.Id) && (e.Status == ExperimentStatus.Pending || e.Status == ExperimentStatus.Running))
            .Select(e => e.Id).ToList();
        foreach (var id in open)
            commandProcessor.Apply(new RequestExperimentCancellationCommand(Guid.NewGuid(), DateTimeOffset.UtcNow, id, Guid.NewGuid()));
        return Ok(new { cancelled = open.Count });
    }
}
