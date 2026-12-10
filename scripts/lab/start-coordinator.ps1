# Starts the coordinator for a multi-computer lab run (Windows).
#   powershell -ExecutionPolicy Bypass -File scripts\lab\start-coordinator.ps1
# Listens on every network interface, port 5031, with a fresh database for this session.
param([int]$Port = 5031)
$ErrorActionPreference = "Stop"
$repo = (Resolve-Path "$PSScriptRoot\..\..").Path
if (-not (Get-Command dotnet -ErrorAction SilentlyContinue)) { throw "Install the .NET 10 SDK first." }

$rule = "IE27 coordinator $Port"
if (-not (Get-NetFirewallRule -DisplayName $rule -ErrorAction SilentlyContinue)) {
    try {
        New-NetFirewallRule -DisplayName $rule -Direction Inbound -Protocol TCP -LocalPort $Port -Action Allow | Out-Null
        Write-Host "Opened TCP port $Port in Windows Firewall."
    } catch {
        Write-Warning "Could not open port $Port (run this window as Administrator once, or allow dotnet when Windows asks)."
    }
}

$data = Join-Path $repo "lab-data"
New-Item -ItemType Directory -Force $data | Out-Null
$db = Join-Path $data ("coordinator-{0:yyyyMMdd-HHmmss}.db" -f (Get-Date))

Write-Host "`nWorkers and lab_study.py connect to one of these addresses:"
Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.IPAddress -notlike "127.*" -and $_.IPAddress -notlike "169.254.*" } |
    ForEach-Object { Write-Host ("   http://{0}:{1}" -f $_.IPAddress, $Port) }
Write-Host "Database: $db`n"

dotnet run --project "$repo\src\Coordinator" -c Release --no-launch-profile -- `
    --urls "http://0.0.0.0:$Port" `
    "--Coordinator:DatabasePath=$db" `
    "--Coordinator:SchedulingInterval=00:00:00.100" `
    "--Coordinator:WorkerOnlineTimeout=00:02:00" `
    "--Raft:ClientCommandReplicationEnabled=false" `
    "--Logging:LogLevel:Default=Warning" `
    "--Logging:LogLevel:Microsoft.Hosting.Lifetime=Information" `
    "--Logging:LogLevel:Coordinator.Scheduling=Information"
