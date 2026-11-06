#!/usr/bin/env bash
# Load the prototype for an idle KVM host, or restore its installed modules.
set -euo pipefail
root=$(cd -- "$(dirname -- "$0")/../.." && pwd)
action=${1:?usage: modules.sh load|restore}
case "$action" in load|restore) ;; *) exit 2 ;; esac
if sudo -n fuser /dev/kvm >/dev/null 2>&1; then
    echo 'KVM has active users; leave their modules in place.' >&2
    exit 1
fi
sudo -n modprobe -r kvm_intel
sudo -n modprobe -r kvm
if [[ "$action" == restore ]]; then
    sudo -n modprobe kvm_intel
    exit
fi
modules="$root/build/host-kvm/source/arch/x86/kvm"
if ! sudo -n insmod "$modules/kvm.ko"; then
    sudo -n modprobe kvm_intel
    exit 1
fi
if ! sudo -n insmod "$modules/kvm-intel.ko"; then
    sudo -n rmmod kvm
    sudo -n modprobe kvm_intel
    exit 1
fi
