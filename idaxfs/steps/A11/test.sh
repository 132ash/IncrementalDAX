#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/../../env.sh"
mkdir -p steps/A11/validation
python3 linux/idax/prepare.py
# A11 reuses the A9 VMM unchanged; ninja is incremental.
bash linux/qemu/build.sh > build/a11-qemu.log 2>&1
profiles=("$@")
if [[ $# == 0 ]]; then profiles=(basic kasan kcsan); fi
for profile in "${profiles[@]}"; do
    case "$profile" in basic|kasan|kcsan) ;; *) echo "Unknown profile: $profile" >&2; exit 2;; esac
    bash linux/env/build-kernel.sh "$profile" > "build/a11-kernel-$profile.log" 2>&1
done
cargo build --features overlaybd --bin a9-fixture > build/a11-fixture.log 2>&1
python3 -m py_compile steps/A11/run.py steps/A11/guest_test.py steps/A9/run.py linux/idax/prepare.py
bash -n steps/A11/test.sh steps/A11/guest_init.sh
for profile in "${profiles[@]}"; do
    python3 steps/A11/run.py --profile "$profile" | tee "steps/A11/validation/$profile-host.log"
done
