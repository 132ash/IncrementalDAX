#!/bin/bash
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
mount -t devtmpfs devtmpfs /dev
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t tmpfs tmpfs /run
mount -t cgroup2 none /sys/fs/cgroup
mkdir -p /dev/shm
mount -t tmpfs tmpfs /dev/shm
mount /dev/vdb /mnt
ulimit -l unlimited
ulimit -n 65536
ip link set eth0 up
ip link set lo up
ip addr add 10.0.2.15/24 dev eth0
ip route add default via 10.0.2.2
echo 1 >/proc/sys/net/ipv4/ip_forward
python3 /host/scripts/lab-guest.py "${1:-shared_mapping}" "${2:-}"
if [[ $? != 0 ]]; then echo IDAX_LAB_FAIL; fi
sync
/bin/busybox poweroff -f
