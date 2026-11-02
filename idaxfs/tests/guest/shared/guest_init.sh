#!/bin/bash
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
mountpoint -q /dev || mount -t devtmpfs devtmpfs /dev
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mkdir -p /run /host /trace /sys/kernel/debug
mount -t tmpfs tmpfs /run
mount -o remount,rw /
mount -t tracefs tracefs /trace
mount -t debugfs debugfs /sys/kernel/debug
if mountpoint -q /host || mount -t 9p -o trans=virtio,version=9p2000.L,ro host /host; then
    python3 /host/tests/guest/shared/guest_test.py
    if [[ $? == 0 ]]; then echo A9_GUEST_PASS; else echo A9_GUEST_FAIL; fi
else
    echo A9_GUEST_FAIL_SHARE
fi
sync
/bin/busybox poweroff -f
