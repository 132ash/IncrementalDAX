#!/usr/bin/env bash
# Offline operations only. Online collection remains under "run.sh rollout".
set -euo pipefail
cd "$(dirname "$0")/../.."
unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY CODEX_HOME
umask 077
invalid() { echo 'Check evaluation/run.sh --help for e2e arguments.' >&2; exit 2; }
if [[ ${1:-} == verify ]]; then
    [[ $# -le 2 ]] || invalid
    if [[ ${2-} == c4 ]]; then
        exec /usr/bin/python3 -EB -m evaluation.test1-e2e.c4.scripts.verify
    fi
    if [[ ${2-maven} != maven ]]; then
        echo 'No published e2e tables for this task. See evaluation/test1-e2e/README.md.' >&2
        exit 2
    fi
    exec /usr/bin/python3 -EB -m evaluation.test1-e2e.maven.scripts.verify
fi
[[ $# -ge 2 && $1 = /* ]] || invalid
base=$1
mode=$2
shift 2
# Resolve to the existing version-specific entry before validation. The
# historical three-arm "prepare" stays pinned to its registered guest.
if [[ $mode == idax-prepare ]]; then
    variant=$(/usr/bin/python3 -EB -c 'from evaluation.workloads.runner.backends import DEFAULT_IDAX_BUILD; print(DEFAULT_IDAX_BUILD.removeprefix("standard-kvm-"))')
    mode=$variant-prepare
fi
case "$mode" in
    shared-reads-prepare|native-ra-prepare|light-read-prepare|free-report-prepare|live-report-prepare|batched-report-prepare|dax-readahead-prepare|dax-scan-prepare) [[ $# == 1 && $1 == c4 ]] || invalid ;;
    shared-reads-run) [[ $# == 1 && $1 = /* ]] || invalid ;;
    shared-reads-report) [[ ( $# == 2 || ( $# == 4 && $3 = /* && $4 = /* ) ) &&
                            $1 = /* && $2 = /* ]] || invalid ;;
    prepare) [[ $# == 1 && $1 =~ ^(maven|c4|full)$ ]] || invalid ;;
    run|report|tree|tvcache-run|tvcache-report) [[ $# == 1 && $1 = /* ]] || invalid ;;
    prefix-run|prefix-deep|prefix-export) [[ $# == 0 ]] || invalid ;;
    *) invalid ;;
esac

py=(sudo -n /usr/bin/python3 -EBu)
pin=(sudo -n numactl --physcpubind="$(seq -s, 8 2 54)" --membind=0)
"${py[@]}" - "$base" "$mode" "${1:-}" <<'PY'
from pathlib import Path
import sys
base, mode, arg = sys.argv[1:]
root = Path(base)
if root != root.resolve(strict=True) or not root.is_dir() or root.is_relative_to(Path.cwd()) or root == Path("/"):
    raise SystemExit("use a private batch outside the repository, without symlinks")
if mode in ("run", "report", "tree", "tvcache-run", "tvcache-report"):
    out = Path(arg)
    if out.resolve() != out or out.exists() or out.is_symlink() or out.is_relative_to(Path.cwd()):
        raise SystemExit("use a new output path outside the repository")
if mode in ("prepare", "shared-reads-prepare", "native-ra-prepare", "light-read-prepare", "free-report-prepare", "live-report-prepare", "batched-report-prepare", "dax-readahead-prepare", "dax-scan-prepare"):
    from evaluation.workloads.common.replay.suite import plan
    plan(root, scope=arg)
    for name in ("manifest.json", "seed"):
        if (root / name).exists() or (root / name).is_symlink():
            raise SystemExit("use a fresh batch for preparation")
PY
case "$mode" in
    prepare|shared-reads-prepare|native-ra-prepare|light-read-prepare|free-report-prepare|live-report-prepare|batched-report-prepare|dax-readahead-prepare|dax-scan-prepare)
        variant=clear
        if [[ $mode != prepare ]]; then variant=${mode%-prepare}; fi
        tasks=("$1")
        if [[ $1 == full ]]; then tasks=(maven c4 sqlite hf tokens retail django xarray); fi
        sudo -n cp --no-clobber "IDAX_sandbox/build/standard-kvm-$variant/integrated/build-manifest.json" "$base/manifest.json"
        sudo -n evaluation/run.sh init "$base/seed" --guest 1x4096 "--standard-$variant" buffered --guest-expedited
        exec "${pin[@]}" /usr/bin/python3 -EBu -m evaluation.setup.experiment.prepare "$base/seed" "${tasks[@]}" ;;
    run)
        exec "${pin[@]}" /usr/bin/python3 -EBu -m evaluation.workloads.common.replay.suite "$base" run "$1" ;;
    report)
        exec "${py[@]}" -m evaluation.workloads.common.replay.suite "$base" report "$1" ;;
    shared-reads-run)
        exec "${pin[@]}" /usr/bin/python3 -EBu -m evaluation.test1-e2e.c4.scripts.shared_reads "$base" "$1" ;;
    shared-reads-report)
        extra=()
        if [[ $# == 4 ]]; then extra=(--compare "$3" "$4"); fi
        exec "${py[@]}" -m evaluation.test1-e2e.c4.scripts.shared_reads "$base" "$1" --report "$2" "${extra[@]}" ;;
    tvcache-run)
        exec "${pin[@]}" /usr/bin/python3 -EBu -m evaluation.test1-e2e.maven.scripts.tvcache_compare "$base" run "$1" ;;
    tvcache-report)
        exec "${py[@]}" -m evaluation.test1-e2e.maven.scripts.tvcache_compare "$base" report "$1" ;;
    prefix-run|prefix-deep|prefix-export)
        if [[ $mode != prefix-export ]]; then
            "${pin[@]}" /usr/bin/python3 -EBu -m evaluation.workloads.tasks.maven.prefix_check "$base" "${mode#prefix-}"
        else
            "${py[@]}" -m evaluation.workloads.tasks.maven.prefix_check "$base" export
        fi
        exec "${py[@]}" -m evaluation.workloads.tasks.maven.jvm "$base" ;;
    tree)
        exec "${py[@]}" -m evaluation.workloads.tasks.maven.tvcache_tree "$base" "$1" ;;
esac
