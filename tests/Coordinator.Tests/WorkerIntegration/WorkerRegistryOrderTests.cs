using Coordinator.Services;

namespace Coordinator.Tests.WorkerIntegration;

public sealed class WorkerRegistryOrderTests
{
    // Policy 34 (lab_study.py) and the policy-33 rollout assume the coordinator visits workers in
    // ordinal WorkerId order, the same as Python's sorted(). A culture-aware order puts
    // "Danilos-..." before "DESKTOP-..." and sends the planned order to the wrong computers.
    [Fact]
    public void OnlineWorkers_AreOrderedOrdinally()
    {
        var registry = new WorkerRegistry();
        foreach (var id in new[] { "Danilos-MacBook-Air-w01", "DESKTOP-4DR19JU-w02", "DESKTOP-4DR19JU-w01", "desktop-x-w01" })
            registry.Register(id, id[..^4]);

        var expected = new[] { "DESKTOP-4DR19JU-w01", "DESKTOP-4DR19JU-w02", "Danilos-MacBook-Air-w01", "desktop-x-w01" };

        Assert.Equal(expected, registry.GetOnlineWorkers().Select(w => w.WorkerId));
        Assert.Equal(expected, registry.GetAll().Select(w => w.WorkerId));
        Assert.Equal(expected[0], registry.GetFirstOnline()?.WorkerId);
    }
}
