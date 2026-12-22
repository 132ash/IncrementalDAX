#!/bin/bash
# PID 1 in a disposable L1 only. Never run these settings on the physical host.
set -eu
[[ $$ == 1 && $(uname -r) == 6.19.9-stock-l1 ]]
export PATH=/usr/sbin:/usr/bin:/bin:/sbin HOME=/root LANG=C.UTF-8
/bin/busybox mount -t proc proc /proc
/bin/busybox mount -t sysfs sysfs /sys
/bin/busybox mount -t tmpfs tmpfs /run
/bin/busybox mount -t cgroup2 none /sys/fs/cgroup
/bin/busybox mount -t tracefs none /sys/kernel/tracing
/bin/busybox mount -t debugfs none /sys/kernel/debug
mkdir -p /dev/shm /dev/pts
/bin/busybox mount -t tmpfs tmpfs /dev/shm
/bin/busybox mount -t devpts none /dev/pts
/bin/busybox mount -t 9p -o trans=virtio,version=9p2000.L out /out
trap 'echo L1_EXIT=$?; sync; /bin/busybox poweroff -f' EXIT
cd /lab
echo '+memory +cpu +io +pids' >/sys/fs/cgroup/cgroup.subtree_control
ulimit -l unlimited
ulimit -n 65536
ip link set eth0 up
ip link set lo up
ip addr add 10.0.2.15/24 dev eth0
ip route add default via 10.0.2.2
echo 1 >/proc/sys/net/ipv4/ip_forward
cat /proc/modules > /out/modules
zcat /proc/config.gz > /out/config
cat /proc/version > /out/version
cat /sys/kernel/mm/ksm/run > /out/ksm
python3 -B improvements/unpatched-host/scripts/capabilities.py stock >/out/probe.json
cat /out/probe.json
if grep -qw probe-only /proc/cmdline; then exit 0; fi
exec /bin/bash /lab/improvements/unpatched-host/scripts/stock-run.sh
