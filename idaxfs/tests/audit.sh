#!/usr/bin/env bash
# Run all independent filesystem acceptance suites, retaining failures as well.
set -euo pipefail
source "$(dirname "$0")/../env.sh"
profiles=("$@")
if [[ $# == 0 ]]; then profiles=(basic kasan kcsan); fi
for profile in "${profiles[@]}"; do
    case "$profile" in basic|kasan|kcsan) ;; *) echo "Unknown profile: $profile" >&2; exit 2;; esac
done
output="$DAX_WORK/results/audit/run-$(date -u +%Y%m%dT%H%M%S)-$$"
mkdir -p "$output"
echo "Audit results: $output"
python3 linux/idax/prepare.py > "$output/prepare.log" 2>&1
bash linux/qemu/build.sh > "$output/qemu-build.log" 2>&1
cargo build --features overlaybd --bins > "$output/bins-build.log" 2>&1
cargo test --features overlaybd > "$output/core.log" 2>&1
failed=0
for profile in "${profiles[@]}"; do
    bash linux/env/build-kernel.sh "$profile" > "$output/kernel-$profile.log" 2>&1
    for suite in A9 A10 A11 A12 A13 A14; do
        extra=()
        if [[ ${IDAX_AUDIT_PRESSURE:-0} == 1 && "$profile" == basic && ( "$suite" == A9 || "$suite" == A13 ) ]]; then
            extra=(--pressure)
        fi
        if python3 "steps/$suite/run.py" --profile "$profile" \
                --validation-dir "$output/$suite" "${extra[@]}" > "$output/$suite-$profile.log" 2>&1; then
            echo "$suite $profile PASS"
        else
            echo "$suite $profile FAIL: $output/$suite-$profile.log"
            failed=1
        fi
    done
done
exit "$failed"
