#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
[[ "$IDAX_BUILD_FLAVOR" == integrated ]] || { echo "Requires the integrated build." >&2; exit 2; }
kernel_tree="$IDAX_SANDBOX_ROOT/vendor/linux"
kernel_output="$IDAX_BUILD_ROOT/kernel-host"
mkdir -p "$kernel_output"
cp "$IDAX_SANDBOX_ROOT/config/host-base.config" "$kernel_output/.config"
for option in KVM KVM_INTEL BLK_DEV_UBLK TUN VETH BRIDGE BRIDGE_NETFILTER NET_NS \
    NF_TABLES NF_TABLES_INET NF_TABLES_NETDEV NF_CONNTRACK NF_NAT NFT_CT NFT_NAT \
    NFT_MASQ NFT_REDIR NFT_LOG NFT_FIB NFT_FIB_INET NFT_FIB_IPV4 NFT_FIB_IPV6 \
    NFT_REJECT NFT_REJECT_INET NFT_REJECT_IPV4 NFT_REJECT_IPV6 NFT_COUNTER \
    NETFILTER_XTABLES NETFILTER_XTABLES_LEGACY IP_NF_IPTABLES IP_NF_IPTABLES_LEGACY \
    NETFILTER_XT_MARK NETFILTER_XT_TARGET_MASQUERADE NETFILTER_XT_MATCH_ADDRTYPE \
    IP_NF_FILTER IP_NF_TARGET_REJECT IP_NF_TARGET_MASQUERADE IP_NF_TARGET_REDIRECT \
    NETFILTER_XT_MATCH_CONNTRACK NETFILTER_XT_MATCH_COMMENT NETFILTER_XT_MATCH_LIMIT \
    NETFILTER_XT_MATCH_MULTIPORT NETFILTER_XT_MATCH_TCPUDP NETFILTER_XT_TARGET_CHECKSUM \
    IP_NF_NAT IP_NF_MANGLE IP_NF_RAW CGROUPS MEMCG CGROUP_PIDS \
    CGROUP_BPF BPF_SYSCALL PSI; do
    "$kernel_tree/scripts/config" --file "$kernel_output/.config" --enable "$option"
done
"$kernel_tree/scripts/config" --file "$kernel_output/.config" --set-str LOCALVERSION '-idax-firecracker-host'
make -s -C "$kernel_tree" O="$kernel_output" olddefconfig
make -s -C "$kernel_tree" O="$kernel_output" -j"${IDAX_BUILD_JOBS:-16}" bzImage
cp "$kernel_output/.config" "$IDAX_BUILD_ROOT/host.config"
