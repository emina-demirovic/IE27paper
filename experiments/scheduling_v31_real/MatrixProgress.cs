using System.Diagnostics;
using System.Text.Json;
using Microsoft.Data.Sqlite;

namespace SchedulingV2;

// Work is a fraction of a task. Cost is milliseconds for one full task at
// sustained concurrency, excluding the task's own matrix from its load bin.
internal sealed class MatrixProgress(Job[] jobs, int capacity, int? baseSlots = null, bool critical = false, double sampleIntervalMs = 0, bool allGroups = false)
{
    private sealed class Active(int index, double left)
    {
        public int Index { get; } = index;
        public double Left { get; set; } = left;
    }

    private bool Matrix(int i) => jobs[i].Algorithm == "numeric-matmul";
    private double Cost(Active task, int matrices)
    {
        var job = jobs[task.Index];
        int bin = matrices - (Matrix(task.Index) ? 1 : 0);
        return job.DurationByMatrices is { } costs && bin < costs.Length ? costs[bin] : job.K;
    }

    private void Advance(List<Active> active, int matrices, double elapsedMs)
    {
        foreach (var task in active)
            task.Left = Math.Max(0, task.Left - elapsedMs / Cost(task, matrices));
    }

    public void BindGroups(SqliteConnection connection) =>
        connection.CreateFunction<int, string, string, int>("matrix_next_group", ChooseGroup);

    private int ChooseGroup(int first, string pendingJson, string ledgerJson)
    {
        var rows = JsonSerializer.Deserialize<int[][]>(pendingJson)!;
        var groups = rows.ToDictionary(r => r[0], r => r[1]);
        var pending = groups.Keys.OrderByDescending(i => jobs[i].K).ThenBy(i => i).ToArray();
        var alternatives = pending.Where(i => groups[i] > groups[first] && jobs[i].K > jobs[first].K
                && (allGroups || groups[i] == groups[first] + 1))
            .DistinctBy(i => groups[i]).ToArray();
        if (!critical && alternatives.Length == 0) return first;
        using var ledger = JsonDocument.Parse(ledgerJson);
        return Compare(pending, first, alternatives, ledger.RootElement, groups);
    }

    public int Choose(int[] pending, int alternative, JsonElement ledger) =>
        Compare(pending, pending[0], [alternative], ledger, null);

    private int Compare(int[] pending, int baseline, int[] alternatives, JsonElement ledger, Dictionary<int,int>? groups)
    {
        var running = new List<Active>();
        long prior = 0;
        double wait = 0, sampleWait = sampleIntervalMs;
        var observed = new Queue<double>();
        int pendingMatrices = jobs.Count(j => j.Algorithm == "numeric-matmul");
        foreach (var entry in ledger.EnumerateArray())
        {
            long tick = entry[2].GetInt64();
            int index = entry[0].GetInt32();
            int activeMatrices = running.Count(a => Matrix(a.Index));
            double dt = (tick - prior) * 1000.0 / Stopwatch.Frequency;
            bool gated = activeMatrices >= baseSlots || pendingMatrices == 0;
            if (sampleIntervalMs > 0)
            {
                sampleWait = entry[3].GetDouble();
                if (prior != 0 && gated && running.Count < capacity) wait += dt;
            }
            Advance(running, activeMatrices, dt);
            if (entry[1].GetInt32() > 0)
            {
                if (sampleIntervalMs > 0 && gated && prior != 0)
                {
                    observed.Enqueue(wait);
                    if (observed.Count > capacity) observed.Dequeue();
                }
                wait = 0;
                if (Matrix(index)) pendingMatrices--;
                running.Add(new Active(index, 1));
            }
            else
                running.RemoveAt(running.FindIndex(a => a.Index == index));
            prior = tick;
        }

        double K(int i) => Math.Round(jobs[i].K, MidpointRounding.AwayFromZero);
        var matrices = groups == null ? [] : Enumerable.Range(0, jobs.Length).Where(Matrix).ToArray();
        double totalK = matrices.Sum(K);
        double delay = Math.Max(sampleWait, observed.Count == 0 ? 0 : observed.Average());
        int Next(List<int> queue, List<Active> active)
        {
            if (groups == null) return queue[0];
            int slots = baseSlots!.Value;
            var runningMatrices = active.Where(a => Matrix(a.Index)).ToArray();
            int count = runningMatrices.Length;
            int other = queue.FirstOrDefault(i => !Matrix(i), -1);
            if (count >= slots && other >= 0) return other;
            int free = Math.Max(1, slots - count);
            double activeK = runningMatrices.Sum(a => K(a.Index));
            var waiting = queue.Where(Matrix).ToList();
            return waiting.Count == 0 ? other : waiting.MinBy(i => (groups[i],
                Math.Abs((activeK + free * K(i)) * matrices.Length - (count + free) * totalK)));
        }

        double Finish(int first, Dictionary<int,double>? completions = null)
        {
            var active = running.Select(a => new Active(a.Index, a.Left)).ToList();
            var queue = pending.Where(i => i != first).ToList();
            active.Add(new Active(first, 1));
            double time = 0;
            double? ready = null;
            while (active.Count > 0 || queue.Count > 0)
            {
                while (active.Count < capacity && queue.Count > 0)
                {
                    int next = Next(queue, active);
                    if (delay > 0 && (!Matrix(next) || active.Count(a => Matrix(a.Index)) >= baseSlots))
                    {
                        ready ??= time + delay;
                        if (ready > time) break;
                    }
                    queue.Remove(next);
                    active.Add(new Active(next, 1));
                    ready = null;
                }
                int matrices = active.Count(a => Matrix(a.Index));
                double finish = active.Count == 0 ? double.PositiveInfinity : active.Min(a => a.Left * Cost(a, matrices));
                double step = Math.Min(finish, (ready ?? double.PositiveInfinity) - time);
                Advance(active, matrices, step);
                time += step;
                if (completions != null)
                    foreach (var task in active.Where(a => a.Left <= 1e-12))
                        completions[task.Index] = time;
                active.RemoveAll(a => a.Left <= 1e-12);
            }
            return time;
        }
        var completions = critical ? new Dictionary<int,double>() : null;
        double baseFinish = Finish(baseline, completions);
        if (completions != null)
            alternatives = [pending.Where(Matrix).MaxBy(i => completions[i])];
        int best = baseline;
        foreach (int alternative in alternatives)
        {
            if (alternative == baseline) continue;
            double projected = Finish(alternative);
            if (projected + 1e-6 < baseFinish)
            {
                baseFinish = projected;
                best = alternative;
            }
        }
        return best;
    }
}
