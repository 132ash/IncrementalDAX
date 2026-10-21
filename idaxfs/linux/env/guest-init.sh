#!/bin/bash
# Minimal guest init: avoids modifying host services or requiring cloud-init.
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
mountpoint -q /dev || mount -t devtmpfs devtmpfs /dev
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mkdir -p /dev/pts /run /host /test /scratch /trace /mnt
mount -t devpts devpts /dev/pts
mount -t tmpfs tmpfs /run
mount -o remount,rw /
mount -t tracefs tracefs /trace
mount -t debugfs debugfs /sys/kernel/debug
ip link set lo up
interface=$(ls /sys/class/net | grep -v '^lo$' | head -1)
if [[ -n "$interface" ]]; then
    ip link set "$interface" up
    ip addr add 10.0.2.15/24 dev "$interface"
    ip route add default via 10.0.2.2
fi
echo 'nameserver 10.0.2.3' > /etc/resolv.conf
if ! mount -t 9p -o trans=virtio,version=9p2000.L,ro host /host; then
    echo GUEST_ENV_FAIL_HOST_SHARE
    /bin/busybox poweroff -f
fi
if grep -q 'dax.interactive=1' /proc/cmdline; then
    echo 'Interactive test guest. Host files are read-only at /host.'
    /bin/bash
else
    /bin/bash /host/linux/env/guest-check.sh
    result=$?
    if [[ $result == 0 ]]; then echo GUEST_ENV_PASS; else echo GUEST_ENV_FAIL; fi
fi
sync
/bin/busybox poweroff -f
