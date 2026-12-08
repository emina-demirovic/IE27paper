using Contracts;
using Coordinator.Data;

namespace Coordinator.Services;

public interface IPendingExperimentPolicy
{
    ExperimentEntity? SelectNext(IEnumerable<ExperimentEntity> pending);

    // Host-aware policies override this; the scheduler asks once per idle worker.
    ExperimentEntity? SelectNext(IEnumerable<ExperimentEntity> pending, WorkerStatusResponse worker) =>
        SelectNext(pending);
}
