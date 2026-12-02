using System.Data.Common;
using System.Diagnostics;
using Coordinator.Data;
using Coordinator.Services;
using Microsoft.Data.Sqlite;
using Microsoft.EntityFrameworkCore;
using Microsoft.EntityFrameworkCore.Diagnostics;
using Microsoft.Extensions.DependencyInjection;
using Scheduling;

namespace SchedulingV2;

internal record Job(string TaskId, int ArrivalIndex, string Algorithm, string Environment, int MaxSteps, int Seed, int P, double K, string? Group = null, double[]? DurationByMatrices = null);
internal record Reservation(string Task, string Worker, int Attempt, long Ticks, int Delta, string Utc);

internal sealed class ClockInterceptor(CpuExperiment? cpu = null, MatrixLookahead? lookahead = null, MatrixProgress? groupLookahead = null) : DbConnectionInterceptor
{
    private void Install(DbConnection connection)
    {
        ((SqliteConnection)connection).CreateFunction("v2_ticks", Stopwatch.GetTimestamp);
        cpu?.Bind((SqliteConnection)connection);
        lookahead?.Bind((SqliteConnection)connection);
        groupLookahead?.BindGroups((SqliteConnection)connection);
    }

    public override void ConnectionOpened(DbConnection connection, ConnectionEndEventData eventData) =>
        Install(connection);

    public override Task ConnectionOpenedAsync(DbConnection connection, ConnectionEndEventData eventData,
        CancellationToken cancellationToken = default)
    {
        Install(connection);
        return Task.CompletedTask;
    }
}

internal sealed class Admission(Job[] jobs, int budget, string policy, CompletionClock clock, CpuExperiment? cpu = null, int? matrixCap = null, bool noWaitAt99 = false)
    : IPendingExperimentPolicy
{
    public static int? MatrixBaseSlots(string name, int workers) => name switch
    {
        "MatrixPairs4" => 4,
        "MatrixBalance6" => 6,
        "MatrixElastic7" => 7,
        "MatrixEarly8" => 8,
        "MatrixElasticCores" or "MatrixAllGroups" or "MatrixNextGroup" or "MatrixCriticalFinish" or "MatrixGateForecast" => CoreMatrixSlots(workers),
        _ => null
    };

    private static int CoreMatrixSlots(int workers)
    {
        if (workers > 10)
        {
            int otherSlots = 2 + workers / 8;
            return workers - otherSlots;
        }
        return workers == 1 ? 1 : Math.Clamp((7 * workers + 5) / 10, 1, workers - 1);
    }

    private IEnumerable<(Job Job, int Position)> MatrixPositions(Job[] ranked, int slots)
    {
        if (policy == "MatrixPairs4")
        {
            for (int pos = 0; pos < ranked.Length; pos++)
            {
                int index = pos % 2 == 0 ? pos / 2 : ranked.Length - 1 - pos / 2;
                yield return (ranked[index], pos);
            }
            yield break;
        }

        int groups = (ranked.Length + slots - 1) / slots;
        var count = new int[groups];
        var totalMs = new double[groups];
        foreach (var job in ranked)
        {
            int group = Enumerable.Range(0, groups).Where(i => count[i] < slots)
                .MinBy(i => totalMs[i]);
            yield return (job, group * slots + count[group]);
            count[group]++;
            totalMs[group] += Math.Round(job.K, MidpointRounding.AwayFromZero);
        }
    }

    public static int? BandBlockSize(string name) => name switch
    {
        "CpuBands" => 0, // All pending tasks share a block.
        "CpuBandsBlock10" => 10,
        "CpuBandsBlock20Matrix" or "CpuBandsBlock20MatrixWait999" => 20,
        "CpuBandsBlock30Matrix" => 30,
        "CpuBandsBlock60Matrix" => 60,
        _ => null
    };

    public int MatrixPriorityBonusMs => BandBlockSize(policy) is >= 20 ? 3000 : 0;
    public double BandGatePercent => policy == "CpuBandsBlock20MatrixWait999" ? 99.9 : 99.0;

    private IDbContextFactory<CoordinatorDbContext> _factory = null!;

    public void Prepare(IServiceProvider services)
    {
        _factory = services.GetRequiredService<IDbContextFactory<CoordinatorDbContext>>();
        using var db = _factory.CreateDbContext();
        using var tx = db.Database.BeginTransaction();
        db.Database.ExecuteSqlRaw(File.ReadAllText(Path.Combine(AppContext.BaseDirectory, "admission.sql")));
        int constrained = policy == "LPT" ? 0 : 1;
        db.Database.ExecuteSql($"INSERT INTO v2_config VALUES ({budget},{constrained},{matrixCap})");
        foreach (var j in jobs)
        {
            bool longMatrix = j.Algorithm == "numeric-matmul" &&
                (j.Environment, j.MaxSteps) is ("matrix-1536", 945) or ("matrix-1600", 900);
            double priorityK = policy == "FIFO" ? 0 : j.K;
            if (longMatrix) priorityK += MatrixPriorityBonusMs;
            db.Database.ExecuteSql($"INSERT INTO v2_tasks VALUES ({j.TaskId},{j.ArrivalIndex},{priorityK},{j.P})");
        }
        if (policy == "FIFOSoft7")
        {
            db.Database.ExecuteSqlRaw("""
                DROP VIEW v2_next;
                CREATE VIEW v2_next AS
                SELECT e.Id, t.name FROM Experiments e JOIN v2_tasks t ON t.name=e.Name
                CROSS JOIN v2_load l CROSS JOIN v2_capacity cfg
                WHERE e.Status=0 AND t.p <= cfg.budget-l.reserved
                ORDER BY CASE WHEN e.Algorithm='numeric-matmul' AND
                    (SELECT COUNT(*) FROM Experiments WHERE Status=1 AND Algorithm='numeric-matmul') >= 7
                    THEN 1 ELSE 0 END, t.arrival
                LIMIT 1;
                """);
        }
        if (policy is "MatrixLookahead" or "MatrixProgress")
        {
            db.Database.ExecuteSqlRaw("""
                DROP VIEW v2_next;
                CREATE VIEW v2_next AS
                SELECT Id, Name FROM v2_eligible WHERE Name = (SELECT CASE
                    WHEN (SELECT reserved FROM v2_load) < (SELECT budget FROM v2_config)
                    THEN matrix_next(
                    (SELECT json_group_array(t.arrival) FROM v2_eligible e JOIN v2_tasks t ON e.Name=t.name),
                    (SELECT json_group_array(json_array(arrival,delta,ticks)) FROM
                        (SELECT t.arrival, v.delta, v.ticks FROM v2_events v
                         JOIN v2_tasks t ON v.task=t.name ORDER BY v.seq))) END);
                """);
        }
        cpu?.Prepare(db);
        if (MatrixBaseSlots(policy, budget) is int slots)
        {
            db.Database.ExecuteSqlRaw(File.ReadAllText(Path.Combine(AppContext.BaseDirectory, "matrix_pairs4.sql")));
            var matrices = jobs.Where(j => j.Algorithm == "numeric-matmul")
                .OrderByDescending(j => j.K).ThenBy(j => j.ArrivalIndex).ToArray();
            foreach (var (job, position) in MatrixPositions(matrices, slots))
                db.Database.ExecuteSql($"INSERT INTO matrix_order VALUES ({job.TaskId},{position})");
            if (policy is "MatrixBalance6" or "MatrixElastic7" or "MatrixEarly8" or "MatrixElasticCores" or "MatrixAllGroups" or "MatrixNextGroup" or "MatrixCriticalFinish" or "MatrixGateForecast")
            {
                db.Database.ExecuteSqlRaw("CREATE TABLE matrix_settings(base_slots INTEGER NOT NULL)");
                db.Database.ExecuteSql($"INSERT INTO matrix_settings VALUES ({slots})");
                db.Database.ExecuteSqlRaw(File.ReadAllText(Path.Combine(AppContext.BaseDirectory, "matrix_balance6.sql")));
                if (policy is "MatrixAllGroups" or "MatrixNextGroup" or "MatrixCriticalFinish" or "MatrixGateForecast")
                {
                    string sampleWait = "0";
                    if (policy == "MatrixGateForecast")
                    {
                        db.Database.ExecuteSqlRaw("""
                            CREATE TABLE gate_wait_samples(seq INTEGER PRIMARY KEY, ms REAL NOT NULL);
                            CREATE TRIGGER record_gate_wait AFTER INSERT ON v2_events BEGIN
                                INSERT INTO gate_wait_samples VALUES(NEW.seq,gate_sample_wait_ms());
                            END;
                            """);
                        sampleWait = "(SELECT ms FROM gate_wait_samples WHERE seq=v.seq)";
                    }
                    string sql = $"""
                        DROP VIEW v2_next;
                        CREATE VIEW v2_next AS
                        WITH choice AS MATERIALIZED (
                            SELECT CASE WHEN m.name IS NULL THEN t.arrival ELSE matrix_next_group(t.arrival,
                                (SELECT json_group_array(json_array(p.arrival, COALESCE(o.position/s.base_slots,-1)))
                                 FROM Experiments e JOIN v2_tasks p ON p.name=e.Name
                                 LEFT JOIN matrix_order o ON o.name=p.name CROSS JOIN matrix_settings s WHERE e.Status=0),
                                (SELECT json_group_array(json_array(arrival,delta,ticks,ms)) FROM
                                    (SELECT t.arrival,v.delta,v.ticks,{sampleWait} AS ms FROM v2_events v JOIN v2_tasks t ON t.name=v.task ORDER BY v.seq)))
                                END AS arrival
                            FROM matrix_balanced_next b JOIN v2_tasks t ON t.name=b.name LEFT JOIN matrix_order m ON m.name=b.name)
                        SELECT e.Id,t.name FROM choice c JOIN v2_tasks t ON t.arrival=c.arrival JOIN Experiments e ON e.Name=t.name;
                        """;
                    db.Database.ExecuteSqlRaw(sql);
                }
                if (policy == "MatrixEarly8")
                {
                    // Give the longest eighth of the matrix queue an early, spaced start.
                    int earlyCount = (matrices.Length + 7) / 8;
                    for (int rank = 0; rank < earlyCount; rank++)
                        db.Database.ExecuteSql($"INSERT INTO matrix_leaders VALUES ({matrices[rank].TaskId},{rank})");
                }
            }
        }
        if (BandBlockSize(policy) is int blockSize)
        {
            db.Database.ExecuteSqlRaw(File.ReadAllText(Path.Combine(AppContext.BaseDirectory, "cpu_bands.sql")));
            db.Database.ExecuteSql($"INSERT INTO band_settings VALUES ({noWaitAt99},{BandGatePercent})");
            foreach (var job in jobs)
            {
                int fifoBlock = blockSize == 0 ? 0 : job.ArrivalIndex / blockSize;
                db.Database.ExecuteSql($"INSERT INTO band_tasks VALUES ({job.TaskId},{job.Group},{fifoBlock})");
            }
        }
        if (policy is "FamilyFIFO" or "FamilyFIFOLastLong")
        {
            db.Database.ExecuteSqlRaw(File.ReadAllText(Path.Combine(AppContext.BaseDirectory, "family_fifo.sql")));
            db.Database.ExecuteSql($"INSERT INTO family_settings VALUES ({policy == "FamilyFIFOLastLong"})");
            var longConfigs = jobs.Where(j => j.Algorithm == "numeric-matmul")
                .OrderByDescending(j => j.K).ThenBy(j => j.ArrivalIndex)
                .Select(j => (j.Environment, j.MaxSteps)).Distinct().Take(2).ToHashSet();
            foreach (var job in jobs)
            {
                var isLong = job.Algorithm == "numeric-matmul" && longConfigs.Contains((job.Environment, job.MaxSteps));
                db.Database.ExecuteSql($"INSERT INTO family_tasks VALUES ({job.TaskId},{job.ArrivalIndex},{job.Algorithm},{isLong})");
            }
        }
        tx.Commit();
    }

    public ExperimentEntity? SelectNext(IEnumerable<ExperimentEntity> pending)
    {
        if (!clock.Released)
            return null;
        using var db = _factory.CreateDbContext();
        var name = cpu != null ? cpu.Select(db) : db.Database
            .SqlQueryRaw<string>("SELECT name AS Value FROM v2_next").AsEnumerable().SingleOrDefault();
        return name == null ? null : pending.FirstOrDefault(e => e.Name == name);
    }

    public List<Reservation> Events()
    {
        using var db = _factory.CreateDbContext();
        return db.Database.SqlQueryRaw<Reservation>(
            "SELECT task AS Task, worker AS Worker, attempt AS Attempt, ticks AS Ticks, delta AS Delta, utc AS Utc FROM v2_events ORDER BY seq")
            .ToList();
    }

    public List<double>? GateWaitSamples()
    {
        if (policy != "MatrixGateForecast") return null;
        using var db = _factory.CreateDbContext();
        return db.Database.SqlQueryRaw<double>("SELECT ms AS Value FROM gate_wait_samples ORDER BY seq").ToList();
    }
}
