#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/../../env.sh"
mkdir -p steps/A12/validation
python3 linux/idax/prepare.py
# A12 reuses the A9 VMM unchanged; ninja is incremental.
bash linux/qemu/build.sh > build/a12-qemu.log 2>&1
profiles=("$@")
if [[ $# == 0 ]]; then profiles=(basic kasan kcsan); fi
for profile in "${profiles[@]}"; do
    case "$profile" in basic|kasan|kcsan) ;; *) echo "Unknown profile: $profile" >&2; exit 2;; esac
    bash linux/env/build-kernel.sh "$profile" > "build/a12-kernel-$profile.log" 2>&1
done
cargo build --features overlaybd --bins > build/a12-fixture.log 2>&1
cargo test --features overlaybd > steps/A12/validation/core-regression.log 2>&1
python3 -m py_compile steps/A12/run.py steps/A12/guest_test.py steps/A9/run.py linux/idax/prepare.py
bash -n steps/A12/test.sh steps/A12/guest_init.sh
for profile in "${profiles[@]}"; do
    python3 steps/A12/run.py --profile "$profile" | tee "steps/A12/validation/$profile-host.log"
done
