#!/usr/bin/env bash
# Run from any directory. Only sample forwards the selected provider key.
set -euo pipefail
cd "$(dirname "$0")/../.."
batch=${BRANCH_BATCH:-b16}
[[ $batch =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]*$ ]] || exit 2
out="evaluation/branching/.artifacts/$batch"
target="${BRANCH_TARGET:-$out/target.json}"
py=(/usr/bin/python3 -B -u)
stage=${1:-help}
shift || :
case $stage in
  init)
    mkdir -p "$out/logs"
    "${py[@]}" - "$target" "${1:?pass an absolute work directory}" <<'PY'
from pathlib import Path
import json, sys
d = Path(sys.argv[2]).resolve()
d.mkdir(mode=0o751, exist_ok=True, parents=True)
with Path(sys.argv[1]).open('x') as f:
    json.dump(dict(regctl_config=str(Path('IDAX_sandbox/runtime/regctl.json').resolve()),
                   runtime_root=str(d/'runtime'), image_cache_root=str(d/'prepared-caches'),
                   drop_host_caches=False, require_prepared=True, images={}, fair=True, branching_zero=True), f, indent=2)
PY
    ;;
  prepare)
    if (( $# > 1 )) || [[ $# == 1 && $1 != --check ]]; then
      echo "Usage: $0 prepare [--check]" >&2
      exit 2
    fi
    exec sudo -n "${py[@]}" -m evaluation.rollout.prepare_images --ablation --target "$target" \
      --task mozilla__pdf.js-20957 --task build-cython-ext "$@" ;;
  plan|sample|inspect|compile)
    name=${1:?task}; strategy=${2:?strategy}; attempt=${3:-01}
    [[ $attempt =~ ^[0-9]+$ ]] || exit 2
    extra=()
    case $name in
      pdf) task=mozilla__pdf.js-20957; extra=(--repo-guidance --step-timeout-sec 1800) ;;
      cython) task=build-cython-ext; extra=(--step-timeout-sec 900) ;;
      *) exit 2 ;;
    esac
    case $strategy in
      tvcache)
        shape=(--strategy cold-grpo --history-guide --max-snapshots 0)
        if [[ ${BRANCH_QUIET_SETUP:-0} == 1 ]]; then shape+=(--reproducible-setup --history-siblings); fi ;;
      bpo) shape=(--strategy bpo --dag-guide --branch-turn 2 --max-snapshots 1) ;;
      beam) shape=(--strategy beam-search --width 1 --fanout 4 --depth 8 --complete-leaves --stage-guide) ;;
      *) exit 2 ;;
    esac
    id="$name-$strategy-$attempt"
    src="$out/sampling/$task/$id"
    if [[ $stage == inspect ]]; then
      exec sudo -n "${py[@]}" -m evaluation.rollout.capture_report --capture "$src" --summary
    elif [[ $stage == compile ]]; then
      [[ $strategy == tvcache ]] || exit 2
      exec sudo -n "${py[@]}" -m evaluation.rollout.offline_prefix --from-guide \
        --campaign "$src/frozen/campaign.json" --output "$out/oracle/$id"
    fi
    provider=${BRANCH_PROVIDER:-epcc}
    case $provider in
      epcc) key=EPCC_API_KEY ;;
      deepseek) key=DEEPSEEK_API_KEY ;;
      *) exit 2 ;;
    esac
    cmd=(evaluation/workloads/tools/live_sample_rollouts.py --task "$task" --campaign-id "$id"
      --provider-profile "evaluation/workloads/profiles/v2/$provider.json" --group-size 4 --max-live-vms 4
      --target "$target" --output-root "$out/sampling" "${shape[@]}" "${extra[@]}")
    if [[ $stage == plan ]]; then exec "${py[@]}" "${cmd[@]}" --dry-run; fi
    [[ -n ${!key:-} ]] || { echo "Missing $key" >&2; exit 2; }
    if [[ $EUID == 0 ]]; then exec "${py[@]}" "${cmd[@]}" --online; fi
    exec sudo -n --preserve-env="$key" "${py[@]}" "${cmd[@]}" --online ;;
  export)
    sudo -n "${py[@]}" -m evaluation.branching export --root "$out"
    published="evaluation/branching/results/$batch"
    mkdir -p "$published"
    cp "$out"/public/* "$published/"
    (cd "$published" && sha256sum --check SHA256SUMS) ;;
  status|preview|freeze|check|run|report|pack)
    exec sudo -n "${py[@]}" -m evaluation.branching "$stage" --root "$out" --target "$target" "$@" ;;
  *) echo "Usage: $0 init workdir | prepare | plan|sample|inspect|compile pdf|cython tvcache|bpo|beam [attempt] | status|preview|freeze|check|run|report|pack|export" >&2; exit 2 ;;
esac
