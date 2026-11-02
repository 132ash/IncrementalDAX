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
mkdir -p /run/fault-results
mount -t 9p -o trans=virtio,version=9p2000.L reports /run/fault-results || exit 1
dmesg -n 8
python3 /host/tests/functional/fault_guest.py
if [[ $? == 0 ]]; then echo P11_FAULT_PASS; else echo P11_FAULT_FAIL; fi
/bin/busybox poweroff -f
