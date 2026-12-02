#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
source ../../scripts/danilos_mac/mac-env.sh
dotnet build RealV31.csproj --nologo -m:1 -p:NuGetAudit=false
clang -Wall -Wextra -Werror -O2 -dynamiclib cpu.c -o bin/Debug/net10.0/libv31cpu.dylib
driver=compare_fifo50.py
if [[ "${1:-}" == "--length-study" ]]; then
    shift
    driver=length_study.py
fi
exec caffeinate -i /Library/Frameworks/Python.framework/Versions/3.11/bin/python3 -Bu "$driver" "$@"
