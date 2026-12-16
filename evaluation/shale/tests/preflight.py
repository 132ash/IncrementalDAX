"""Inspect toolchain, disk, kernel and optional private image without starting VMs."""
import argparse
import grp
import json
import os
from pathlib import Path
import platform
import shutil

from evaluation.branching.graphs import TASKS, TASK_ROOT, read
from evaluation.rollout.backends import IDAX
from evaluation.rollout.events import check
from evaluation.rollout.vm.target import storage_layout
from evaluation.shale.src.build import BUILD, HERE, FC_TREE, AGENT_TREE, KERNEL, digest
from evaluation.shale.src.vm import FIRECRACKER


def preflight():
    manifest = read(BUILD / 'manifest.json')
    check(manifest.get('kind') == 'research-prototype' and manifest['kvm_host'] == platform.release()
          and manifest['firecracker_tree'] == FC_TREE and manifest['agentenv_tree'] == AGENT_TREE
          and all(digest(f) == manifest['sha256'][f.name] for f in
                  (FIRECRACKER, KERNEL, HERE / 'layers.rs', HERE / 'build.py')), 'rebuild the research VMM')
    uid = int(os.environ['SUDO_UID']) if os.getuid() == 0 else os.getuid()
    import pwd
    user = pwd.getpwuid(uid)
    device = Path('/dev/kvm').stat()
    check(uid and grp.getgrnam('kvm').gr_gid == device.st_gid in os.getgrouplist(user.pw_name, user.pw_gid)
          and device.st_mode & 0o060 == 0o060 and platform.machine() == 'x86_64'
          and os.sysconf('SC_PAGE_SIZE') == 4096 and os.access(FIRECRACKER, os.X_OK)
          and all(shutil.which(exe) for exe in ('cp', 'cpio', 'busybox', 'findmnt'))
          and not {'io', 'memory', 'cpu'} - set(Path('/sys/fs/cgroup/cgroup.subtree_control').read_text().split()),
          'missing unprivileged KVM, cgroup v2, or guest tooling')
    return manifest


def check_storage(work, target):
    config = dict(target, runtime_root=str(work / 'runtime'))
    storage = storage_layout(IDAX, config)['storage']
    check(storage['runtime']['filesystem'] in ('ext4', 'xfs'), 'requires block-backed host storage')
    for root in (Path(config['image_cache_root']), BUILD):
        check(shutil.disk_usage(root).free > 20 << 30, '20 GiB reserve')
    return config


def check_image(path, short, manifest):
    image = read(path / 'base.json')
    raw = path / 'base.raw'
    info = raw.stat()
    check(image['file_identity'] == [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]
          and image['base_index_sha256'] == digest(path / 'base/index.bin')
          and read(path / 'base/layers.json') == [str(raw.resolve())]
          and info.st_mode & 0o222 == 0 and image['image'] == read(TASK_ROOT / TASKS[short] / 'manifest.json')['image']
          and image['task'] == TASKS[short] and image['build'] == manifest['builds']['integrated']['build_id']
          and manifest['builds']['integrated']['artifacts']['kernel']['sha256'] == digest(KERNEL),
          'different image or kernel')
    return image


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', type=Path)
    parser.add_argument('--work', type=Path, default=Path('/data/idax-shale-s16'))
    args = parser.parse_args()
    result = dict(build=preflight(), ksm_before=Path('/sys/kernel/mm/ksm/run').read_text().strip())
    if args.target:
        result['storage'] = storage_layout(IDAX, check_storage(args.work, read(args.target)))['storage']
    print(json.dumps(result, indent=2))
