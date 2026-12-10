using Coordinator.ResourceMonitoring;
using Coordinator.ExperimentDataset;
using Coordinator.Services;
using Coordinator.Commands;
using Coordinator.Data;
using Coordinator.Raft;
using Microsoft.Extensions.Options;
using Microsoft.EntityFrameworkCore;
using Microsoft.Extensions.DependencyInjection.Extensions;

var builder = WebApplication.CreateBuilder(args);

var configuredDatabasePath =
    builder.Configuration[
        "Coordinator:DatabasePath"];

var databasePath =
    string.IsNullOrWhiteSpace(
        configuredDatabasePath)
        ? Path.Combine(
            builder.Environment.ContentRootPath,
            "Data",
            "coordinator.db")
        : Path.GetFullPath(
            configuredDatabasePath,
            builder.Environment.ContentRootPath);

builder.Services.AddDbContextFactory<CoordinatorDbContext>(
    options => options.UseSqlite(
        $"Data Source={databasePath}",
        sqliteOptions => sqliteOptions.MigrationsAssembly(
            typeof(CoordinatorDbContext).Assembly.FullName)));

Directory.CreateDirectory(
    Path.GetDirectoryName(databasePath)!);
        
// Add services to the container.

builder.Services.AddControllers();

// RAFT configuration and services
builder.Services.AddSingleton<
    IValidateOptions<RaftOptions>,
    RaftOptionsValidator>();

builder.Services.AddOptions<RaftOptions>()
    .Bind(
        builder.Configuration.GetSection(
            RaftOptions.SectionName))
    .ValidateOnStart();

builder.Services.AddSingleton<
    IRaftPersistentStateStore,
    SqliteRaftPersistentStateStore>();

builder.Services.AddSingleton<
    IRaftLogStore,
    SqliteRaftLogStore>();

builder.Services.AddSingleton<CoordinatorCommandSerializer>();

builder.Services.AddSingleton<RaftLogManager>();

builder.Services.AddSingleton<RaftReplicationTracker>();

builder.Services.AddSingleton<
    IRaftCommitStateStore,
    SqliteRaftCommitStateStore>();

builder.Services.AddSingleton<RaftCommitManager>();

builder.Services.AddSingleton<RaftStateMachineApplier>();

builder.Services.AddSingleton<IRaftStateMachineApplier>(
    provider =>
        provider.GetRequiredService<
            RaftStateMachineApplier>());

builder.Services.AddSingleton<
    RaftCommandSubmitter>();

builder.Services.AddHostedService<RaftStateMachineBackgroundService>();

builder.Services.AddSingleton<RaftNodeState>();

builder.Services.AddHttpClient(
    "RaftPeer",
    client =>
    {
        client.Timeout =
            TimeSpan.FromSeconds(2);
    });

builder.Services.AddSingleton<
    IRaftPeerClient,
    HttpRaftPeerClient>();

builder.Services.AddSingleton<
    RaftHeartbeatSender>();

builder.Services.AddHostedService<
    RaftHeartbeatBackgroundService>();

builder.Services.AddHostedService<
    RaftElectionBackgroundService>();

builder.Services.AddSingleton<
    RaftElectionService>();

// Lab runs under full CPU load can delay heartbeats; Coordinator:WorkerOnlineTimeout widens the window.
builder.Services.AddSingleton(_ => new WorkerRegistry(
    builder.Configuration.GetValue<TimeSpan?>("Coordinator:WorkerOnlineTimeout") ?? TimeSpan.FromSeconds(15)));
builder.Services.AddSingleton<HostResourceRegistry>();
// Cluster batches (policies FIFO, 22 and 33 across hosts). Test hosts may register
// their own IPendingExperimentPolicy, which then takes precedence.
builder.Services.AddSingleton<Coordinator.Scheduling.ClusterScheduler>();
builder.Services.TryAddSingleton<IPendingExperimentPolicy>(
    provider => provider.GetRequiredService<Coordinator.Scheduling.ClusterScheduler>());
builder.Services.AddSingleton<ExperimentRegistry>();
builder.Services.AddSingleton<CoordinatorCommandProcessor>();

var datasetConfigured = !string.IsNullOrWhiteSpace(builder.Configuration["Coordinator:ExperimentCsvPath"]);
var datasetEnabled = datasetConfigured &&
    !builder.Configuration.GetValue<bool>("Raft:ClientCommandReplicationEnabled");
if (datasetEnabled)
{
    builder.Services.AddSingleton<ExperimentCsvDataset>();
    builder.Services.AddHostedService(services => services.GetRequiredService<ExperimentCsvDataset>());
}

builder.Services.AddSingleton<ExperimentSchedulerService>();

builder.Services.AddHostedService(
    provider =>
        provider.GetRequiredService<
            ExperimentSchedulerService>());

builder.Services.AddSingleton<ExperimentStartupRecoveryService>();

builder.Services.AddHostedService(
    provider =>
        provider.GetRequiredService<
            ExperimentStartupRecoveryService>());

builder.Services.AddSingleton<ExperimentRecoveryService>();

builder.Services.AddHostedService(
    provider =>
        provider.GetRequiredService<
            ExperimentRecoveryService>());

builder.Services.AddOpenApi();

var app = builder.Build();
if (datasetConfigured && !datasetEnabled)
{
    app.Logger.LogWarning("Experiment CSV is available when Raft client command replication is disabled.");
}
        
using (var scope = app.Services.CreateScope())
{
    var dbContextFactory = scope.ServiceProvider
        .GetRequiredService<
            IDbContextFactory<CoordinatorDbContext>>();

    await using var dbContext =
        await dbContextFactory.CreateDbContextAsync();

    await dbContext.Database.MigrateAsync();
}

// Configure the HTTP request pipeline.
if (app.Environment.IsDevelopment())
{
    app.MapOpenApi();
}

app.UseHttpsRedirection();

app.UseAuthorization();

app.MapControllers();

app.Run();

public partial class Program
{
    
}