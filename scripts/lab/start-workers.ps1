# Starts one worker per physical core on this computer and connects them to the coordinator (Windows).
#   powershell -ExecutionPolicy Bypass -File scripts\lab\start-workers.ps1 -Coordinator http://10.0.0.5:5031
# Options: -Workers N (default: physical cores), -Python path (default: py, else python), -HostId name.
param(
    [Parameter(Mandatory = $true)][string]$Coordinator,
    [int]$Workers = 0,
    [string]$Python = "",
    [string]$HostId = $env:COMPUTERNAME
)
$ErrorActionPreference = "Stop"
$repo = (Resolve-Path "$PSScriptRoot\..\..").Path
$Coordinator = $Coordinator.TrimEnd("/")
if (-not (Get-Command dotnet -ErrorAction SilentlyContinue)) { throw "Install the .NET 10 SDK first." }
if ($Workers -le 0) { $Workers = (Get-CimInstance Win32_Processor | Measure-Object -Property NumberOfCores -Sum).Sum }
if (-not $Python) { $Python = if (Get-Command py -ErrorAction SilentlyContinue) { "py" } else { "python" } }

& $Python -c "import numpy, sklearn, gymnasium; print('Python OK: numpy', numpy.__version__, '| scikit-learn', sklearn.__version__, '| gymnasium', gymnasium.__version__)"
if ($LASTEXITCODE -ne 0) { throw "Missing packages. Run:  $Python -m pip install numpy scikit-learn gymnasium" }
try { Invoke-RestMethod "$Coordinator/api/scheduling/hosts" -TimeoutSec 5 | Out-Null }
catch { throw "Cannot reach $Coordinator. Check the IP, that the coordinator runs, and its firewall (port 5031)." }

# One BLAS/OpenMP thread per task: every worker owns exactly one core.
foreach ($name in "OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "BLIS_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "NUMEXPR_NUM_THREADS") {
    Set-Item "env:$name" "1"
}
$env:PYTHONDONTWRITEBYTECODE = "1"

dotnet build "$repo\src\Worker" -c Release --nologo -v q
if ($LASTEXITCODE -ne 0) { throw "Worker build failed." }
$dll = "$repo\src\Worker\bin\Release\net10.0\Worker.dll"
$logs = Join-Path $repo ("lab-data\worker-logs\{0}-{1:yyyyMMdd-HHmmss}" -f $HostId, (Get-Date))
New-Item -ItemType Directory -Force $logs | Out-Null

Push-Location "$repo\src\Worker"   # the worker finds Scripts\run_experiment.py from here
$procs = @()
try {
    for ($i = 1; $i -le $Workers; $i++) {
        $id = "{0}-w{1:D2}" -f $HostId, $i
        $procs += Start-Process dotnet -NoNewWindow -PassThru `
            -RedirectStandardOutput "$logs\worker-$i.log" -RedirectStandardError "$logs\worker-$i.err" `
            -ArgumentList @($dll, "--Worker:Id=$id", "--Worker:HostId=$HostId", "--Worker:CoordinatorBaseUrl=$Coordinator",
                "--Worker:Executor:Mode=Process", "--Worker:Executor:PythonCommand=$Python",
                "--Worker:ExperimentPollingInterval=00:00:00.200", "--Worker:ResourceMonitor:Enabled=false",
                "--Logging:LogLevel:Default=Warning")
        Write-Host "Started $id"
    }
    Write-Host "`n$Workers workers of host '$HostId' -> $Coordinator.  Logs: $logs"
    Write-Host "Keep this window open. Ctrl+C stops the workers."
    while ($true) {
        foreach ($p in $procs) { if ($p.HasExited) { throw "A worker exited (PID $($p.Id)); see $logs" } }
        Start-Sleep -Seconds 2
    }
} finally {
    $procs | Where-Object { -not $_.HasExited } | ForEach-Object { Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue }
    Pop-Location
}
