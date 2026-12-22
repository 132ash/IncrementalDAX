#!/bin/bash
set -eu
[[ $$ == 1 && $(uname -r) == 6.19.9-stock-l1 ]]
function export_results {
    local rc=$?
    trap - EXIT
    echo L1_EXIT="$rc"
    set +e
    mkdir -p /out/receipts
    cd /batch || /bin/busybox poweroff -f
    for i in *.json fixture lifecycle files; do
        if [[ -e $i ]]; then cp -r "$i" /out/receipts/; fi
    done
    for p in prepared-caches/idax-full/*/; do
        if [[ -d $p ]]; then
            for f in host-source.jsonl preparation-cleanup.json flush-audits.json; do
                [[ ! -e "$p/$f" ]] || cp "$p/$f" /out/receipts/
            done
        fi
    done
    if [[ $rc != 0 ]]; then
        for f in prepared-caches/idax-full/*/server.log runtime/idax-full/*/server.log; do
            if [[ -f $f ]]; then tail -25 "$f" >> /out/failure.log; fi
        done
    fi
    ls -d /sys/block/ublkb* /sys/kernel/tracing/instances/h0-* /sys/fs/cgroup/asb-* 2>/dev/null >/out/remaining
    cat /proc/sys/kernel/random/boot_id >/out/final-boot
    echo "$rc" >/out/exit
    sync
    /bin/busybox poweroff -f
}
trap export_results EXIT
build=unpatched-host
policy=(--host-source off)
if [[ -f /candidate ]]; then
    read -r mode < /candidate
    case "$mode" in
        read|mmap|both) build=standard-kvm; policy=(--standard-kvm "$mode") ;;
        restore-read|restore-mmap|restore-both)
            build=standard-kvm-restore; policy=(--standard-restore "${mode#restore-}") ;;
        fast-lookup|fast-stream|fast-restore|fast-fastlookup|fast-faststream|fast-full)
            build=standard-kvm-fast; policy=(--standard-fast "${mode#fast-}") ;;
        *) exit 2 ;;
    esac
fi
python3 -Bu - "$build" <<'PY'
import json
import sys
from hashlib import sha256
from pathlib import Path
from IDAX_sandbox.scripts.build_manifest import artifacts, build_identity, load_manifest
root=Path('IDAX_sandbox/build',sys.argv[1],'integrated').resolve()
path=root/'build-manifest.json'
m=json.loads(path.read_bytes())
if sys.argv[1] != 'unpatched-host':
    if sha256((root/'file_rq.ko').read_bytes()).hexdigest() != m['standard_kvm']['file_rq_sha256']:
        raise ValueError('L1 guest probe mismatch')
m['artifacts']=artifacts(root,'integrated')
if build_identity(m)!=m['build_id']:
    raise ValueError('L1 build identity changed')
path.write_text(json.dumps(m))
print(load_manifest(path,'integrated',verify=True)['build_id'])
PY
python3 -Bu - <<'PY' &
import socketserver
import runpy
RegistryProxy = runpy.run_path('IDAX_sandbox/scripts/lab-guest.py')['RegistryProxy']
socketserver.ThreadingTCPServer(('127.0.0.1',15000), RegistryProxy).serve_forever()
PY
evaluation/run.sh init /batch "${policy[@]}"
cp /fixture /batch/
function diagnostic {
    local label=$1
    shift
    python3 -Bu improvements/unpatched-host/scripts/trace.py "/batch/$label-trace.json" python3 -Bu -m "$@"
}
diagnostic prepare evaluation.workloads.runner.host /batch/target.json C django
if [[ $build == unpatched-host ]]; then
    diagnostic lifecycle evaluation.checkpoint.run /batch lifecycle django C
fi
diagnostic file-io evaluation.file_io.run /batch gate C gate
diagnostic ref1 evaluation.file_io.run /batch refault C ref1
