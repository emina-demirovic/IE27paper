namespace Coordinator.Scheduling;

// Policy 22 (base rule) and policy 33 (one-step rollout over it) for several hosts.
//
// Model: a task of family F on host h progresses at 1 / (K * s_hF(m)) of its work per
// second, where m is the number of matrix tasks running on h. Every host has its own
// worker budget, matrix slots and slowdown curve s_h. With one host this is exactly
// MixRollout.cs / mix_model.py of the single-computer harness.
internal sealed class ClusterRollout
{
    public const string Matrix = "numeric-matmul";
    private const double ImprovementSeconds = 1e-6;

    private readonly ClusterTask[] _tasks;          // by arrival index
    private readonly int[] _family;                 // family index per task
    private readonly string[] _families;
    private readonly int _matrixFamily;             // -1 when the batch has no matrices
    private readonly int[] _position;               // policy-22 matrix order
    private readonly ClusterHost[] _hosts;
    private readonly double[][][]? _curves;         // host -> family -> s(m)
    private readonly IComparer<int>[] _order;       // per family: who goes first

    public ClusterRollout(ClusterTask[] tasks, ClusterHost[] hosts, IReadOnlyDictionary<int, int> positions, bool withModel)
    {
        _tasks = tasks;
        _hosts = hosts;
        _families = tasks.Select(t => t.Algorithm).Distinct().Order(StringComparer.Ordinal).ToArray();
        _matrixFamily = Array.IndexOf(_families, Matrix);
        _family = tasks.Select(t => Array.IndexOf(_families, t.Algorithm)).ToArray();
        _position = tasks.Select(t => positions.TryGetValue(t.Arrival, out int p) ? p : int.MaxValue).ToArray();
        var byPosition = Comparer<int>.Create((a, b) => _position[a] != _position[b]
            ? _position[a].CompareTo(_position[b]) : a.CompareTo(b));
        var longestFirst = Comparer<int>.Create((a, b) => _tasks[a].KMs != _tasks[b].KMs
            ? _tasks[b].KMs.CompareTo(_tasks[a].KMs) : a.CompareTo(b));
        _order = _families.Select((_, f) => f == _matrixFamily ? byPosition : longestFirst).ToArray();
        if (withModel)
        {
            _curves = new double[hosts.Length][][];
            for (int h = 0; h < hosts.Length; h++)
            {
                var model = hosts[h].Model ?? throw new InvalidOperationException(
                    $"Policy 33 needs a slowdown model for host '{hosts[h].HostId}'.");
                _curves[h] = _families.Select(f => model.TryGetValue(f, out var curve)
                    ? curve
                    : throw new InvalidOperationException($"Host '{hosts[h].HostId}' has no model for {f}.")).ToArray();
            }
        }
    }

    public bool IsMatrix(int arrival) => _family[arrival] == _matrixFamily;

    public Pending NewPending(IEnumerable<int> arrivals)
    {
        var sets = _order.Select(c => new SortedSet<int>(c)).ToArray();
        foreach (int a in arrivals)
            sets[_family[a]].Add(a);
        return new Pending(sets);
    }

    // Longest non-matrix head across families: K descending, then arrival.
    private int FirstOther(Pending pending)
    {
        int best = -1;
        for (int f = 0; f < _families.Length; f++)
        {
            if (f == _matrixFamily || pending.Sets[f].Count == 0) continue;
            int head = pending.Sets[f].Min;
            if (best < 0 || _order[f].Compare(head, best) < 0) best = head;
        }
        return best;
    }

    // Policy 22 without its CPU gate: matrices up to the host's base slots, then the longest other task.
    public int BaseChoice(Pending pending, int host, int runningMatrices)
    {
        bool hasMatrix = _matrixFamily >= 0 && pending.Sets[_matrixFamily].Count > 0;
        int other = FirstOther(pending);
        if (hasMatrix && (runningMatrices < _hosts[host].MatrixSlots || other < 0))
            return pending.Sets[_matrixFamily].Min;
        return other;
    }

    public RolloutResult Decide(Pending pending, int host, Dictionary<int, double>[] running)
    {
        int matrices = running[host].Keys.Count(IsMatrix);
        int baseChoice = BaseChoice(pending, host, matrices);
        var candidates = new SortedSet<int> { baseChoice };
        foreach (var set in pending.Sets)
            if (set.Count > 0) candidates.Add(set.Min);
        var predicted = new SortedDictionary<int, double>();
        foreach (int candidate in candidates)
        {
            var rest = pending.Clone();
            rest.Sets[_family[candidate]].Remove(candidate);
            var state = running.Select(r => new Dictionary<int, double>(r)).ToArray();
            state[host][candidate] = 1.0;
            predicted[candidate] = Finish(rest, state);
        }
        int chosen = baseChoice;
        double best = predicted[baseChoice];
        foreach (var (candidate, seconds) in predicted)
            if (seconds < best - ImprovementSeconds)
                (chosen, best) = (candidate, seconds);
        return new RolloutResult(baseChoice, chosen, predicted.Select(p => new[] { p.Key, p.Value }).ToArray());
    }

    // Seconds until the whole batch ends when policy 22 makes every later decision on every host.
    public double Finish(Pending pending, Dictionary<int, double>[] running)
    {
        var curves = _curves ?? throw new InvalidOperationException("No model.");
        double t = 0;
        var matrices = running.Select(r => r.Keys.Count(IsMatrix)).ToArray();
        var cost = new Dictionary<int, double>();
        while (true)
        {
            for (int h = 0; h < _hosts.Length; h++)
                while (running[h].Count < _hosts[h].Workers && pending.Count > 0)
                {
                    int a = BaseChoice(pending, h, matrices[h]);
                    pending.Sets[_family[a]].Remove(a);
                    running[h][a] = 1.0;
                    if (IsMatrix(a)) matrices[h]++;
                }
            double step = double.PositiveInfinity;
            for (int h = 0; h < _hosts.Length; h++)
                foreach (var (a, left) in running[h])
                {
                    double c = _tasks[a].KMs / 1000 * curves[h][_family[a]][matrices[h]];
                    cost[a] = c;
                    step = Math.Min(step, left * c);
                }
            if (double.IsPositiveInfinity(step)) return t;
            t += step;
            for (int h = 0; h < _hosts.Length; h++)
                foreach (int a in running[h].Keys.ToArray())
                {
                    double left = running[h][a] - step / cost[a];
                    if (left <= 1e-9)
                    {
                        running[h].Remove(a);
                        if (IsMatrix(a)) matrices[h]--;
                    }
                    else running[h][a] = left;
                }
        }
    }

    // Fraction of work left for each running task on one host, integrating the model over
    // the host's start/finish history up to `now` (seconds since release).
    public Dictionary<int, double> Remaining(int host, IEnumerable<(double Seconds, int Arrival, bool Start)> history, double now)
    {
        var curves = _curves ?? throw new InvalidOperationException("No model.");
        var done = new Dictionary<int, double>();
        double? prior = null;
        void Advance(double until)
        {
            if (prior is double previous && done.Count > 0 && until > previous)
            {
                int m = done.Keys.Count(IsMatrix);
                foreach (int a in done.Keys.ToArray())
                    done[a] += (until - previous) / (_tasks[a].KMs / 1000 * curves[host][_family[a]][m]);
            }
            prior = until;
        }
        foreach (var (seconds, arrival, start) in history.OrderBy(e => e.Seconds).ThenBy(e => e.Start))
        {
            Advance(seconds);
            if (start) done[arrival] = 0.0;
            else done.Remove(arrival);
        }
        Advance(now);
        return done.ToDictionary(p => p.Key, p => Math.Min(1.0, Math.Max(0.02, 1.0 - p.Value)));
    }

    public sealed class Pending(SortedSet<int>[] sets)
    {
        public SortedSet<int>[] Sets { get; } = sets;
        public int Count => Sets.Sum(s => s.Count);
        public Pending Clone() => new(Sets.Select(s => new SortedSet<int>(s, s.Comparer)).ToArray());
    }
}

internal sealed record RolloutResult(int Base, int Chosen, double[][] Candidates);
