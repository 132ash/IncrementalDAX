#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
python3 "$IDAX_SANDBOX_ROOT/scripts/prepare.py" assets --flavor "$IDAX_BUILD_FLAVOR"
