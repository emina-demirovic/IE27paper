#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
source ../../scripts/danilos_mac/mac-env.sh
dotnet build RealV31.csproj --nologo -m:1 -p:NuGetAudit=false

exec caffeinate -i /Library/Frameworks/Python.framework/Versions/3.11/bin/python3 -Bu - <<'PY'
import fcntl

from real_v31 import WITH_CARTPOLE, read, run_arm

source = WITH_CARTPOLE / "cpu-bands-b10-p1/r01.json"
jobs = read(source)
configs = {job["TaskId"].rsplit("-", 1)[0] for job in jobs}
refs = {c: read(WITH_CARTPOLE / f"reference-{c}.json") for c in configs}
manifest_bytes = source.read_bytes()
out = WITH_CARTPOLE / "fifo-50-b10-p1"
out.mkdir(exist_ok=True)
print(f"Saving results to {out}")

with (out / ".run.lock").open("a") as lock:
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("This FIFO batch is already running.")
    for number in range(1, 51):
        manifest = out / f"r{number:02}.json"
        if manifest.exists():
            if manifest.read_bytes() != manifest_bytes:
                raise SystemExit(f"Saved task order differs in {manifest}")
        else:
            manifest.write_bytes(manifest_bytes)
        print(f"FIFO run {number}/50")
        stats = run_arm(out, manifest, jobs, "FIFO", 10, refs)
        print(f"Run {number}/50 finished in {stats['makespan_s']:.2f} s")
PY
