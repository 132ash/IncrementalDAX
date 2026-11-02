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
mount -t tracefs tracefs /sys/kernel/debug/tracing
# KCSAN stack_trace_print uses the default log level, hidden by boot's quiet.
dmesg -n 8
python3 /host/tests/functional/lifecycle_guest.py
if [[ $? == 0 ]]; then echo A14_GUEST_PASS; else echo A14_GUEST_FAIL; fi
sync
/bin/busybox poweroff -f
