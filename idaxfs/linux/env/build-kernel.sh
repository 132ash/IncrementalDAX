#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/../../env.sh"
python3 linux/idax/prepare.py
profile=${1:-basic}
case "$profile" in basic|kasan|kcsan|kcsan-strict) ;; *) echo 'profile: basic | kasan | kcsan | kcsan-strict' >&2; exit 2;; esac
output="$DAX_WORK/build/kernel-$profile"
mkdir -p "$output" "$DAX_WORK/results/environment"
if [[ ! -e "$output/.configured" ]]; then
    make -C "$DAX_KERNEL" O="$output" x86_64_defconfig
    config="$DAX_KERNEL/scripts/config"
    # A small guest kernel. Boot, ext4, network, DAX and tracing are built in.
    for option in DRM SOUND SND WLAN WIRELESS BT USB_SUPPORT MEDIA_SUPPORT \
        DEBUG_INFO DEBUG_INFO_DWARF_TOOLCHAIN_DEFAULT DEBUG_INFO_BTF \
        KASAN KCSAN PROVE_LOCKING LOCALVERSION_AUTO; do
        "$config" --file "$output/.config" --disable "$option"
    done
    for option in BLK_DEV_INITRD DEVTMPFS DEVTMPFS_MOUNT PCI VIRTIO VIRTIO_PCI \
        VIRTIO_BLK VIRTIO_NET VIRTIO_CONSOLE VIRTIO_PMEM MEMORY_HOTPLUG MEMORY_HOTREMOVE \
        ZONE_DEVICE LIBNVDIMM BLK_DEV_PMEM ND_PFN NVDIMM_PFN DAX FS_DAX \
        EXT4_FS EXT4_FS_POSIX_ACL EXT4_FS_SECURITY JBD2 BLK_DEV_DM \
        PROC_FS SYSFS TMPFS TMPFS_POSIX_ACL SERIAL_8250 SERIAL_8250_CONSOLE \
        DEBUG_FS FTRACE FUNCTION_TRACER KPROBES KPROBE_EVENTS KALLSYMS \
        NETWORK_FILESYSTEMS NET_9P NET_9P_VIRTIO 9P_FS 9P_FS_POSIX_ACL \
        IKCONFIG IKCONFIG_PROC MAGIC_SYSRQ CONFIGFS_FS; do
        "$config" --file "$output/.config" --enable "$option"
    done
    "$config" --file "$output/.config" --set-str LOCALVERSION "-incremental-dax-$profile"
    if [[ "$profile" != basic ]]; then
        for option in DEBUG_KERNEL DEBUG_VM FAULT_INJECTION FAULT_INJECTION_DEBUG_FS \
            FAILSLAB FAIL_PAGE_ALLOC FAIL_MAKE_REQUEST; do
            "$config" --file "$output/.config" --enable "$option"
        done
    fi
    if [[ "$profile" == kasan ]]; then
        for option in KASAN KASAN_GENERIC KASAN_INLINE PROVE_LOCKING; do
            "$config" --file "$output/.config" --enable "$option"
        done
    elif [[ "$profile" == kcsan* ]]; then
        "$config" --file "$output/.config" --enable KCSAN
        "$config" --file "$output/.config" --disable KCSAN_STRICT
        if [[ "$profile" == kcsan-strict ]]; then
            "$config" --file "$output/.config" --enable KCSAN_STRICT
        fi
    fi
    make -C "$DAX_KERNEL" O="$output" olddefconfig
    for option in VIRTIO_PMEM FS_DAX EXT4_FS VIRTIO_BLK VIRTIO_NET BLK_DEV_DM FUNCTION_TRACER; do
        if ! grep -qx "CONFIG_${option}=y" "$output/.config"; then
            echo "Missing required built-in config: $option" >&2; exit 1
        fi
    done
    if [[ "$profile" != basic ]]; then
        sanitizer=${profile%%-*}
        grep -qx "CONFIG_${sanitizer^^}=y" "$output/.config"
    fi
    touch "$output/.configured"
fi
# Native checkpoint returns file-cache pages to the buddy allocator. Reporting
# releases their host RAM in both the filesystem and OverlayBD experiments.
for option in VIRTIO_BALLOON PAGE_REPORTING PROC_CHILDREN; do
    "$DAX_KERNEL/scripts/config" --file "$output/.config" --enable "$option"
done
make -s -C "$DAX_KERNEL" O="$output" olddefconfig
make -C "$DAX_KERNEL" O="$output" -j"${DAX_BUILD_JOBS:-8}" bzImage
make -s -C "$DAX_KERNEL" O="$output" kernelrelease > "$output/release.txt"
cp "$output/.config" "$DAX_WORK/results/environment/kernel-$profile.config"
echo "Kernel ready: $output/arch/x86/boot/bzImage"
