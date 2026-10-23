#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/../../env.sh"
mkdir -p steps/A13/validation
python3 linux/idax/prepare.py
bash linux/qemu/build.sh > build/a13-qemu.log 2>&1
profiles=("$@")
if [[ $# == 0 ]]; then profiles=(basic kasan kcsan); fi
for profile in "${profiles[@]}"; do
    case "$profile" in basic|kasan|kcsan) ;; *) echo "Unknown profile: $profile" >&2; exit 2;; esac
    bash linux/env/build-kernel.sh "$profile" > "build/a13-kernel-$profile.log" 2>&1
done
cargo build --features overlaybd --bins > build/a13-bins.log 2>&1
cargo test --features overlaybd > steps/A13/validation/core-regression.log 2>&1
python3 -m py_compile steps/A13/run.py steps/A13/guest_test.py linux/qemu/publication.py
bash -n steps/A13/test.sh steps/A13/guest_init.sh
for profile in "${profiles[@]}"; do
    extra=()
    # One short isolated pressure run is sufficient; sanitizers check lifecycle.
    if [[ "$profile" == basic ]]; then extra=(--pressure); fi
    python3 steps/A13/run.py --profile "$profile" "${extra[@]}" | tee "steps/A13/validation/$profile-host.log"
done
