using System.ComponentModel;
using System.Runtime.InteropServices;

namespace SchedulingV2;

internal static class WindowsCounters
{
    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool GetSystemTimes(out long idle, out long kernel, out long user);

    [DllImport("kernel32.dll")]
    private static extern ushort GetActiveProcessorGroupCount();

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool GlobalMemoryStatusEx(ref MemoryStatus status);

    [StructLayout(LayoutKind.Sequential)]
    private struct MemoryStatus
    {
        public uint Length, Load;
        public ulong Total, Available, TotalPageFile, AvailablePageFile, TotalVirtual, AvailableVirtual, Extended;
    }

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool GetLogicalProcessorInformationEx(int relationship, IntPtr buffer, ref uint length);

    public static int PhysicalCores()
    {
        // RelationProcessorCore yields one variable-size record per physical core.
        uint length = 0;
        GetLogicalProcessorInformationEx(0, IntPtr.Zero, ref length);
        if (length == 0) throw new Win32Exception(Marshal.GetLastPInvokeError());
        var buffer = Marshal.AllocHGlobal(checked((int)length));
        try
        {
            if (!GetLogicalProcessorInformationEx(0, buffer, ref length))
                throw new Win32Exception(Marshal.GetLastPInvokeError());
            int count = 0;
            for (int offset = 0; offset < length; count++)
            {
                int size = Marshal.ReadInt32(buffer, offset + sizeof(int));
                if (size < 8 || size > length - offset)
                    throw new InvalidDataException("Invalid Windows processor topology.");
                offset += size;
            }
            return count;
        }
        finally { Marshal.FreeHGlobal(buffer); }
    }

    public static int HostTicks(out double busy, out double total)
    {
        if (GetActiveProcessorGroupCount() != 1)
            throw new PlatformNotSupportedException("Host CPU sampling requires a single Windows processor group.");
        if (!GetSystemTimes(out var idle, out var kernel, out var user))
            throw new Win32Exception(Marshal.GetLastPInvokeError());
        total = kernel + user;
        busy = total - idle;
        return 0;
    }

    public static int Memory(out ulong total, out ulong available)
    {
        var status = new MemoryStatus { Length = (uint)Marshal.SizeOf<MemoryStatus>() };
        if (!GlobalMemoryStatusEx(ref status))
            throw new Win32Exception(Marshal.GetLastPInvokeError());
        total = status.Total;
        available = status.Available;
        return 0;
    }
}
