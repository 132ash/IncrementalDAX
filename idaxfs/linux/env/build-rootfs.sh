#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/../../env.sh"
root="$DAX_WORK/build/guest-root"
mkdir -p "$root" "$DAX_WORK/runtime/images"
exec 9>"$DAX_WORK/runtime/images/rootfs.lock"
flock -n 9 || { echo 'A guest or another rootfs build is using the base image.' >&2; exit 1; }
if [[ ! -f "$root/etc/debian_version" ]]; then
    sudo -n debootstrap --variant=minbase --include=ca-certificates noble "$root" \
        https://mirrors.ustc.edu.cn/ubuntu
fi
sudo -n tee "$root/etc/apt/sources.list" >/dev/null <<'EOF'
deb https://mirrors.ustc.edu.cn/ubuntu noble main universe
deb https://mirrors.ustc.edu.cn/ubuntu noble-updates main universe
deb https://mirrors.ustc.edu.cn/ubuntu noble-security main universe
EOF
# Deny service starts inside the build chroot; the VM uses our explicit init.
sudo -n tee "$root/usr/sbin/policy-rc.d" >/dev/null <<'EOF'
#!/bin/sh
exit 101
EOF
sudo -n chmod 755 "$root/usr/sbin/policy-rc.d"
sudo -n cp /etc/resolv.conf "$root/etc/resolv.conf"
sudo -n unshare --mount --propagation private bash -s -- "$root" <<'EOF'
set -euo pipefail
root=$1
mount -t proc proc "$root/proc"
trap 'umount "$root/proc"' EXIT
chroot "$root" apt-get update
chroot "$root" env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    build-essential ca-certificates python3 bash busybox-static iproute2 kmod \
    e2fsprogs util-linux dmsetup attr acl xfsprogs xfslibs-dev fio trace-cmd strace \
    automake autoconf libtool libtool-bin libacl1-dev libattr1-dev libaio-dev \
    liburing-dev libcap-dev libgdbm-dev libgdbm-compat-dev uuid-dev uuid-runtime \
    libssl-dev pkg-config bc gawk dbench dump indent lvm2 psmisc quota sqlite3 \
    git procps time sed grep diffutils findutils coreutils
chroot "$root" apt-get clean
EOF
sudo -n mkdir -p "$root/opt/xfstests" "$root/usr/local/bin"
sudo -n rsync -a --exclude=.git "$DAX_WORK/linux/vendor/xfstests/" "$root/opt/xfstests/"
sudo -n chroot "$root" bash -c 'cd /opt/xfstests && make -j4'
sudo -n chroot "$root" bash -c 'id fsgqa >/dev/null 2>&1 || useradd -m fsgqa'
gcc -static -O2 -Wall -Wextra -o "$DAX_WORK/build/dax-probe" "$DAX_WORK/linux/env/probe.c"
sudo -n install -m755 "$DAX_WORK/build/dax-probe" "$root/usr/local/bin/dax-probe"
sudo -n install -m755 "$DAX_WORK/linux/env/guest-init.sh" "$root/sbin/dax-init"
# Build a new image without overwriting one potentially used by a VM.
image="$DAX_WORK/runtime/images/guest-root.ext4"
test ! -e "$image.pending"
truncate -s 4G "$image.pending"
sudo -n mkfs.ext4 -q -F -b 4096 -d "$root" "$image.pending"
sudo -n chown "$(id -u):$(id -g)" "$image.pending"
mv "$image.pending" "$image"
echo "Guest image ready: $image (4 GiB sparse, tests use overlays)"
