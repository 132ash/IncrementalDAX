#!/usr/bin/env bash
# Run from any working directory. Only sampling receives a provider credential.
set -euo pipefail
usage() {
    cat <<'USAGE'
evaluation/run.sh check
evaluation/run.sh view OUTPUT.html [--branch|--branch-gpt|--agent|--legacy]
evaluation/run.sh test
evaluation/run.sh main-report OUTPUT_DIR BATCH [BATCH ...]
evaluation/run.sh kvm-probe stock|patched
evaluation/run.sh init BATCH [--guest 1x4096|2x768] [--versions off|discard|defer|reuse | --late-binding | --host-source on|off | --standard-kvm off|hints|read|mmap|both | --standard-restore read|mmap|both | --standard-cold file|near | --standard-fast lookup|stream|restore|fastlookup|faststream|full | --standard-sequential | --standard-sparse [buffered] | --standard-ahead [buffered] | --standard-report [buffered] | --standard-combined [buffered] | --standard-{local,keyboard,publish,base,window,tuned,lean,quick,swift,slim,holes,placement,handoff,handoff-placement,wake,indexed,firstread,bulk,readahead,stream,demand,readaround,clear} [buffered]]
  --standard-{handoff,wake,indexed,firstread,bulk,readahead,stream,demand,readaround,clear} buffered also accepts --guest-expedited
evaluation/run.sh late BATCH off|copy|bind|reject|truncate
evaluation/run.sh inputs BATCH
evaluation/run.sh prepare BATCH [ARMS [TASK ...]]
evaluation/run.sh repeat PREPARED_BATCH NEW_BATCH
evaluation/run.sh validate BATCH
evaluation/run.sh sample BATCH TASK STRATEGY SIZE [--model gpt-6.1-sol]
evaluation/run.sh record BATCH TASK STRATEGY
evaluation/run.sh derive OUTPUT_DIR
evaluation/run.sh freeze SAMPLE_GRAPH OUTPUT_DIR
evaluation/run.sh rollout BATCH register|probe|sample|audit [REPORT_DIR]
evaluation/run.sh freeze BATCH/upstream/sample BATCH/frozen
evaluation/run.sh catalog OUTPUT_DIR [--agent|--branch|--branch-gpt]
evaluation/run.sh replay BATCH GRAPH ARM [--wait recorded|zero] [--cap GiB] [--clear-cache|--reclaim|--trace-sources|--trace-layout|--trace-content|--trace-writers|--trace-branches|--trace-fork|--trace-readers] [--first-wave]
  Replay guests default to 2 vCPU and 8192 MiB. Set --guest before the build flags at init for a replay-only batch.
  C on buffered expedited wake, indexed, firstread, bulk, readahead, stream, demand or readaround accepts --handoff journal|discard without reclaim or tracing.
  The indexed, firstread, bulk, readahead, stream, demand and readaround builds also accept --handoff indexed|indexed-only|resident-discard under the same conditions.
  C4 bpo-release S/C: [--audit-release] for an independent diagnostic run.
evaluation/run.sh diagnose BATCH TASK ARM
evaluation/run.sh ownership BATCH TASK
evaluation/run.sh lifecycle BATCH TASK
evaluation/run.sh edges-report DJANGO_BATCH RUFF_BATCH OUTPUT_DIR
evaluation/run.sh layout-report BATCH OUTPUT_DIR
evaluation/run.sh retained-report GRAPH_JSON REPLAY_DIR OUTPUT_DIR
evaluation/run.sh content-report BATCH OUTPUT_DIR
evaluation/run.sh writer-report BATCH OUTPUT_DIR
evaluation/run.sh branch-report BATCH OUTPUT_DIR GRAPH [GRAPH ...] [--workers N]
evaluation/run.sh file-build BATCH
evaluation/run.sh file-io BATCH PHASE ARM LABEL
evaluation/run.sh file-pmem BATCH LABEL TEST [TEST ...]
File diagnostics: C gate|refault|ept|ept-held|ept-n|main|requests|holes|small|ranges|cap2|cap8|cap32|coverage, M/S small.
File timing: A/C time-pread|time-mmap|time-shuffle|time-write|time-random, one restored writer and two fresh successors.
File pmem: partial-64 | page-64 | open-64 (also 4, 512) | cap2 | cap8 | cap32.
evaluation/run.sh ownership-report BATCH OUTPUT_DIR
evaluation/run.sh suite BATCH
evaluation/run.sh report BATCH OUTPUT_DIR [--partial] [--preserve-mounts]
evaluation/run.sh behavior PRIVATE_ARCHIVE OUTPUT_DIR
Use absolute paths for all batches, archives, graph files and directories.
TASK: c4 | sqlite | hf | tokens | retail | maven | django | ruff | xarray. GRAPH: frozen name from check or absolute .json file.
record: c4 | sqlite | hf | tokens | retail | maven (controlled, on A). Strategies: explore-bpo | explore-tvcache | explore-patr.
sample: 8 tasks excluding Ruff with branch-bpo 8, branch-tvcache 8 or branch-patr 4 (online).
        rollout-bpo 8 | rollout-tvcache 8 | rollout-patr 4 use independent shell commands on A (EPCC deepseek-v4-flash high, no token or trajectory budget).
        Register the batch above upstream/ first. One graph at a time, up to four requests including retries.
        Freezing requires all 24 samples. The clear build requires approved offline rollout inputs.
        Only branch policies accept --model gpt-6.1-sol (GPT only, no model fallback).
        8 tasks excluding Ruff with agent-bpo 8, agent-tvcache 4 or agent-patr 2 (online).
Legacy sample: django | ruff (online). record: hf | c4 | sqlite (controlled, on A). Strategies: bpo | tvcache | patr. C4 also accepts bpo-release.
First restores, Xarray or Ruff: --wait zero --cap 30.5 --trace-fork --first-wave. Xarray sibling probe: --trace-readers --first-wave.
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
    kvm-probe) [[ $# == 1 && ( $1 == stock || $1 == patched ) ]] || invalid
        exec "${py[@]}" -m evaluation.setup.kvm_probe "$1" ;;
    test) [[ $# == 0 ]] || invalid
        exec "${py[@]}" -m pytest -q -p no:cacheprovider \
            evaluation/workloads/tests/test_entrypoint.py evaluation/workloads/tests/test_explore*.py \
            evaluation/workloads/tests/test_agent*.py evaluation/workloads/tests/test_codex*.py evaluation/workloads/tests/test_flash*.py evaluation/workloads/tests/test_branch*.py \
            evaluation/workloads/tests/test_offline_trie.py evaluation/workloads/tests/test_rollout*.py evaluation/checkpoint/tests/test_checkpoint_run.py ;;
    check) [[ $# == 0 ]] || invalid
        exec "${py[@]}" - <<'PY'
from evaluation.workloads.runner.run import check_inputs, read_graph
from evaluation.workloads.runner.policy import DELIVERY, SMOKE
from evaluation.workloads.runner.policy import AGENT_CAPS, AGENT_DIR, BRANCH_CAPS, BRANCH_DIR, BRANCH_GPT_DIR, EXPLORATION, EXPLORE_CAPS
from evaluation.workloads.agent_provider import BRANCH_MODEL, DEFAULT_MODEL
from evaluation.checkpoint.run import check_fragments

check_inputs()
check_inputs(EXPLORATION, EXPLORE_CAPS)
check_inputs(AGENT_DIR, AGENT_CAPS)
check_inputs(BRANCH_DIR, BRANCH_CAPS, model=BRANCH_MODEL)
print("branch-gpt")
check_inputs(BRANCH_GPT_DIR, BRANCH_CAPS, model=DEFAULT_MODEL)
for graph in (SMOKE, DELIVERY):
    print(graph.stem, read_graph(graph)["digest"], "12 GiB")
check_fragments()
PY
        ;;
esac
[[ ${1:-} = /* ]] || invalid
root=$1
target="$root/target.json"
shift
case "$stage" in
    main-report) [[ $# -ge 1 ]] || invalid
        for batch in "$@"; do [[ $batch = /* ]] || invalid; done
        exec "${py[@]}" -m evaluation.workloads.runner.main_report "$root" "$@" ;;
    view) [[ $root == *.html && ( $# == 0 || ( $# == 1 && $1 =~ ^--(branch|branch-gpt|agent|legacy)$ ) ) ]] || invalid
        exec "${py[@]}" -m evaluation.workloads.view "$root" "$@" ;;
    init)
        guest=
        if [[ ${1:-} == --guest ]]; then
            [[ ${2:-} == 1x4096 || ${2:-} == 2x768 ]] || invalid
            guest=$2
            shift 2
        fi
        [[ $# == 0 || ( $# == 1 && ( $1 == --late-binding || $1 == --standard-sequential ) ) ||
             ( $# == 2 && $1 == --versions && $2 =~ ^(off|discard|defer|reuse)$ ) ||
             ( $# == 2 && $1 == --host-source && $2 =~ ^(on|off)$ ) ||
             ( ( $# == 1 || ( $# == 2 && $2 == buffered ) ) && $1 =~ ^--standard-(sparse|ahead|report|combined|local|keyboard|publish|base|window|tuned|lean|quick|swift|slim|holes|placement|handoff|handoff-placement|wake|indexed|firstread|bulk|readahead|stream|demand|readaround|clear)$ ) ||
             ( $# == 3 && $1 =~ ^--standard-(handoff|wake|indexed|firstread|bulk|readahead|stream|demand|readaround|clear)$ && $2 == buffered && $3 == --guest-expedited ) ||
             ( $# == 2 && $1 == --standard-kvm && $2 =~ ^(off|hints|read|mmap|both)$ ) ||
             ( $# == 2 && $1 == --standard-restore && $2 =~ ^(read|mmap|both)$ ) ||
             ( $# == 2 && $1 == --standard-cold && $2 =~ ^(file|near)$ ) ||
             ( $# == 2 && $1 == --standard-fast && $2 =~ ^(lookup|stream|restore|fastlookup|faststream|full)$ ) ]] || invalid
        exec "${py[@]}" - "$root" "${2:-}" "${1:-}" "${3:-}" "$guest" <<'PY'
import json, sys
from pathlib import Path
from evaluation.workloads.runner.backends import AHEAD_BUILD, COMBINED_BUILD, COMBINED_BUILDS, TUNING, REPORT_BUILD, SPARSE_BUILD, COLD_BUILD, FAST_BUILD, HOST_BUILD, LATE_BUILD, RESTORE_BUILD, SEQUENTIAL_BUILD, STANDARD_BUILD, STANDARD_VMM, VERSION_BUILD
root = Path(sys.argv[1]).resolve()
mode, flag, expedited, guest = sys.argv[2:]
ordered = {"--standard-restore": RESTORE_BUILD, "--standard-cold": COLD_BUILD, "--standard-fast": FAST_BUILD}
new = {"--standard-sequential": SEQUENTIAL_BUILD, "--standard-sparse": SPARSE_BUILD, "--standard-ahead": AHEAD_BUILD,
       "--standard-report": REPORT_BUILD, "--standard-combined": COMBINED_BUILD}
new.update({"--standard-" + name: "standard-kvm-" + name for name in TUNING})
if flag in new:
    build = new[flag]
    options = dict(host_source="off", standard_prefault="ahead" if build in (AHEAD_BUILD, *COMBINED_BUILDS) else "fastlookup",
                   restore_order="longest")
    if mode == "buffered":
        options["ram_lower"] = mode
        if expedited:
            options["guest_expedited"] = True
elif flag in ordered:
    build = ordered[flag]
    options = dict(host_source="off", standard_prefault=mode, restore_order="longest")
elif flag == "--standard-kvm":
    build = STANDARD_VMM if mode == "hints" else STANDARD_BUILD
    options = dict(host_source="off", standard_prefault=mode)
elif flag == "--host-source":
    build, options = HOST_BUILD, dict(host_source=mode)
elif flag == "--versions":
    build, options = VERSION_BUILD, dict(version_mode=mode)
else:
    build, options = (LATE_BUILD if flag == "--late-binding" else "opt19-next"), {}
if guest:
    cpu, memory = map(int, guest.split('x'))
    options.update(replay_guest_mib=memory, replay_vcpus=cpu)
root.mkdir(mode=0o750, parents=True, exist_ok=False)
with (root / "target.json").open("x") as f:
    json.dump(dict(regctl_config=str(Path("IDAX_sandbox/runtime/regctl.json").resolve()),
                   runtime_root=str(root / "runtime"), image_cache_root=str(root / "prepared-caches"),
                   drop_host_caches=False, require_prepared=True, images={}, fair=True,
                   branching_zero=True, optimization_build=build, **options), f, indent=2)
PY
        ;;
    inputs) [[ $# == 0 && -f $target ]] || invalid
        exec bash evaluation/workloads/prepare_inputs.sh "$root/input" ;;
    repeat) [[ $# == 1 && $1 = /* && -f $target ]] || invalid
        exec "${py[@]}" - "$root" "$1" <<'PY'
from pathlib import Path
import sys
from evaluation.workloads.runner.host import repeat
repeat(Path(sys.argv[1]), Path(sys.argv[2]))
PY
        ;;
    prepare)
        arms=${1:-ACM}
        shift || :
        [[ $arms =~ ^[ASMC]+$ ]] || invalid
        if [[ $# == 0 ]]; then set -- django ruff; fi
        "${py[@]}" -c 'import sys; from evaluation.workloads.inputs import NAMES; sys.exit(not set(sys.argv[1:]) <= NAMES.keys())' "$@" || invalid
        exec "${as_root[@]}" evaluation.workloads.runner.host "$target" "$arms" "$@" ;;
    validate) [[ $# == 0 ]] || invalid
        exec "${as_root[@]}" evaluation.workloads.validate "$target" "$root/validation" django ruff ;;
    sample)
        if [[ $# == 3 && $2 =~ ^rollout-(bpo|tvcache|patr)$ ]]; then
            [[ -n ${EPCC_API_KEY:-} ]] || invalid
            unset DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
            login=()
            if (( EUID )); then login=(sudo -n --preserve-env=EPCC_API_KEY,HTTPS_PROXY,NO_PROXY); fi
            exec "${login[@]}" "${py[@]}" -E -m evaluation.workloads.runner.run \
                "$target" "$1" "$root/sample/$1-$2" --sample "$2" --size "$3" --arm A
        fi
        [[ -n ${EPCC_API_KEY:-} && ( $# == 3 || ( $# == 5 && $2 =~ ^branch-(bpo|tvcache|patr)$ &&
                $4 == --model && $5 == gpt-6.1-sol ) ) ]] || invalid
        [[ $1 =~ ^(django|ruff)$ || ( $1 =~ ^(c4|maven|hf|tokens|retail|sqlite|xarray)$ && $2 =~ ^(branch|agent|rollout)-(bpo|patr|tvcache)$ ) ]] || invalid
        exec sudo -n --preserve-env=EPCC_API_KEY "${py[@]}" -m evaluation.workloads.runner.run \
            "$target" "$1" "$root/sample/$1-$2" --sample "$2" --size "$3" --arm A "${@:4}" ;;
    record) [[ $# == 2 ]] || invalid
        "${py[@]}" -c 'import sys; from evaluation.workloads.runner.policy import recordable; sys.exit(not recordable(*sys.argv[1:]))' "$@" || invalid
        exec "${as_root[@]}" evaluation.workloads.runner.run \
            "$target" "$1" "$root/record/$1-$2" --record "$2" --arm A --wait zero ;;
    derive) [[ $# == 0 ]] || invalid
        exec "${py[@]}" -m evaluation.workloads.derive "$root" ;;
    rollout)
        [[ ( $# == 1 && $1 =~ ^(register|probe|sample)$ ) || ( $# == 2 && $1 == audit && $2 = /* ) ]] || invalid
        unset DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
        auth=()
        if [[ $1 == probe || $1 == sample ]]; then
            [[ -n ${EPCC_API_KEY:-} ]] || invalid
            auth=(--preserve-env=EPCC_API_KEY,HTTPS_PROXY,NO_PROXY)
        else
            unset EPCC_API_KEY
        fi
        exec sudo -n "${auth[@]}" "${py[@]}" -E -m improvements.rollouts.scripts.collect "$root" "$1" "${@:2}" ;;
    freeze) [[ $# == 1 && $1 = /* ]] || invalid
        if [[ $root == */upstream/sample ]]; then
            base=${root%/upstream/sample}
            [[ $1 == "$base/frozen" ]] || invalid
            unset EPCC_API_KEY DEEPSEEK_API_KEY OPENAI_API_KEY CODEX_API_KEY
            exec "${as_root[@]}" improvements.rollouts.scripts.collect "$base" freeze
        fi
        exec "${as_root[@]}" evaluation.workloads.portable "$root" "$1" ;;
    catalog) [[ $# == 0 || ( $# == 1 && $1 =~ ^--(agent|branch|branch-gpt)$ ) ]] || invalid
        exec "${py[@]}" - "$root" "${1:-}" <<'PYTHON'
import sys
from pathlib import Path
from evaluation.workloads.agent_provider import BRANCH_MODEL, DEFAULT_MODEL
from evaluation.workloads.runner.policy import AGENT_CAPS, BRANCH_CAPS, EXPLORE_CAPS
from evaluation.workloads.runner.run import catalog
caps, model = {
    "": (EXPLORE_CAPS, None),
    "--agent": (AGENT_CAPS, None),
    "--branch": (BRANCH_CAPS, BRANCH_MODEL),
    "--branch-gpt": (BRANCH_CAPS, DEFAULT_MODEL),
}[sys.argv[2]]
catalog(Path(sys.argv[1]), caps, model=model)
PYTHON
        ;;
    replay) [[ $# -ge 2 ]] || invalid
        graph=$1
        arm=$2
        shift 2
        case "$graph" in
            /*.json) ;;
            *) graph=$("${py[@]}" -c 'import sys; from evaluation.workloads.runner.policy import graph_path; print(graph_path(sys.argv[1]))' "$graph") || invalid ;;
        esac
        task=$("${py[@]}" -c 'import json,sys; print(json.load(open(sys.argv[1]))["task"])' "$graph")
        exec "${as_root[@]}" evaluation.workloads.runner.run "$target" "$task" \
            "$root/replay/$(basename "$graph" .json)/$arm" --replay "$graph" --arm "$arm" "$@" ;;
    diagnose) [[ $# == 2 ]] || invalid
        case "$1/$2" in django/W|django/T|django/fault|ruff/W|ruff/B|ruff/TB) ;; *) invalid ;; esac
        exec "${as_root[@]}" evaluation.checkpoint.run "$root" diagnostic "$1" "$2" ;;
    late) [[ $# == 1 && $1 =~ ^(off|copy|bind|reject|truncate)$ ]] || invalid
        exec "${as_root[@]}" evaluation.checkpoint.run "$root" late django "$1" ;;
    ownership) [[ $# == 1 && ( $1 == django || $1 == ruff ) ]] || invalid
        exec "${as_root[@]}" evaluation.checkpoint.run "$root" ownership "$1" W ;;
    lifecycle) [[ $# == 1 && ( $1 == django || $1 == ruff ) ]] || invalid
        exec "${as_root[@]}" evaluation.checkpoint.run "$root" lifecycle "$1" C ;;
    edges-report|retained-report)
        [[ $# == 2 && $1 = /* && $2 = /* ]] || invalid
        if [[ $stage == edges-report ]]; then
            exec "${py[@]}" -m evaluation.checkpoint.edges "$root" "$@"
        fi
        exec "${py[@]}" -m evaluation.workloads.runner.retained "$root" "$@" ;;
    layout-report|content-report|writer-report|branch-report)
        [[ ${1:-} = /* ]] || invalid
        if [[ $stage == branch-report ]]; then
            [[ $# -ge 2 ]] || invalid
        else
            [[ $# == 1 ]] || invalid
        fi
        module=${stage/-/_}
        if [[ $stage == layout-report ]]; then module=layout; fi
        exec "${py[@]}" -m "evaluation.checkpoint.$module" "$root" "$@" ;;
    file-build) [[ $# == 0 && -f $target && ! -e $root/fixture ]] || invalid
        source IDAX_sandbox/scripts/env.sh
        "${py[@]}" - "$target" <<'PY'
import json, sys
from pathlib import Path
from evaluation.workloads.runner.backends import IDAX, STANDARD_BUILDS
from evaluation.workloads.runner.vm.target import resolve_target
from evaluation.setup.next_build import file_rq
target = json.loads(Path(sys.argv[1]).read_bytes())
if target.get("optimization_build") in STANDARD_BUILDS:
    from evaluation.checkpoint.files.run import diagnostic_module
    diagnostic_module(resolve_target(IDAX, target))
else:
    file_rq()
PY
        gcc -O2 -Wall -Werror -static -s evaluation/checkpoint/files/fixture.c -lcrypto -o "$root/fixture" ;;
    file-io) [[ $# == 3 && -f $target && -x $root/fixture && $3 =~ ^[a-zA-Z0-9_-]+$ ]] || invalid
        case "$1/$2" in
            time-pread/A|time-mmap/A|time-shuffle/A|time-write/[AC]|time-random/[AC]) ;;
            gate/C|refault/C|ept/C|ept-held/C|ept-n/C|time-pread/C|time-mmap/C|time-shuffle/C|main/C|requests/C|holes/C|small/[CMS]|ranges/C|cap2/C|cap8/C|cap32/C|coverage/C) ;;
            *) invalid ;;
        esac
        exec "${as_root[@]}" evaluation.checkpoint.files.run "$root" "$@" ;;
    file-pmem) [[ $# -ge 2 && -f $target && -x $root/fixture && $1 =~ ^[a-zA-Z0-9_-]+$ ]] || invalid
        for trial in "${@:2}"; do
            [[ $trial =~ ^((page|partial|open)-(4|64|512)|cap(2|8|32))$ ]] || invalid
        done
        exec "${as_root[@]}" evaluation.checkpoint.files.pmem "$root" "$@" ;;
    ownership-report) [[ $# == 1 && $1 = /* ]] || invalid
        exec "${as_root[@]}" evaluation.checkpoint.ownership_report "$root" "$1" ;;
    suite) [[ $# == 0 ]] || invalid
        exec "${as_root[@]}" evaluation.checkpoint.suite "$root" ;;
    report) [[ $# -ge 1 && $1 = /* ]] || invalid
        exec "${as_root[@]}" evaluation.checkpoint.report "$root" --dest "$@" ;;
    behavior) [[ $# == 1 && $1 = /* ]] || invalid
        exec "${as_root[@]}" evaluation.checkpoint.behavior "$root" "$1" ;;
    *) invalid ;;
esac
