#!/bin/bash
set -euo pipefail
source "$(dirname "$0")/../../../env.sh"
profile=${1:-basic}
module_source="$DAX_WORK/tests/functional/metadata_check"
module_output="$DAX_WORK/build/p11-metadata-check-$profile"
kernel_output="$DAX_WORK/build/kernel-$profile"
# A bzImage-only build may not yet have the module linker script.
if [[ ! -f "$kernel_output/scripts/module.lds" ]]; then
    make -C "$DAX_KERNEL" O="$kernel_output" modules_prepare
fi
make -C "$DAX_KERNEL" O="$kernel_output" M="$module_source" MO="$module_output" \
    KBUILD_EXTRA_SYMBOLS="$kernel_output/vmlinux.symvers" modules
sha256sum "$module_output/p11_metadata_check.ko"
