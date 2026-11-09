#!/bin/bash
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
mountpoint -q /dev || mount -t devtmpfs devtmpfs /dev
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mkdir -p /run /sys/kernel/debug
mount -t tmpfs tmpfs /run
mkdir -p /dev/shm
mount -t tmpfs tmpfs /dev/shm
mount -o remount,rw /
mount -t debugfs debugfs /sys/kernel/debug
python3 /host/benchmarks/guest/guest.py
if [[ $? == 0 ]]; then echo CMP_GUEST_PASS; else echo CMP_GUEST_FAIL; fi
sync
/bin/busybox poweroff -f
