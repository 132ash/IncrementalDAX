#!/usr/bin/env bash
# Synthetic inputs and owned temporary processes only; no AgentENV service or VM.
set -euo pipefail
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$ROOT"
mkdir -p .artifacts
export MPLCONFIGDIR="$ROOT/.artifacts/matplotlib"
export PYTHONDONTWRITEBYTECODE=1
python3 -B scripts/check_repo_hygiene.py
python3 -B -m unittest discover -s tests -p 'test_*.py' -v
printf 'status=PASS scope=platform-offline\n'
