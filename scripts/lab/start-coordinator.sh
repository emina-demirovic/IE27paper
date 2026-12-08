#!/usr/bin/env bash
# Starts the coordinator for a multi-computer lab run (macOS/Linux).
#   bash scripts/lab/start-coordinator.sh [PORT]
set -euo pipefail
port="${1:-5031}"
here="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
if [[ -f "$repo/scripts/danilos_mac/mac-env.sh" ]]; then source "$repo/scripts/danilos_mac/mac-env.sh"; fi
command -v dotnet >/dev/null || { echo "Install the .NET 10 SDK first." >&2; exit 1; }
mkdir -p "$repo/lab-data"
db="$repo/lab-data/coordinator-$(date +%Y%m%d-%H%M%S).db"
echo
echo "Workers and lab_study.py connect to one of these addresses:"
for ip in $( (ipconfig getifaddr en0; ipconfig getifaddr en1; hostname -I 2>/dev/null) 2>/dev/null | tr ' ' '\n' | grep -v '^$' | sort -u); do
  echo "   http://$ip:$port"
done
echo "Database: $db"
echo "(macOS may ask whether dotnet may accept incoming connections: allow it.)"
echo
exec dotnet run --project "$repo/src/Coordinator" -c Release --no-launch-profile -- \
  --urls "http://0.0.0.0:$port" \
  "--Coordinator:DatabasePath=$db" \
  "--Coordinator:SchedulingInterval=00:00:00.100" \
  "--Coordinator:WorkerOnlineTimeout=00:02:00" \
  "--Raft:ClientCommandReplicationEnabled=false" \
  "--Logging:LogLevel:Default=Warning" \
  "--Logging:LogLevel:Microsoft.Hosting.Lifetime=Information" \
  "--Logging:LogLevel:Coordinator.Scheduling=Information"
