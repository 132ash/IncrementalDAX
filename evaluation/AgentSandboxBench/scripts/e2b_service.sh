#!/bin/bash
# Run inside unshare -mnpf --mount-proc --kill-child --propagation private.
set -eu
w=$1; group=$2; rundir=$3
unset HTTP_PROXY HTTPS_PROXY http_proxy https_proxy ALL_PROXY all_proxy
echo 0 > "$group/controller/cgroup.procs"
mount --bind "$group" /sys/fs/cgroup
mount --bind "$rundir" /run
ip link set lo up
ip link add eth0 type dummy
ip addr add 192.0.2.33/24 dev eth0
ip link set eth0 up
ip route add default via 192.0.2.254 dev eth0
sysctl -qw net.ipv4.ip_forward=1
export NODE_ID=asb-e2b NODE_IP=127.0.0.1 DEPLOYMENT_ENVIRONMENT=local
export HOME="$w/home" TMPDIR="$w/tmp" SANDBOX_DIR="$w/vm" ORCHESTRATOR_BASE_PATH="$w/orchestrator"
export ORCHESTRATOR_LOCK_PATH="$w/orchestrator/lock" NBD_POOL_SIZE=16 DISABLE_STARTUP_RECLAIM=true
export HOST_KERNELS_DIR="$w/fc-assets/kernels" HOST_BUSYBOX_DIR="$w/fc-assets/busybox" FIRECRACKER_VERSIONS_DIR="$w/fc-assets/firecrackers" HOST_ENVD_PATH="$w/bin/envd-static"
export TEMPLATE_STORAGE_URL="file://$w/templates" BUILD_CACHE_STORAGE_URL="file://$w/build-cache" SHARED_CHUNK_CACHE_PATH="$w/chunk-cache"
exec "$w/bin/orchestrator"
