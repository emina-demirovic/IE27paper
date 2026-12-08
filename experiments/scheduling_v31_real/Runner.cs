using System.Net.Http.Json;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text.Json;
using Contracts;
using Coordinator.Data;
using Coordinator.Services;
using Microsoft.EntityFrameworkCore;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.DependencyInjection;
using Scheduling;
using Worker.Execution;

namespace SchedulingV2;

internal static class Runner
{
    [DllImport("libSystem.B.dylib", SetLastError = true)]
    private static extern int sysctlbyname(string name, out int value, ref nuint length, IntPtr newValue, nuint newLength);

    private static int PhysicalCoreCount()
    {
        if (OperatingSystem.IsWindows())
            return WindowsCounters.PhysicalCores();
        nuint length = sizeof(int);
        if (sysctlbyname("hw.physicalcpu", out int cores, ref length, IntPtr.Zero, 0) != 0 || cores < 1)
            throw new InvalidOperationException("Cannot read the active physical core count (hw.physicalcpu).");
        return cores;
    }

    public static async Task Main(string[] args)
    {
        if (args is ["--physical-cores"])
        {
            Console.WriteLine(PhysicalCoreCount());
            return;
        }
        if (args is ["--check-host"])
        {
            var first = CpuSampler.ReadHostTicks();
            await Task.Delay(150);
            var last = CpuSampler.ReadHostTicks();
            var ram = HostMemorySampler.ReadBytes();
            if (last.Total <= first.Total || last.Busy < first.Busy || ram.Total == 0 || ram.Available > ram.Total)
                throw new InvalidDataException("Invalid host counters.");
            Console.WriteLine($"{PhysicalCoreCount()} physical cores, CPU {100 * (last.Busy - first.Busy) / (last.Total - first.Total):F1}%, RAM {100.0 * (ram.Total - ram.Available) / ram.Total:F1}% used");
            return;
        }
        var (manifest, policy, output, python) = (args[0], args[1], args[2], args[3]);
        int budget = int.Parse(args[4]);
        bool matchedFifo = policy == "FIFO" && args[^1] == "--physical-core-workers";
        if (matchedFifo) args = args[..^1];
        bool usePhysicalCores = matchedFifo || policy is "MixRollout" or "MixThroughput" or "MatrixElasticCores" or "BalancedMix" or "MatrixAllGroups" or "MatrixNextGroup" or "MatrixCriticalFinish" or "MatrixGateForecast";
        int workersToStart = usePhysicalCores ? PhysicalCoreCount() : LocalBatch.WorkerCount;
        if (usePhysicalCores && budget != workersToStart)
            throw new InvalidDataException($"Expected a single-thread worker budget of {workersToStart} physical cores.");
        bool plainFifo = policy == "FIFO" && args.Length == 7 && args[6] == "--no-cpu-sampling";
        bool noWaitAt99 = policy == "CpuBandsBlock20Matrix" && args.Length == 7 && args[6] == "--no-wait-99";
        int? matrixCap = args.Length > 6 && !plainFifo && !noWaitAt99 ? int.Parse(args[6]) : null;
        bool hostBands = Admission.BandBlockSize(policy).HasValue;
        bool usesLookahead = policy is "MatrixLookahead" or "MatrixProgress";
        int? baseSlots = Admission.MatrixBaseSlots(policy, budget);
        int? requiredCap = policy is "MatrixElastic7" or "MatrixEarly8" or "MatrixElasticCores" or "BalancedMix" or "MatrixAllGroups" or "MatrixNextGroup" or "MatrixCriticalFinish" or "MatrixGateForecast" ? null : baseSlots;
        bool matrixPairs = baseSlots.HasValue;
        byte[] bytes = File.ReadAllBytes(manifest);
        var jobs = JsonSerializer.Deserialize<Job[]>(bytes)!;
        if ((!matrixPairs && !hostBands && !usesLookahead && policy is not ("MixRollout" or "MixThroughput" or "FIFOSoft7" or "FIFO" or "LPT" or "LPT-KP" or "V31" or "FamilyFIFO" or "FamilyFIFOLastLong")) || budget < 1 || matrixCap is <= 0 || (matrixPairs && matrixCap != requiredCap) || (matrixCap.HasValue && !matrixPairs && policy != "V31") || jobs.Length == 0 ||
            jobs.Any(j => j.P != 1 || !double.IsFinite(j.K) || j.K <= 0) ||
            ((usesLookahead || (policy is "MatrixAllGroups" or "MatrixNextGroup")) && jobs.Any(j => j.DurationByMatrices is not { } costs ||
                ((policy is "MatrixAllGroups" or "MatrixNextGroup") ? costs.Length == 0 : costs.Length != budget) || costs.Any(c => !double.IsFinite(c) || c <= 0))) ||
            ((policy is "MatrixCriticalFinish" or "MatrixGateForecast") && jobs.Any(j => j.DurationByMatrices?.Any(c => !double.IsFinite(c) || c <= 0) == true)) ||
            (hostBands && jobs.Any(j => j.Group is not ("short" or "medium" or "long"))) ||
            !jobs.Select(j => j.ArrivalIndex).SequenceEqual(Enumerable.Range(0, jobs.Length)))
            throw new InvalidDataException("Invalid policy, budget or manifest.");
        var clock = new CompletionClock(jobs.Length);
        using var memory = Environment.GetEnvironmentVariable("IE27_SAMPLE_RAM") == "1" ? new HostMemorySampler(clock) : null;
        int logicalCpus = int.Parse(args[5]);
        var options = hostBands || matrixPairs
            ? new CpuOptions(0.05, matrixPairs ? 1 : 4, 0.25, 2, "quiet", 10, 0, "", logicalCpus, HostOnly: true)
            : new CpuOptions(1, 3, 3, 2, "quiet", 10, 0, "", logicalCpus);
        bool sampleCpu = !plainFifo && !usesLookahead && policy is not ("MixRollout" or "MixThroughput" or "LPT" or "LPT-KP" or "FIFOSoft7");
        if (OperatingSystem.IsWindows() && sampleCpu && !options.HostOnly)
            throw new PlatformNotSupportedException("This policy requires the macOS process-tree CPU sampler.");
        using var cpu = !sampleCpu ? null : new CpuExperiment(options, new CpuPolicy(options, budget, policy == "V31",
            options.LogicalCpus), clock, hostBands: hostBands || matrixPairs);
        var lookahead = usesLookahead ? new MatrixLookahead(jobs, budget, policy == "MatrixProgress") : null;
        var groupLookahead = policy is "MatrixAllGroups" or "MatrixNextGroup" or "MatrixCriticalFinish" or "MatrixGateForecast"
            ? new MatrixProgress(jobs, budget, baseSlots, policy is "MatrixCriticalFinish" or "MatrixGateForecast", policy == "MatrixGateForecast" ? options.Interval * 1000 : 0, allGroups: policy == "MatrixAllGroups") : null;
        var admission = new Admission(jobs, budget, policy, clock, cpu, matrixCap, noWaitAt99);
        var config = new ConfigurationBuilder().AddInMemoryCollection(new Dictionary<string,string?> {
            ["Worker:Executor:PythonCommand"] = python,
            ["Worker:Executor:ScriptPath"] = Path.GetFullPath("../../src/Worker/Scripts/run_experiment.py")
        }).Build();
        var requests = jobs.Select(j => new CreateExperimentRequest {
            Name=j.TaskId, Algorithm=j.Algorithm, Environment=j.Environment, Seed=j.Seed,
            MaxSteps=j.MaxSteps, Priority=1, TimeoutSeconds=480
        }).ToArray();
        await LocalBatch.RunAsync(requests, new PythonProcessExperimentExecutor(config), admission, clock, true,
            TimeSpan.FromSeconds(int.Parse(Environment.GetEnvironmentVariable("IE27_BATCH_SECONDS") ?? "1800")), async (client, services, workers) => {
                var batch = (await client.GetFromJsonAsync<ExperimentResponse[]>("/api/experiments"))!;
                if (batch.Any(t => t.Status != ExperimentStatus.Completed || t.Attempt != 1 ||
                    t.ExecutionDurationMs is null or <= 0 || string.IsNullOrEmpty(t.MetricsJson)))
                    throw new InvalidDataException("Missing successful first-attempt timings or metrics.");
                var rows = batch.Select(t => new { t.Name, t.ExecutionDurationMs, completion = clock.Completion(t.Id),
                    metrics = JsonSerializer.Deserialize<JsonElement>(t.MetricsJson!) });
                var events = admission.Events();
                var data = new { runId=System.Environment.GetEnvironmentVariable("IE27_RUN_ID"), policy, budget, matrixCap, matrixBaseSlots=baseSlots, manifestHash=Convert.ToHexStringLower(SHA256.HashData(bytes)),
                    startTicks=clock.StartTicks, ticksPerSecond=System.Diagnostics.Stopwatch.Frequency, gateSampleWaitMs=admission.GateWaitSamples(), mixRollout=admission.RolloutDecisions(),
                    noWaitAt99, bandGatePercent=matrixPairs ? 100.0 : hostBands && !noWaitAt99 ? (double?)admission.BandGatePercent : null, matrixPriorityBonusMs=admission.MatrixPriorityBonusMs, workers, rows, events, hostRam=memory?.Samples, cpu=cpu?.Report(services) };
                File.WriteAllText(output, JsonSerializer.Serialize(data));
                return true;
            }, CancellationToken.None, services =>
            {
                // All workers share the local runner process. Allow for delayed
                // heartbeats under load before reassigning an in-flight job.
                if (OperatingSystem.IsWindows())
                    services.AddSingleton(new WorkerRegistry(TimeSpan.FromMinutes(1)));
                services.ConfigureDbContext<CoordinatorDbContext>(
                    db => db.AddInterceptors(new ClockInterceptor(cpu, lookahead, groupLookahead, admission.Rollout)));
            }, admission.Prepare, cpu == null ? null : cpu.Sampler.Warmup,
            released: () => memory?.Start(),
            finished: () => { memory?.Stop(); cpu?.Sampler.Stop(); },
            databasePath: System.Environment.GetEnvironmentVariable("IE27_ATTEMPT_DB"), workerCount: workersToStart);
    }
}
