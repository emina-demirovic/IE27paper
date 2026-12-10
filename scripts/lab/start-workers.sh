#!/usr/bin/env bash
# Starts one worker per physical core on this computer and connects them to the coordinator (macOS/Linux).
#   bash scripts/lab/start-workers.sh http://10.0.0.5:5031 [WORKERS] [PYTHON]
set -euo pipefail
coordinator="${1:?Usage: start-workers.sh http://COORDINATOR-IP:5031 [WORKERS] [PYTHON]}"
coordinator="${coordinator%/}"
here="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
if [[ -f "$repo/scripts/danilos_mac/mac-env.sh" ]]; then source "$repo/scripts/danilos_mac/mac-env.sh"; fi
command -v dotnet >/dev/null || { echo "Install the .NET 10 SDK first." >&2; exit 1; }
workers="${2:-$(sysctl -n hw.physicalcpu 2>/dev/null || lscpu -p=core | grep -v '^#' | sort -u | wc -l)}"
python="${3:-$HOME/ie27-ml-env/bin/python}"
[[ -x "$python" ]] || python="$(command -v python3)"
host_id="${IE27_HOST_ID:-$(hostname -s)}"

"$python" -c "import numpy, sklearn, gymnasium; print('Python OK: numpy', numpy.__version__, '| scikit-learn', sklearn.__version__, '| gymnasium', gymnasium.__version__)" \
  || { echo "Missing packages. Run:  $python -m pip install numpy scikit-learn gymnasium" >&2; exit 1; }
curl -fsS -m 5 "$coordinator/api/scheduling/hosts" >/dev/null \
  || { echo "Cannot reach $coordinator. Check the IP, that the coordinator runs, and its firewall." >&2; exit 1; }

# One BLAS/OpenMP thread per task: every worker owns exactly one core.
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 BLIS_NUM_THREADS=1 VECLIB_MAXIMUM_THREADS=1 NUMEXPR_NUM_THREADS=1
export PYTHONDONTWRITEBYTECODE=1
if "$python" -c "import certifi" 2>/dev/null; then export SSL_CERT_FILE="$("$python" -m certifi)"; fi

cd "$repo"
dotnet build src/Worker -c Release --nologo -v q
dll="$repo/src/Worker/bin/Release/net10.0/Worker.dll"
logs="$repo/lab-data/worker-logs/$host_id-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$logs"
pids=()
cleanup() { trap - EXIT INT TERM; [[ ${#pids[@]} -gt 0 ]] && kill -TERM "${pids[@]}" 2>/dev/null; wait 2>/dev/null || true; }
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
cd src/Worker   # the worker finds Scripts/run_experiment.py from here
for ((i = 1; i <= workers; i++)); do
  id="$(printf '%s-w%02d' "$host_id" "$i")"
  dotnet "$dll" "--Worker:Id=$id" "--Worker:HostId=$host_id" "--Worker:CoordinatorBaseUrl=$coordinator" \
    "--Worker:Executor:Mode=Process" "--Worker:Executor:PythonCommand=$python" \
    "--Worker:ExperimentPollingInterval=00:00:00.200" "--Worker:ResourceMonitor:Enabled=false" \
    "--Logging:LogLevel:Default=Warning" > "$logs/worker-$i.log" 2>&1 &
  pids+=("$!")
  echo "Started $id"
done
echo
echo "$workers workers of host '$host_id' -> $coordinator.  Logs: $logs"
echo "Keep this window open. Ctrl+C stops the workers."
while true; do
  for pid in "${pids[@]}"; do
    kill -0 "$pid" 2>/dev/null || { echo "A worker exited (PID $pid); see $logs" >&2; exit 1; }
  done
  sleep 2
done
