#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
[[ "$IDAX_BUILD_FLAVOR" == integrated ]] || { echo "Only integrated builds inject the guest helper." >&2; exit 2; }
# Avoid regenerating the same tools release with a different filesystem UUID.
tools_drive="$IDAX_BUILD_ROOT/tools.ext4"
if [[ -s "$tools_drive" && -s "$IDAX_BUILD_ROOT/smoke-root.ext4" ]]; then
    rebuild=0
    for file in "$IDAX_BUILD_ROOT/tools-source.ext4" "$IDAX_SANDBOX_ROOT/config/tools-version" \
                "$IDAX_AGENTENV_ROOT"/tools-image/{init,pivot-init} \
                "$IDAX_BUILD_ROOT/cargo/x86_64-unknown-linux-musl/release/idax-guest" "$0"; do
        [[ -s "$file" && "$tools_drive" -nt "$file" ]] || rebuild=1
    done
    if [[ $rebuild == 0 ]]; then exit 0; fi
fi
tools_root=$(mktemp -d "$IDAX_BUILD_ROOT/tools-root.XXXXXX")
trap 'rm -rf -- "$tools_root"' EXIT
mkdir -p "$tools_root"/{agentenv/bin,dev,etc,mnt/user,proc,sys/fs/cgroup}
# Extract both binaries from the exact same pinned upstream drive as A.
for file in envd bin/busybox; do
    target="$tools_root/agentenv/$file"
    debugfs -R "dump /agentenv/$file \"$target\"" "$IDAX_BUILD_ROOT/tools-source.ext4"
    chmod +x "$target"
done
for applet in runsv svlogd nice; do
    "$tools_root/agentenv/bin/busybox" --list | grep -x "$applet" >/dev/null
done
cp "$IDAX_AGENTENV_ROOT/tools-image/init" "$tools_root/init"
cp "$IDAX_AGENTENV_ROOT/tools-image/pivot-init" "$tools_root/agentenv/pivot-init"
cp "$IDAX_BUILD_ROOT/cargo/x86_64-unknown-linux-musl/release/idax-guest" "$tools_root/idax-guest"
python3 - "$tools_root" <<'PY'
from pathlib import Path
import sys

root = Path(sys.argv[1])
def inject(script, anchor, replacement):
    path = root / script
    source = path.read_text()
    if source.count(anchor) != 1:
        raise ValueError(f"Unexpected tools bootstrap in {script}")
    path.write_text(source.replace(anchor, replacement))

# Linux 6.19 treats virtio-blk without topology as rotational. At a 4 MiB
# request limit this sets 8 MiB of readahead even for small random imports.
# Apply the upstream VM's 128 KiB window before mounting the user image.
# Limit free pages held on per-CPU lists so the balloon can report them.
mount = '$BB mount -n -o rw /dev/vdb /mnt/user'
inject('init', mount, '''set_guest_limit() {
    echo "$2" > "$1" || die "cannot set $1"
    [ "$($BB cat "$1")" = "$2" ] || die "unexpected $1"
}
set_guest_limit /sys/block/vda/queue/read_ahead_kb 128
set_guest_limit /sys/block/vdb/queue/read_ahead_kb 128
set_guest_limit /proc/sys/vm/percpu_pagelist_high_fraction 128

''' + mount)

# Only /agentenv is bind-mounted into the user filesystem. Keep the helper
# on the read-only tools drive, outside that directory. Hold the executable
# across lazy unmount so launching it never races with detaching the old root.
unmount = '$BB umount -l /.pivot_old'
inject('init', unmount, 'exec 9</.pivot_old/idax-guest\n' + unmount)
lock = '$BB mkdir -p /run/lock'
inject('agentenv/pivot-init', lock, lock + '''

# /run is now tmpfs. Only the daemon should inherit the tools descriptor.
if [ -e /dev/idax-control ]; then
    /proc/self/fd/9 >/run/idax-helper.log 2>&1 &
fi
exec 9<&-
''')
PY
chmod +x "$tools_root/init" "$tools_root/agentenv/pivot-init"
cp "$IDAX_SANDBOX_ROOT/config/tools-version" "$tools_root/agentenv/tools-drive-version"
ln -sfn /proc/self/mounts "$tools_root/etc/mtab"
truncate -s 128M "$IDAX_BUILD_ROOT/tools.ext4"
mkfs.ext4 -q -F -d "$tools_root" "$IDAX_BUILD_ROOT/tools.ext4"

# A deterministic small user image for the boot/lifecycle checks.
user_root="$IDAX_BUILD_ROOT/smoke-root"
mkdir -p "$user_root"/{bin,sbin,dev,etc,proc,sys,run,tmp,root,usr/bin,usr/local/bin,var/log}
cp "$tools_root/agentenv/bin/busybox" "$user_root/bin/busybox"
for applet in sh sleep cat ls mkdir dd sync echo uname stat rm cp mv mount umount; do
    ln -sfn busybox "$user_root/bin/$applet"
done
printf '%s\n' 'root:x:0:0:root:/root:/bin/sh' > "$user_root/etc/passwd"
printf '%s\n' 'root:x:0:' > "$user_root/etc/group"
printf '%s\n' '#!/bin/sh' 'while :; do sleep 3600; done' > "$user_root/init"
chmod +x "$user_root/init"
chmod 1777 "$user_root/tmp"
truncate -s 1G "$IDAX_BUILD_ROOT/smoke-root.ext4"
mkfs.ext4 -q -F -d "$user_root" "$IDAX_BUILD_ROOT/smoke-root.ext4"
