"""Launch the paired length study on the current macOS or Windows host."""
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parent


def main():
    system = platform.system()
    machine = platform.machine()
    print(f"Detected {system} {machine} on {platform.node()}", flush=True)
    if system not in ("Windows", "Darwin"):
        raise SystemExit(f"Unsupported benchmark platform: {system}")
    if sys.version_info < (3, 11):
        raise SystemExit("Use Python 3.11 or newer.")
    workspace = ROOT.parents[2]
    env = os.environ.copy()
    name = "dotnet.exe" if system == "Windows" else "dotnet"
    sdk = workspace / ".dotnet" / name
    if sdk.is_file():
        env.update(DOTNET_ROOT=str(sdk.parent), DOTNET_CLI_HOME=str(workspace / ".dotnet-home"),
                   NUGET_PACKAGES=str(workspace / ".nuget/packages"))
        env["PATH"] = str(sdk.parent) + os.pathsep + env["PATH"]
    else:
        sdk = shutil.which(name)
        if not sdk:
            raise SystemExit("Install the .NET 10 SDK.")
    host = re.sub(r"[^A-Za-z0-9_.-]+", "-", f"{system}-{machine}-{platform.node()}")
    env["IE27_BENCH_HOST"] = host
    env["IE27_STUDY_HOST"] = host
    def run(command):
        subprocess.run(command, cwd=ROOT, env=env, check=True)

    run([sys.executable, "-c", "import psutil"])
    from benchmark import PYTHON
    run([PYTHON, "-c", "import gymnasium, numpy, sklearn"])
    run([sdk, "build", "RealV31.csproj", "--nologo", "-m:1", "-p:NuGetAudit=false"])
    output = ROOT / "bin/Debug/net10.0"
    if system == "Darwin":
        run(["clang", "-Wall", "-Wextra", "-Werror", "-O2", "-dynamiclib", "cpu.c",
             "-o", output / "libv31cpu.dylib"])
    run([sdk, output / "RealV31.dll", "--check-host"])
    if sys.argv[1:] == ["--check-host"]:
        return
    command = [sys.executable, "-Bu", "length_study.py", *sys.argv[1:]]
    run(["caffeinate", "-i", *command] if system == "Darwin" else command)


if __name__ == "__main__":
    main()
