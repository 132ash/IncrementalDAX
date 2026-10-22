#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/../../env.sh"
mkdir -p steps/A9/validation
python3 linux/idax/prepare.py
bash linux/qemu/build.sh > build/idax-qemu.log 2>&1
for profile in basic kasan kcsan; do
    linux/vendor/linux/scripts/config --file "build/kernel-$profile/.config" --enable IDAX
    make -C linux/vendor/linux O="$PWD/build/kernel-$profile" olddefconfig > "build/idax-config-$profile.log" 2>&1
    bash linux/env/build-kernel.sh "$profile" > "build/idax-kernel-$profile.log" 2>&1
done
cargo fmt --check
cargo test --features overlaybd > steps/A9/validation/core-regression.log 2>&1
cargo build --features overlaybd --bin a9-fixture
python3 steps/A9/run.py --profile basic --pressure | tee steps/A9/validation/basic-host.log
python3 steps/A9/run.py --profile kasan | tee steps/A9/validation/kasan-host.log
python3 steps/A9/run.py --profile kcsan | tee steps/A9/validation/kcsan-host.log
