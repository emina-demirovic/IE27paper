using System.Diagnostics;
using System.Runtime.InteropServices;
using Scheduling;

namespace SchedulingV2;

internal sealed record HostMemorySample(double ElapsedSeconds, ulong TotalBytes, ulong AvailableBytes)
{
    public double UsedPercent => 100.0 * (TotalBytes - AvailableBytes) / TotalBytes;
}

internal sealed class HostMemorySampler(CompletionClock clock) : IDisposable
{
    [DllImport("v31cpu", EntryPoint = "v31_host_memory")]
    private static extern int ReadMemory(out ulong total, out ulong available);

    private PeriodicTimer? _timer;
    private Task? _sampling;
    public List<HostMemorySample> Samples { get; } = [];

    internal static (ulong Total, ulong Available) ReadBytes()
    {
        ulong total, available;
        if ((OperatingSystem.IsWindows() ? WindowsCounters.Memory(out total, out available)
            : ReadMemory(out total, out available)) != 0)
            throw new IOException("Could not read host physical memory counters.");
        return (total, available);
    }

    private void Read()
    {
        var (total, available) = ReadBytes();
        Samples.Add(new(clock.Seconds(Stopwatch.GetTimestamp()), total, available));
    }

    private async Task SampleAsync(PeriodicTimer timer)
    {
        do
        {
            Read();
        } while (await timer.WaitForNextTickAsync());
    }

    public void Start()
    {
        _timer = new(TimeSpan.FromSeconds(5));
        _sampling = SampleAsync(_timer);
    }

    public void Stop()
    {
        Dispose();
        Read();
    }

    public void Dispose()
    {
        _timer?.Dispose();
        _sampling?.GetAwaiter().GetResult();
    }
}
