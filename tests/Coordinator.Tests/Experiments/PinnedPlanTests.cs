using Contracts;
using Coordinator.Data;
using Coordinator.Scheduling;
using Coordinator.Services;
using Microsoft.Extensions.Logging.Abstractions;

namespace Coordinator.Tests.Experiments;

public sealed class PinnedPlanTests
{
    private static (ClusterScheduler Scheduler, WorkerRegistry Registry) Create()
    {
        var registry = new WorkerRegistry();
        registry.Register("fast-w01", "fast");
        registry.Register("slow-w01", "slow");
        // The pinned path never reads the database.
        return (new ClusterScheduler(null!, registry, NullLogger<ClusterScheduler>.Instance), registry);
    }

    [Fact]
    public void Worker_TakesOnlyTasksPlannedForItsHost_InPlannedOrder()
    {
        var (scheduler, registry) = Create();
        ClusterTask[] tasks =
        [
            new("big", 0, "numeric-matmul", 100_000, "fast"),
            new("small-a", 1, "random-forest", 1_000, "slow"),
            new("small-b", 2, "random-forest", 1_000, "fast"),
        ];
        var batch = scheduler.Prepare("PinnedPlan", tasks, null);
        var pending = tasks.Select(t => new ExperimentEntity { Id = Guid.NewGuid(), Name = t.Name }).ToList();
        foreach (var (experiment, arrival) in pending.Select((e, i) => (e, i)))
            scheduler.Register(batch, experiment.Id, arrival);
        scheduler.Release(batch);
        var workers = registry.GetOnlineWorkers().ToDictionary(w => w.WorkerId);

        Assert.Equal("small-a", scheduler.SelectNext(pending, workers["slow-w01"])?.Name);
        Assert.Equal("big", scheduler.SelectNext(pending, workers["fast-w01"])?.Name);
        Assert.Equal("small-b", scheduler.SelectNext(pending.Where(e => e.Name != "big"), workers["fast-w01"])?.Name);
        Assert.Null(scheduler.SelectNext(pending.Where(e => e.Name == "big"), workers["slow-w01"]));
    }

    [Fact]
    public void Prepare_RejectsMissingOrUnknownHosts()
    {
        var (scheduler, _) = Create();

        Assert.Throws<ArgumentException>(() =>
            scheduler.Prepare("PinnedPlan", [new("a", 0, "random-forest", 1_000, "gone")], null));
        Assert.Throws<ArgumentException>(() =>
            scheduler.Prepare("PinnedPlan", [new("a", 0, "random-forest", 1_000)], null));
        Assert.Throws<ArgumentException>(() =>
            scheduler.Prepare("FIFO", [new("a", 0, "random-forest", 1_000, "fast")], null));
    }
}
