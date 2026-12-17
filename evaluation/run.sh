#!/usr/bin/env bash
# Run from any working directory. Only sampling receives a provider credential.
set -euo pipefail
usage() {
    cat <<'USAGE'
evaluation/run.sh check
evaluation/run.sh test
evaluation/run.sh init BATCH
evaluation/run.sh inputs BATCH
evaluation/run.sh prepare BATCH [ARMS [TASK ...]]
evaluation/run.sh validate BATCH
evaluation/run.sh sample BATCH TASK STRATEGY SIZE
evaluation/run.sh freeze SAMPLE_GRAPH OUTPUT_DIR
evaluation/run.sh replay BATCH GRAPH ARM [--wait recorded|zero] [--cap GiB] [--reclaim]
evaluation/run.sh diagnose BATCH TASK ARM
evaluation/run.sh suite BATCH
evaluation/run.sh report BATCH OUTPUT_DIR [--partial] [--preserve-mounts]
evaluation/run.sh behavior PRIVATE_ARCHIVE OUTPUT_DIR
BATCH, SAMPLE_GRAPH and OUTPUT_DIR are absolute paths.
TASK: django | ruff. GRAPH: django-patr | django-tvcache | ruff-bpo | absolute .json file.
Full replay: A S M C. Diagnostics: django W/T/fault, ruff W/B/TB.
USAGE
}
invalid() { usage >&2; exit 2; }
cd "$(dirname "$0")/.."
py=(/usr/bin/python3 -B -u)
as_root=(sudo -n "${py[@]}" -m)
stage=${1:-help}
shift || :
case "$stage" in
    help|-h|--help) usage; exit 0 ;;
    test) [[ $# == 0 ]] || invalid
        exec "${py[@]}" -m pytest -q -p no:cacheprovider \
            evaluation/workloads/tests/test_entrypoint.py evaluation/checkpoint/tests/test_checkpoint_run.py ;;
    check) [[ $# == 0 ]] || invalid
        exec "${py[@]}" - <<'PY'
from evaluation.workloads.runner.run import check_inputs
from evaluation.checkpoint.run import check_fragments

check_inputs()
check_fragments()
PY
        ;;
esac
[[ ${1:-} = /* ]] || invalid
root=$1
target="$root/target.json"
shift
case "$stage" in
    init) [[ $# == 0 ]] || invalid
        exec "${py[@]}" - "$root" <<'PY'
import json, sys
from pathlib import Path
root = Path(sys.argv[1]).resolve()
root.mkdir(mode=0o750, parents=True, exist_ok=False)
with (root / "target.json").open("x") as f:
    json.dump(dict(regctl_config=str(Path("IDAX_sandbox/runtime/regctl.json").resolve()),
                   runtime_root=str(root / "runtime"), image_cache_root=str(root / "prepared-caches"),
                   drop_host_caches=False, require_prepared=True, images={}, fair=True,
                   branching_zero=True, optimization_build="opt19-next"), f, indent=2)
PY
        ;;
    inputs) [[ $# == 0 && -f $target ]] || invalid
        exec bash evaluation/workloads/prepare_inputs.sh "$root/input" ;;
    prepare)
        arms=${1:-ACM}
        shift || :
        [[ $arms =~ ^[ASMC]+$ ]] || invalid
        if [[ $# == 0 ]]; then set -- django ruff; fi
        for task in "$@"; do [[ $task == django || $task == ruff ]] || invalid; done
        exec "${as_root[@]}" evaluation.workloads.runner.host "$target" "$arms" "$@" ;;
    validate) [[ $# == 0 ]] || invalid
        exec "${as_root[@]}" evaluation.workloads.validate "$target" "$root/validation" django ruff ;;
    sample) [[ $# == 3 && -n ${EPCC_API_KEY:-} ]] || invalid
        exec sudo -n --preserve-env=EPCC_API_KEY "${py[@]}" -m evaluation.workloads.runner.run \
            "$target" "$1" "$root/sample/$1-$2" --sample "$2" --size "$3" --arm A ;;
    freeze) [[ $# == 1 && $1 = /* ]] || invalid
        exec "${as_root[@]}" evaluation.workloads.portable "$root" "$1" ;;
    replay) [[ $# -ge 2 ]] || invalid
        graph=$1
        arm=$2
        shift 2
        case "$graph" in
            django-patr|django-tvcache|ruff-bpo) graph="$PWD/evaluation/workloads/graphs/$graph.json" ;;
            /*.json) ;;
            *) invalid ;;
        esac
        task=$("${py[@]}" -c 'import json,sys; print(json.load(open(sys.argv[1]))["task"])' "$graph")
        exec "${as_root[@]}" evaluation.workloads.runner.run "$target" "$task" \
            "$root/replay/$(basename "$graph" .json)/$arm" --replay "$graph" --arm "$arm" "$@" ;;
    diagnose) [[ $# == 2 ]] || invalid
        case "$1/$2" in django/W|django/T|django/fault|ruff/W|ruff/B|ruff/TB) ;; *) invalid ;; esac
        exec "${as_root[@]}" evaluation.checkpoint.run "$root" diagnostic "$1" "$2" ;;
    suite) [[ $# == 0 ]] || invalid
        exec "${as_root[@]}" evaluation.checkpoint.suite "$root" ;;
    report) [[ $# -ge 1 && $1 = /* ]] || invalid
        exec "${as_root[@]}" evaluation.checkpoint.report "$root" --dest "$@" ;;
    behavior) [[ $# == 1 && $1 = /* ]] || invalid
        exec "${as_root[@]}" improvements.handoff.scripts.behavior "$root" "$1" ;;
    *) invalid ;;
esac
