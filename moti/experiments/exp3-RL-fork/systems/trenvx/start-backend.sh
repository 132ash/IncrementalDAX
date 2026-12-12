#!/usr/bin/env bash
set -euo pipefail
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
trenv_resolver="$script_dir/../../../lib/trenv_source.py"
trenv_root="$(python3 "$trenv_resolver")"
trenv_config="$(mktemp --suffix=.toml)"
trap 'rm -f -- "$trenv_config"' EXIT
python3 "$trenv_resolver" "$script_dir/config.toml" > "$trenv_config"
exec 7< "$trenv_config"
rm -f -- "$trenv_config"
trap - EXIT
trenv_config=/proc/self/fd/7
experiment_root="${MIXFS_EXPERIMENT_ROOT:-$(cd -- "$script_dir/../.." && pwd)}"
repo_root="$(cd -- "$experiment_root/../../.." && pwd)"
cd -- "$repo_root"
exec env ENVIRONMENT=local TRENVX_PRIVATE_UPPER_COPY=1 "$trenv_root/packages/orchestrator/bin/orchestrator" --config "$trenv_config"
