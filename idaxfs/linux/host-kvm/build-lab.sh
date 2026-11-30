#!/usr/bin/env bash
# Owned nested KVM host: source-neighbor prefetch plus read-only file THP.
set -euo pipefail
source "$(dirname "$0")/../../env.sh"
python3 linux/idax/prepare.py
lab_output="$DAX_WORK/build/kernel-native-host"
mkdir -p "$lab_output"
if [[ ! -e "$lab_output/.config" ]]; then
    cp build/kernel-basic/.config "$lab_output/.config"
fi
lab_config="$DAX_KERNEL/scripts/config"
for option in KVM KVM_INTEL BLK_DEV_UBLK TRANSPARENT_HUGEPAGE READ_ONLY_THP_FOR_FS HIST_TRIGGERS IKCONFIG IKCONFIG_PROC MEMCG PSI PROC_CHILDREN; do
    "$lab_config" --file "$lab_output/.config" --enable "$option"
done
"$lab_config" --file "$lab_output/.config" --disable PSI_DEFAULT_DISABLED
"$lab_config" --file "$lab_output/.config" --set-str LOCALVERSION '-idax-native-host'
make -C "$DAX_KERNEL" O="$lab_output" olddefconfig
make -C "$DAX_KERNEL" O="$lab_output" -j"${DAX_BUILD_JOBS:-16}" bzImage
