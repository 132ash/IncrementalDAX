#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
kernel_tree="$IDAX_SANDBOX_ROOT/vendor/linux"
kernel_output="$IDAX_SANDBOX_ROOT/build/kernel"
test -f "$kernel_tree/Makefile"
test "$(make -s -C "$kernel_tree" kernelversion)" = 6.19.9
mkdir -p "$kernel_output"
if [[ ! -f "$kernel_output/.config" ]]; then
    cp "$IDAX_REPO_ROOT/idaxfs/build/kernel-basic/.config" "$kernel_output/.config"
fi
"$kernel_tree/scripts/kconfig/merge_config.sh" -m -O "$kernel_output" \
    "$kernel_output/.config" "$IDAX_SANDBOX_ROOT/config/guest.config"
make -s -C "$kernel_tree" O="$kernel_output" olddefconfig
for option in VIRTIO_MMIO VIRTIO_VSOCKETS SERIAL_8250_CONSOLE EXT4_FS \
    VIRTIO_BALLOON PAGE_REPORTING IP_PNP DEVTMPFS_MOUNT; do
    rg -qx "CONFIG_${option}=y" "$kernel_output/.config"
done
make -s -C "$kernel_tree" O="$kernel_output" -j"${IDAX_BUILD_JOBS:-16}" vmlinux bzImage
cp "$kernel_output/.config" "$IDAX_SANDBOX_ROOT/results/guest.config"
make -s -C "$kernel_tree" O="$kernel_output" kernelrelease
