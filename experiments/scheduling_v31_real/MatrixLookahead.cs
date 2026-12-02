using System.Diagnostics;
using System.Text.Json;
using Microsoft.Data.Sqlite;

namespace SchedulingV2;

// Forecast each task at dispatch using the number of matrices already running.
// The two alternatives share the same longest-first continuation and free workers.
internal sealed class MatrixLookahead(Job[] jobs, int budget, bool dynamicProgress = false)
{
    private readonly record struct Slot(double Finish, bool Matrix);
    private bool Matrix(int index) => jobs[index].Algorithm == "numeric-matmul";
    private double Cost(int index, int matrices) => jobs[index].DurationByMatrices![matrices];

    public void Bind(SqliteConnection connection) =>
        connection.CreateFunction<string, string, string?>("matrix_next", Choose);

    private string? Choose(string pendingJson, string ledgerJson)
    {
        var pending = JsonSerializer.Deserialize<int[]>(pendingJson)!;
        if (pending.Length == 0) return null;
        Array.Sort(pending, (a, b) => {
            int priority = jobs[b].K.CompareTo(jobs[a].K);
            return priority != 0 ? priority : a.CompareTo(b);
        });

        int first = pending[0];
        int alternative = Array.FindIndex(pending, i => Matrix(i) != Matrix(first));
        if (alternative < 0) return jobs[first].TaskId;
        using var ledger = JsonDocument.Parse(ledgerJson);
        if (dynamicProgress)
            return jobs[new MatrixProgress(jobs, budget).Choose(pending, pending[alternative], ledger.RootElement)].TaskId;

        long now = 0;
        var running = new Dictionary<int, (long Start, double Cost)>();
        foreach (var entry in ledger.RootElement.EnumerateArray())
        {
            int index = entry[0].GetInt32();
            now = entry[2].GetInt64();
            if (entry[1].GetInt32() > 0)
                running.Add(index, (now, Cost(index, running.Keys.Count(Matrix))));
            else
                running.Remove(index);
        }
        if (running.Count >= budget) return null;

        var slots = running.Select(r => new Slot(Math.Max(1,
            r.Value.Cost - (now - r.Value.Start) * 1000.0 / Stopwatch.Frequency), Matrix(r.Key))).ToArray();
        double Finish(int candidate)
        {
            var active = slots.ToList();
            double time = 0;
            foreach (int index in pending.Where(i => i != candidate).Prepend(candidate))
            {
                // Force the first choice, then follow the same K ordering exactly once.
                if (active.Count == budget)
                {
                    time = active.Min(s => s.Finish);
                    active.RemoveAll(s => s.Finish <= time);
                }
                active.Add(new Slot(time + Cost(index, active.Count(s => s.Matrix)), Matrix(index)));
            }
            return active.Max(s => s.Finish);
        }
        int other = pending[alternative];
        return jobs[Finish(other) + 0.000001 < Finish(first) ? other : first].TaskId;
    }
}
