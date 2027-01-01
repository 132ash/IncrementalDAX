#!/usr/bin/env bash
# Run from any working directory. Only sampling receives a provider credential.
set -euo pipefail
usage() {
    cat <<'USAGE'
evaluation/run.sh check | test [e2e|rollout|guest|c4|maven|test2|all]
evaluation/run.sh corpus verify [--raw] | corpus export TASK /private/batch | corpus continue TASK /private/batch
evaluation/run.sh e2e verify [--raw] | e2e asi-summary | e2e asi-memory TASK | e2e pdf-timing
evaluation/run.sh test2 /private/batch preflight|prepare|smoke|sweep|report|release
evaluation/run.sh e2e /private/batch asi-prepare TASK | asi-prepare-remaining TASK | asi-run /private/report | asi-release | asi-report /private/output
evaluation/run.sh kvm-probe stock|patched
evaluation/run.sh init /private/batch[/upstream] [--guest 1x4096] [--standard-batched-report buffered --guest-expedited]
evaluation/run.sh rollout /private/batch register --pilot SCOPE --codex-design
evaluation/run.sh rollout /private/batch probe|sample|review|decide|audit [/private/output]
evaluation/run.sh freeze /private/batch/upstream/sample /private/batch/frozen
evaluation/run.sh prepare /private/batch A|S|C TASK ...
evaluation/run.sh replay /private/batch /private/batch/frozen/GRAPH.json A|S|C --wait zero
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
    e2e) exec bash evaluation/test1-e2e/run.sh "$@" ;;
    test2)
        [[ ${1:-} = /* ]] || invalid
        unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY CODEX_HOME
        umask 077
        exec sudo -n numactl --physcpubind="$(seq -s, 0 2 62)" --membind=0 \
            "${py[@]}" -E -m evaluation.test2.scripts.sweep "$@" ;;
    corpus)
        unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY CODEX_HOME
        umask 077
        exec "${py[@]}" -E -m evaluation.workloads.common.graphs.corpus "$@" ;;
    kvm-probe) [[ $# == 1 && ( $1 == stock || $1 == patched ) ]] || invalid
        exec "${py[@]}" -m evaluation.setup.kvm_probe "$1" ;;
    test)
        (( $# <= 1 )) || invalid
        pytest=("${py[@]}" -E -m pytest -q -p no:cacheprovider --import-mode=importlib)
        tests=evaluation/workloads/tests
        batch=$tests/sampling/test_flash_batch.py
        pilot=$batch::test_flash_batch_requires_matching_probe_and_all_registered_trajectories
        smoke=(
            evaluation/AgentSandboxBench/tests/test_native_rollout.py::ShellTests::test_guard_preserves_shell_and_returns_real_failures
            "$tests/sampling/test_flash.py::test_native_probe_and_full_history_are_pinned_to_one_function"
            "$tests/graphs/test_rollout.py::test_interrupted_tool_is_private_and_has_no_fabricated_feedback"
            "$tests/graphs/test_offline_trie.py::test_eight_samples_nested_forks_and_no_suffix_join"
            "$batch::test_pilot_requires_explicit_registration_and_preserves_order"
            "$tests/replay/test_replay_release.py::test_replay_release_requires_verified_idle_run_and_independent_backing"
        )
        case ${1-} in
            '') [[ $# == 0 ]] || invalid
                exec "${pytest[@]}" "${smoke[@]}" ;;
            e2e) exec "${pytest[@]}" evaluation/test1-e2e "$tests/replay/test_asi.py" \
                "$tests/replay/test_asi_memory.py" "$tests/replay/test_asi_seed.py" "$tests/runner/test_agentenv_bpo.py" ;;
            guest) exec "${pytest[@]}" "$tests/replay/test_replay_guest.py" "$tests/runner/test_standard_target.py" ;;
            test2) exec "${pytest[@]}" evaluation/test2/tests ;;
            rollout) exec "${pytest[@]}" "$tests/graphs" "$tests/sampling" "$tests/replay" "$tests/runner" ;;
            c4|maven) exec "${pytest[@]}" "evaluation/workloads/tasks/$1/tests" "$pilot[$1]" ;;
            all) exec "${pytest[@]}" evaluation ;;
            *) invalid ;;
        esac ;;
    check) [[ $# == 0 ]] || invalid
        exec evaluation/run.sh e2e verify ;;
esac
[[ ${1:-} = /* ]] || invalid
root=$1
target="$root/target.json"
shift
case "$stage" in
    init)
        guest=
        if [[ ${1:-} == --guest ]]; then
            [[ ${2:-} == 1x4096 ]] || invalid
            guest=$2
            shift 2
        fi
        [[ $# == 0 || ( $# == 3 && $1 == --standard-batched-report &&
                         $2 == buffered && $3 == --guest-expedited ) ]] || invalid
        exec "${py[@]}" -E - "$root" "$guest" "${1:-}" <<'PY'
import json, sys
from pathlib import Path
from evaluation.workloads.runner.backends import DEFAULT_IDAX

root = Path(sys.argv[1]).resolve()
guest, flag = sys.argv[2:]
if not flag and root.name == "upstream":
    build = "opt19-next"  # upstream target schema, actual A build is pinned separately
    options = dict(replay_vcpus=1, replay_guest_mib=4096)
else:
    options = dict(DEFAULT_IDAX)
    build = options.pop("optimization_build")
    if not flag:
        options.update(idax_default=True, explicit_guest=bool(guest))
if root.name == "upstream" and (root.parent / "anchor.json").is_file():
    from evaluation.workloads.common.graphs.rollout_inventory import check_registration
    from evaluation.workloads.runner.events import check
    registration = check_registration(root.parent, flash=True, online=True)
    check(registration[0].get("continued_from") and guest == "1x4096"
          and {p.name for p in root.iterdir()} == {"costs", "sample"}, "unexpected continuation state")
else:
    root.mkdir(mode=0o750, parents=True, exist_ok=False)
with (root / "target.json").open("x") as f:
    json.dump(dict(regctl_config=str(Path("IDAX_sandbox/runtime/regctl.json").resolve()),
                   runtime_root=str(root / "runtime"), image_cache_root=str(root / "prepared-caches"),
                   drop_host_caches=False, require_prepared=True, images={}, fair=True,
                   branching_zero=True, optimization_build=build, **options), f, indent=2)
PY
        ;;
    repeat) [[ $# == 1 && $1 = /* && -f $target ]] || invalid
        exec "${py[@]}" - "$root" "$1" <<'PY'
from pathlib import Path
import sys
from evaluation.workloads.runner.host import repeat
repeat(Path(sys.argv[1]), Path(sys.argv[2]))
PY
        ;;
    prepare)
        [[ $# -ge 2 && $1 =~ ^[ASC]+$ ]] || invalid
        arms=$1
        shift
        "${py[@]}" -c 'import sys; from evaluation.workloads.inputs import NAMES; sys.exit(not set(sys.argv[1:]) <= NAMES.keys())' "$@" || invalid
        exec "${as_root[@]}" evaluation.workloads.runner.host "$target" "$arms" "$@" ;;
    sample)
        if [[ $# == 3 && $2 =~ ^rollout-(bpo|tvcache|patr)$ ]]; then
            [[ -n ${EPCC_API_KEY:-} ]] || invalid
            unset DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
            login=()
            if (( EUID )); then login=(sudo -n --preserve-env=EPCC_API_KEY,HTTPS_PROXY,NO_PROXY); fi
            exec "${login[@]}" "${py[@]}" -E -m evaluation.workloads.runner.run \
                "$target" "$1" "$root/sample/$1-$2" --sample "$2" --size "$3" --arm A
        fi
        invalid ;;
    rollout)
        [[ ( $# == 1 && $1 =~ ^(register|review|decide|probe|sample)$ ) ||
           ( $# == 4 && $1 == register && $2 == --pilot && $3 =~ ^(c4|maven-bpo|xarrayclean-bpo|pdf-bpo|cython-bpo|fasttext-bpo|xarrayclean-pytest-bpo|pdf-cli-bpo|fasttext-fit-bpo|(maven|cython|fasttext)-derived-bpo)$ && $4 == --codex-design ) ||
           ( $# == 3 && $1 == register && $2 == --pilot && $3 =~ ^(maven-fork|c4-fork|maven|c4)$ ) ||
           ( $# == 2 && $1 == audit && $2 = /* ) ]] || invalid
        unset DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
        auth=()
        if [[ $1 == probe || $1 == sample ]]; then
            [[ -n ${EPCC_API_KEY:-} ]] || invalid
            auth=(--preserve-env=EPCC_API_KEY,HTTPS_PROXY,NO_PROXY)
        else
            unset EPCC_API_KEY
        fi
        exec sudo -n "${auth[@]}" "${py[@]}" -E -m evaluation.workloads.common.sampling.collect "$root" "$1" "${@:2}" ;;
    freeze) [[ $# == 1 && $1 = /* ]] || invalid
        if [[ $root == */upstream/sample ]]; then
            base=${root%/upstream/sample}
            [[ $1 == "$base/frozen" ]] || invalid
            unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
            exec "${as_root[@]}" evaluation.workloads.common.sampling.collect "$base" freeze
        fi
        invalid ;;
    replay) [[ $# -ge 2 ]] || invalid
        graph=$1
        arm=$2
        shift 2
        [[ $graph == /*.json && $arm =~ ^[ASC]$ ]] || invalid
        task=$("${py[@]}" -c 'import json,sys; print(json.load(open(sys.argv[1]))["task"])' "$graph")
        exec "${as_root[@]}" evaluation.workloads.runner.run "$target" "$task" \
            "$root/replay/$(basename "$graph" .json)/$arm" --replay "$graph" --arm "$arm" "$@" ;;
    *) invalid ;;
esac
