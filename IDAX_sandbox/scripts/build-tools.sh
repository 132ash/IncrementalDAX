#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
tools_root="$IDAX_SANDBOX_ROOT/build/tools-root"
mkdir -p "$tools_root"/{agentenv/bin,dev,etc,mnt/user,proc,sys/fs/cgroup}
# A local envd binary may be supplied to avoid any container dependency.
envd_binary=${IDAX_ENVD_BINARY:-$IDAX_SANDBOX_ROOT/build/envd}
if [[ ! -s "$envd_binary" ]]; then
    debugfs -c -R "dump /agentenv/envd $envd_binary" "$IDAX_SANDBOX_ROOT/build/tools-old.ext4"
    chmod +x "$envd_binary"
fi
"$envd_binary" -version
cp "$envd_binary" "$tools_root/agentenv/envd"
busybox_binary=${IDAX_BUSYBOX_BINARY:-$IDAX_SANDBOX_ROOT/build/busybox-tools}
if [[ ! -s "$busybox_binary" ]]; then
    debugfs -c -R "dump /agentenv/bin/busybox $busybox_binary" "$IDAX_SANDBOX_ROOT/build/tools-old.ext4"
    chmod +x "$busybox_binary"
fi
for applet in runsv svlogd nice; do
    "$busybox_binary" --list | rg -qx "$applet"
done
cp "$busybox_binary" "$tools_root/agentenv/bin/busybox"
cp "$IDAX_REPO_ROOT/baselines/AgentENV/tools-image/init" "$tools_root/init"
cp "$IDAX_REPO_ROOT/baselines/AgentENV/tools-image/pivot-init" "$tools_root/agentenv/pivot-init"
cp "$IDAX_SANDBOX_ROOT/build/cargo/x86_64-unknown-linux-musl/release/idax-guest" "$tools_root/agentenv/idax-guest"
python3 - "$tools_root/agentenv/pivot-init" <<'PY'
from pathlib import Path
import sys
p=Path(sys.argv[1])
s=p.read_text()
anchor='$BB mkdir -p /run/lock'
assert s.count(anchor)==1
s=s.replace(anchor,anchor+'''

# The control daemon and its executable never depend on writable root pages.
if [ -e /dev/idax-control ]; then
    /agentenv/idax-guest >/run/idax-helper.log 2>&1 &
fi
''')
p.write_text(s)
PY
chmod +x "$tools_root/init" "$tools_root/agentenv/pivot-init"
cp "$IDAX_SANDBOX_ROOT/config/tools-version" "$tools_root/agentenv/tools-drive-version"
ln -sfn /proc/self/mounts "$tools_root/etc/mtab"
truncate -s 128M "$IDAX_SANDBOX_ROOT/build/tools.ext4"
mkfs.ext4 -q -F -d "$tools_root" "$IDAX_SANDBOX_ROOT/build/tools.ext4"

# A deterministic small user image for the boot/lifecycle checks.
user_root="$IDAX_SANDBOX_ROOT/build/smoke-root"
mkdir -p "$user_root"/{bin,sbin,dev,etc,proc,sys,run,tmp,root,usr/bin,usr/local/bin,var/log}
cp /usr/bin/busybox "$user_root/bin/busybox"
for applet in sh sleep cat ls mkdir dd sync echo uname stat rm cp mv mount umount; do
    ln -sfn busybox "$user_root/bin/$applet"
done
printf '%s\n' 'root:x:0:0:root:/root:/bin/sh' > "$user_root/etc/passwd"
printf '%s\n' 'root:x:0:' > "$user_root/etc/group"
printf '%s\n' '#!/bin/sh' 'while :; do sleep 3600; done' > "$user_root/init"
chmod +x "$user_root/init"
chmod 1777 "$user_root/tmp"
truncate -s 1G "$IDAX_SANDBOX_ROOT/build/smoke-root.ext4"
mkfs.ext4 -q -F -d "$user_root" "$IDAX_SANDBOX_ROOT/build/smoke-root.ext4"
