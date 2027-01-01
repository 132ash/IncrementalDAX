#!/usr/bin/env bash
# Offline operations only. Online collection remains under "run.sh rollout".
set -euo pipefail
cd "$(dirname "$0")/../.."
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY CODEX_HOME
umask 077
invalid() { echo 'Check evaluation/run.sh --help for e2e arguments.' >&2; exit 2; }
case "${1:-}" in
    verify|asi-memory|asi-summary)
        exec /usr/bin/python3 -EB -m evaluation.workloads.common.replay.asi_summary "$@" ;;
    pdf-timing)
        [[ $# == 1 ]] || invalid
        exec sudo -n /usr/bin/python3 -EB -m evaluation.test1-e2e.bpo.pdf.scripts.timing ;;
esac

[[ $# -ge 2 && $1 = /* ]] || invalid
base=$1
mode=$2
shift 2
case "$mode" in
    asi-prepare) [[ $# == 1 && $1 =~ ^(c4|maven|fasttext|xarray|pdf|cython)$ ]] || invalid ;;
    asi-release) [[ $# == 0 ]] || invalid ;;
    asi-run|asi-report) [[ $# == 1 && $1 = /* ]] || invalid ;;
    *) invalid ;;
esac

py=(sudo -n /usr/bin/python3 -EBu)
pin=(sudo -n numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0)
"${py[@]}" - "$base" "$mode" "${1:-}" <<'PYCODE'
from pathlib import Path
import sys
base, mode, arg = sys.argv[1:]
root = Path(base)
if root != root.resolve(strict=True) or not root.is_dir() or root.is_relative_to(Path.cwd()) or root == Path("/"):
    raise SystemExit("use a private directory outside the repository, without symlinks")
if mode in ("asi-run", "asi-report"):
    out = Path(arg)
    if out.resolve() != out or out.exists() or out.is_symlink() or out.is_relative_to(Path.cwd()):
        raise SystemExit("use a new output path outside the repository")
if mode == "asi-prepare":
    from evaluation.workloads.common.replay.asi import locked
    for name in ("manifest.json", "seed", "upstream", "asi.json"):
        if (root / name).exists() or (root / name).is_symlink():
            raise SystemExit("use a fresh export for preparation")
    locked(root, register=arg)
PYCODE

case "$mode" in
    asi-prepare)
        task=$1
        if [[ $task == xarray ]]; then task=xarrayclean; fi
        sudo -n cp --update=none IDAX_sandbox/build/standard-kvm-batched-report/integrated/build-manifest.json "$base/manifest.json"
        sudo -n evaluation/run.sh init "$base/seed" --guest 1x4096 --standard-batched-report buffered --guest-expedited
        sudo -n evaluation/run.sh init "$base/upstream" --guest 1x4096
        exec "${pin[@]}" /usr/bin/python3 -EBu -m evaluation.setup.experiment.prepare "$base/seed" "$task" --asi ;;
    asi-run)
        exec "${pin[@]}" /usr/bin/python3 -EBu -m evaluation.workloads.common.replay.asi "$base" "$mode" "$1" ;;
    asi-report|asi-release)
        exec "${py[@]}" -m evaluation.workloads.common.replay.asi "$base" "$mode" "$@" ;;
esac
