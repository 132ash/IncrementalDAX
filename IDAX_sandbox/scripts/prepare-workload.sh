#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
task_root="$IDAX_REPO_ROOT/moti/experiments/exp3-RL-fork/workloads/xarray-6992-rl-fork"
fixture_root="$IDAX_REPO_ROOT/idaxfs/build/sparse-agent-fixtures/xarray-6992"
output="$IDAX_SANDBOX_ROOT/build/workload"
mkdir -p "$output/trace" "$IDAX_SANDBOX_ROOT/runtime/workload-mount"
cp -r "$task_root/segments" "$output/trace/"
cp "$task_root/rollouts.json" "$task_root/task.json" "$task_root/agent-sampling.json" "$output/trace/"
cp "$fixture_root/fixture.json" "$output/source-fixture.json"
cp "$IDAX_REPO_ROOT/idaxfs/benchmarks/support/agent_cache.py" "$output/agent_cache.py"
image=localhost:15000/idax/xarray-6992:fixture
if ! docker image inspect "$image" >/dev/null 2>&1; then
    # Materialize a standard OCI image from the existing real workload ext4.
    # Mount is read-only; source files and frozen actions remain untouched.
    mountpoint="$IDAX_SANDBOX_ROOT/runtime/workload-mount"
    sudo -n mount -o loop,ro,noload "$fixture_root/base.ext4" "$mountpoint"
    trap 'sudo -n umount "$mountpoint"' EXIT
    sudo -n tar -C "$mountpoint" --exclude=./lost+found -cf - . |
        docker import --change 'ENV PATH=/opt/miniconda3/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin' \
            --change 'WORKDIR /testbed' --change 'CMD ["/bin/bash"]' - "$image"
    sudo -n umount "$mountpoint"
    trap - EXIT
fi
docker push "$image"
python3 - "$fixture_root/base.ext4" "$output/identity.json" <<'PY'
import json,os,sys
from pathlib import Path
p=Path(sys.argv[1]);s=p.stat()
Path(sys.argv[2]).write_text(json.dumps(dict(source=str(p),device=s.st_dev,inode=s.st_ino,
    bytes=s.st_size,mtime_ns=s.st_mtime_ns,task='pydata__xarray-6992',
    replay='moti/experiments/exp3-RL-fork/workloads/xarray-6992-rl-fork/segments',
    image='localhost:15000/idax/xarray-6992:fixture',validation='direct bytes and task results; no SHA gate'),indent=2)+'\n')
PY
