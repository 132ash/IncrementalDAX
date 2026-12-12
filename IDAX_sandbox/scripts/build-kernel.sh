#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
[[ "$IDAX_BUILD_FLAVOR" == integrated ]] || { echo "Requires the integrated build." >&2; exit 2; }
kernel_tree="$IDAX_SANDBOX_ROOT/vendor/linux"
kernel_output="$IDAX_BUILD_ROOT/kernel"
test -f "$kernel_tree/Makefile"
test "$(make -s -C "$kernel_tree" kernelversion)" = 6.19.9
mkdir -p "$kernel_output"
cp "$IDAX_SANDBOX_ROOT/config/guest-base.config" "$kernel_output/.config"
"$kernel_tree/scripts/kconfig/merge_config.sh" -m -O "$kernel_output" \
    "$kernel_output/.config" "$IDAX_SANDBOX_ROOT/config/guest.config" "$IDAX_SANDBOX_ROOT/config/guest-asb.config"
make -s -C "$kernel_tree" O="$kernel_output" olddefconfig
for option in VIRTIO_MMIO VIRTIO_VSOCKETS SERIAL_8250_CONSOLE EXT4_FS \
    VIRTIO_BALLOON PAGE_REPORTING IP_PNP DEVTMPFS_MOUNT IDAX DAMON_RECLAIM; do
    rg -qx "CONFIG_${option}=y" "$kernel_output/.config"
done
make -s -C "$kernel_tree" O="$kernel_output" -j"${IDAX_BUILD_JOBS:-16}" vmlinux bzImage
cp "$kernel_output/.config" "$IDAX_BUILD_ROOT/guest.config"
make -s -C "$kernel_tree" O="$kernel_output" kernelrelease
