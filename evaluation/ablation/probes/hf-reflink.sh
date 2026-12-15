#!/usr/bin/env bash
# Isolated ordinary XFS probe for cpu-15, independent of the rollout matrix.
# Requires a readable host kernel with built-in virtio-blk, xfs.ko, static
# busybox, a static C toolchain, QEMU/KVM, xfsprogs, cpio and strace.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
model="$here/../../workloads/.artifacts/public/models/distilbert/714eb0fa89d2f80546fda750413ed43d93601a13/model.safetensors"
kernel=$(uname -r)
work=$(mktemp -d)
trap 'rm -r -- "$work"' EXIT
cd "$work"
mkdir -p root/{bin,dev,proc,sys,mnt,tmp}
cc -static -Wall -O2 -o root/measure "$here/hf-reflink.c"
cp /usr/bin/busybox root/bin
ln -s busybox root/bin/sh
for binary in /usr/bin/{cp,cmp,strace} /usr/sbin/filefrag; do
    cp --parents "$binary" root/
    ldd "$binary" | awk '$1 ~ /^\// {print $1} $3 ~ /^\// {print $3}' | xargs -r cp --parents -t root/
done
cp "/lib/modules/$kernel/kernel/fs/xfs/xfs.ko" root/
cp "$model" root/input
echo '7c3919835e442510166d267fe7cbe847e0c51cd26d9ba07b89a57b952b49b8aa  root/input' | sha256sum -c --quiet
cat > root/init <<'INIT'
#!/bin/sh
export PATH=/bin:/usr/bin:/usr/sbin
busybox mount -t devtmpfs devtmpfs /dev
exec </dev/console >/dev/console 2>&1
trap 'echo TEST_ABORT; busybox poweroff -f' EXIT
set -e
busybox mount -t proc proc /proc
busybox mount -t sysfs sysfs /sys
busybox uname -r
/usr/bin/cp --version | busybox head -1
busybox insmod /xfs.ko
busybox mount -t xfs /dev/vda /mnt
busybox sha256sum /input
/usr/bin/cp --reflink=never /input /mnt/src
for mode in never always default default always never; do
    echo "mode=$mode"
    /measure initial
    set -- /mnt/src /mnt/dst
    if [ "$mode" != default ]; then set -- "--reflink=$mode" "$@"; fi
    /usr/bin/strace -qq -e trace=ioctl,copy_file_range /usr/bin/cp "$@"
    /measure after_cp
    /usr/bin/cmp /mnt/src /mnt/dst
    /measure after_cmp
    /usr/sbin/filefrag -sve /mnt/src /mnt/dst
    busybox rm /mnt/dst
done
busybox umount /mnt
echo TEST_PASS
trap - EXIT
busybox poweroff -f
INIT
chmod +x root/init
truncate -s 1536M disk
mkfs.xfs -q -m reflink=1 disk
(cd root && find . | cpio -o -H newc --quiet) > ram.cpio
timeout 80 qemu-system-x86_64 -nodefaults -no-reboot -display none -serial stdio -nic none \
    -machine q35,accel=kvm -cpu host -smp 2 -m 3072M -kernel "/boot/vmlinuz-$kernel" \
    -initrd ram.cpio -append 'console=ttyS0 quiet panic=-1' \
    -drive file=disk,if=virtio,format=raw,snapshot=on | tr -d '\r' | tee output
grep -qx TEST_PASS output
