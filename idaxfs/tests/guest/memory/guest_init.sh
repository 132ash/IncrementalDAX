#!/bin/bash
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
mountpoint -q /dev || mount -t devtmpfs devtmpfs /dev
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mkdir -p /run /host /dev/shm
mount -t tmpfs tmpfs /run
mount -t tmpfs tmpfs /dev/shm
mount -o remount,rw /
python3 /host/tests/guest/memory/guest_test.py
if [[ $? == 0 ]]; then echo P17M_GUEST_PASS; else echo P17M_GUEST_FAIL; fi
/bin/busybox poweroff -f
