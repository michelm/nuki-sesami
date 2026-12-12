#!/usr/bin/env bash
set -e -o pipefail

cd "$(dirname "$0")"
./build.sh

export HATCH_INDEX_USER="__token__"
HATCH_INDEX_AUTH=$(python3 -c '
import configparser, os, sys
cfg = configparser.ConfigParser()
path = os.path.expanduser("~/.pypirc")
if not cfg.read(path) or not cfg.has_option("pypi", "password"):
    sys.exit(f"missing [pypi] password in {path}")
print(cfg.get("pypi", "password").strip())
')
export HATCH_INDEX_AUTH
hatch publish
