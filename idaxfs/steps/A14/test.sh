#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/../../env.sh"
profiles=("$@")
if [[ $# == 0 ]]; then profiles=(basic kasan kcsan); fi
for profile in "${profiles[@]}"; do
    case "$profile" in basic|kasan|kcsan) ;; *) echo "Unknown profile: $profile" >&2; exit 2;; esac
done
output="$DAX_WORK/steps/A14/validation/run-$(date -u +%Y%m%dT%H%M%S)-$$"
mkdir -p "$output"
echo "A14 validation: $output"
python3 linux/idax/prepare.py > "$output/prepare.log" 2>&1
bash linux/qemu/build.sh > "$output/qemu-build.log" 2>&1
cargo build --features overlaybd --bins > "$output/build.log" 2>&1
cargo test --features overlaybd > "$output/core.log" 2>&1
cargo test --manifest-path ../baselines/AgentENV/storage/overlaybd/Cargo.toml \
    --no-default-features --lib lsmt:: > "$output/overlaybd.log" 2>&1
python3 performance/01-incremental-checkpoint/scripts/test_runtime.py > "$output/python.log" 2>&1
python3 steps/A14/prototype.py --validation-dir "$output/prototype" | tee "$output/prototype.log"
for profile in "${profiles[@]}"; do
    bash linux/env/build-kernel.sh "$profile" > "$output/kernel-$profile.log" 2>&1
    extra=()
    if [[ "$profile" == basic ]]; then extra=(--stress); fi
    python3 steps/A14/run.py --profile "$profile" --validation-dir "$output" "${extra[@]}" \
        | tee "$output/$profile-host.log"
    if [[ "$profile" == basic ]]; then
        source_run=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["work"])' "$output/basic-summary.json")
        python3 steps/A14/sharing.py "$source_run" --validation-dir "$output/sharing" | tee "$output/sharing.log"
        python3 steps/A14/recovery.py "$source_run" --validation-dir "$output/recovery" | tee "$output/recovery.log"
    fi
done
python3 -m py_compile steps/A14/*.py linux/qemu/overlaybd.py linux/qemu/staging.py
bash -n steps/A14/test.sh steps/A14/guest_init.sh
