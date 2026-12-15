#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

if ! command -v hatch >/dev/null 2>&1; then
    echo "error: 'hatch' not found on PATH (activate your virtual environment first)" >&2
    exit 1
fi

hatch check fmt
hatch check code
hatch run types:check --check-untyped-defs
hatch run test

hatch build --clean

python3 -c '
import glob, sys, zipfile
wheels = glob.glob("dist/*.whl")
if len(wheels) != 1:
    sys.exit(f"expected 1 wheel in dist/, found {len(wheels)}")
with zipfile.ZipFile(wheels[0]) as zf:
    names = set(zf.namelist())
if "nuki_sesami/web/static/index.html" not in names:
    sys.exit(f"missing web static asset in {wheels[0]}")
print(f"verified {wheels[0]} ({len(names)} files)")
'
