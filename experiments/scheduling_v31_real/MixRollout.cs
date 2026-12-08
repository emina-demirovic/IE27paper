using System.Diagnostics;
using System.Text.Json;
using Microsoft.Data.Sqlite;

namespace SchedulingV2;

// MixRollout (33). A one-step rollout over the policy-22 rule. For every candidate the
// rest of the batch is simulated with the host's fitted slowdown model, letting policy 22
// make all later decisions, and the candidate with the earliest predicted finish starts.
// mix_model.py holds the identical Python implementation used to validate each decision.
internal sealed class MixRollout
{
    private const string Matrix = "numeric-matmul";
    private const double ImprovementSeconds = 1e-6;

    private readonly Dictionary<int, Job> _jobs;
    private readonly Dictionary<int, int> _positions;
    private readonly Dictionary<string, double[]> _model;
    private readonly int _budget;
    private readonly int _slots;

    [ThreadStatic] private static string? _lastDecision;

    public MixRollout(Job[] jobs, int budget, int slots, IEnumerable<(Job Job, int Position)> matrixPositions)
    {
        _jobs = jobs.ToDictionary(j => j.ArrivalIndex);
        _positions = matrixPositions.ToDictionary(p => p.Job.ArrivalIndex, p => p.Position);
        _model = jobs[0].MixSlowdown ?? throw new InvalidDataException("Policy 33 requires MixSlowdown.");
        _budget = budget;
        _slots = slots;
        foreach (var family in jobs.Select(j => j.Algorithm).Distinct())
            if (!_model.TryGetValue(family, out var curve) || curve.Length != budget + 1 ||
                curve.Any(v => !double.IsFinite(v) || v <= 0))
                throw new InvalidDataException($"MixSlowdown needs {budget + 1} positive values for {family}.");
    }

    public void Bind(SqliteConnection connection)
    {
        connection.CreateFunction<string, string, int?>("mix_rollout_next", Choose);
        connection.CreateFunction("mix_rollout_last", () => _lastDecision);
    }

    private bool IsMatrix(int arrival) => _jobs[arrival].Algorithm == Matrix;

    private int? Choose(string pendingJson, string ledgerJson)
    {
        var pending = JsonSerializer.Deserialize<int[]>(pendingJson)!.Order().ToList();
        if (pending.Count == 0) return null;
        var running = Remaining(JsonSerializer.Deserialize<long[][]>(ledgerJson)!);
        int baseChoice = BaseChoice(pending, running);
        var candidates = new SortedSet<int> { baseChoice };
        foreach (var family in pending.Select(a => _jobs[a].Algorithm).Distinct())
            candidates.Add(FirstOf(family, pending));
        var predicted = new SortedDictionary<int, double>();
        foreach (int candidate in candidates)
        {
            var rest = pending.Where(a => a != candidate).ToList();
            var start = new Dictionary<int, double>(running) { [candidate] = 1.0 };
            predicted[candidate] = Finish(rest, start);
        }
        int chosen = baseChoice;
        double best = predicted[baseChoice];
        foreach (var (candidate, seconds) in predicted)
            if (seconds < best - ImprovementSeconds)
                (chosen, best) = (candidate, seconds);
        _lastDecision = JsonSerializer.Serialize(new
        {
            Base = baseChoice,
            Candidates = predicted.Select(p => new object[] { p.Key, p.Value }),
            Chosen = chosen
        });
        return chosen;
    }

    // Fraction of work left per running task, integrating the model along the ledger.
    // Time stops at the last reservation event, so the read and the trigger agree.
    private Dictionary<int, double> Remaining(long[][] ledger)
    {
        var running = new Dictionary<int, double>();
        long? prior = null;
        foreach (var entry in ledger)
        {
            int arrival = (int)entry[0];
            if (prior is long previous && running.Count > 0)
            {
                double dt = (double)(entry[2] - previous) / Stopwatch.Frequency;
                int matrices = running.Keys.Count(IsMatrix);
                foreach (int a in running.Keys.ToArray())
                {
                    var job = _jobs[a];
                    running[a] += dt / (job.K / 1000 * _model[job.Algorithm][matrices]);
                }
            }
            prior = entry[2];
            if (entry[1] > 0) running[arrival] = 0.0;
            else running.Remove(arrival);
        }
        return running.ToDictionary(p => p.Key, p => Math.Min(1.0, Math.Max(0.02, 1.0 - p.Value)));
    }

    private int FirstOf(string family, List<int> pending)
    {
        var members = pending.Where(a => _jobs[a].Algorithm == family);
        return family == Matrix
            ? members.MinBy(a => _positions[a])
            : members.OrderByDescending(a => _jobs[a].K).ThenBy(a => a).First();
    }

    // Policy 22 without its CPU gate.
    private int BaseChoice(List<int> pending, Dictionary<int, double> running)
    {
        int matrices = running.Keys.Count(IsMatrix);
        bool hasMatrix = pending.Any(IsMatrix);
        bool hasOther = pending.Any(a => !IsMatrix(a));
        if (hasMatrix && (matrices < _slots || !hasOther))
            return FirstOf(Matrix, pending);
        return pending.Where(a => !IsMatrix(a)).OrderByDescending(a => _jobs[a].K).ThenBy(a => a).First();
    }

    private double Finish(List<int> pending, Dictionary<int, double> running)
    {
        pending = [.. pending.Order()];
        running = new Dictionary<int, double>(running);
        double t = 0;
        var cost = new Dictionary<int, double>();
        while (pending.Count > 0 || running.Count > 0)
        {
            while (pending.Count > 0 && running.Count < _budget)
            {
                int a = BaseChoice(pending, running);
                pending.Remove(a);
                running[a] = 1.0;
            }
            int matrices = running.Keys.Count(IsMatrix);
            cost.Clear();
            double step = double.PositiveInfinity;
            foreach (var (a, left) in running)
            {
                var job = _jobs[a];
                cost[a] = job.K / 1000 * _model[job.Algorithm][matrices];
                step = Math.Min(step, left * cost[a]);
            }
            t += step;
            foreach (int a in running.Keys.ToArray())
            {
                running[a] -= step / cost[a];
                if (running[a] <= 1e-9) running.Remove(a);
            }
        }
        return t;
    }
}
