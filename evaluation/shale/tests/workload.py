"""Exercise the task's prescribed preparation and four restores without sampling a graph."""
import argparse
import asyncio
from hashlib import sha256
import json
from pathlib import Path
import re

from evaluation.branching.graphs import TASK_ROOT, TASKS
from evaluation.workloads.tools.task_inputs import admit
from evaluation.shale.src.backend import Backend
from evaluation.shale.src.worker import archive

PROBES = {
    'pdf': '''node -e 'require("gulp"); console.log(require.resolve("gulp"))' &&
sha256sum node_modules/gulp/index.js node_modules/.package-lock.json''',
    'cython': '''python3 -B -c 'from pyknotid.spacecurves import chelpers, ccomplexity; from pyknotid import cinvariants; print(chelpers.__file__, ccomplexity.__file__, cinvariants.__file__)' &&
sha256sum pyknotid/spacecurves/c*.so pyknotid/cinvariants*.so''',
}

FILES = {'pdf': 'node_modules/gulp/index.js node_modules/.package-lock.json',
         'cython': 'pyknotid/spacecurves/c*.so pyknotid/cinvariants*.so'}
# Diagnostic only. A sync FIEMAP lets the host check the exact bytes and
# page sources of these files outside the guest after the VM has exited.
MAP_FILES = """python3 - FILES <<'SHARE_MAP'
import fcntl, json, os, struct, sys
files = []
for name in sys.argv[1:]:
    m = bytearray(32 + 56 * 256)
    struct.pack_into('<QQIIII', m, 0, 0, 2**64-1, 1, 0, 256, 0)
    with open(name, 'rb') as f:
        os.fsync(f.fileno())
        fcntl.ioctl(f, 0xc020660b, m, True)
        n, = struct.unpack_from('<I', m, 20)
        spans = [struct.unpack_from('<QQQ16xI', m, 32 + 56*i) for i in range(n)]
        files.append(dict(name=name, inode=os.fstat(f.fileno()).st_ino,
                          bytes=os.fstat(f.fileno()).st_size, spans=spans))
print(json.dumps(files))
SHARE_MAP"""


def check_extents(folder, files, hashes):
    tags = (folder / 'index/index.bin').read_bytes()
    with (folder / 'upper.raw').open('rb') as f:
        for file, digest in zip(files, hashes, strict=True):
            data = bytearray()
            if not file['spans'] or file['spans'][-1][-1] != 1:
                raise ValueError('incomplete FIEMAP')
            for offset, pos, length, flags in file['spans']:
                if (offset != len(data) or flags & ~1 or pos % 4096 or length % 4096
                        or tags[pos // 4096:(pos + length) // 4096] != bytes([2]) * (length // 4096)):
                    raise ValueError('unexpected artifact backing')
                f.seek(pos)
                data.extend(f.read(length))
            if sha256(data[:file['bytes']]).hexdigest() != digest:
                raise ValueError('sealed extent does not match the artifact')
            file['sha256'] = digest


async def exercise(args):
    task = admit(TASK_ROOT / TASKS[args.task], 'bpo')['manifest']
    e = task['execution']
    workload = dict(spec=dict(task_id=task['task_id'], image=task['image'],
                              memory_mib=task['resources']['memory_mib'], vcpu=2),
                    env=e['env'], cwd=e['cwd'], bootstrap=e['bootstrap'])
    args.out.mkdir()
    backend = Backend(args.out, args.image, workload, args.mode == 'shale-seal')
    prefix = json.loads((TASK_ROOT.parent / 'profiles/v2/dag4.json').read_text())[task['task_id']]['prefix']
    replies = {}
    files = []
    ok = False

    async def checked(sid, command):
        result = await backend.exec(sid, dict(command=command, timeout=600))
        replies.setdefault(sid, []).append(dict(command=command, **result))
        print(sid, result['exit_code'], result['stdout'][-500:], result['stderr'][-500:], flush=True)
        if result['exit_code'] != 0:
            raise RuntimeError('workload failed')
        return re.findall(r'\b[a-f0-9]{64}\b', result['stdout'])

    async def successor(name):
        sid = await backend.fork(snapshot)
        try:
            command = f'test ! -e .shale-owner && echo {name} >.shale-owner && ' + PROBES[args.task]
            if await checked(sid, command) != hashes:
                raise ValueError('artifact changed across generations')
        finally:
            await backend.delete(sid)

    try:
        root = await backend.create(workload)
        for command in prefix:
            hashes = await checked(root, command)
        if not hashes:
            raise ValueError('no inherited artifact evidence')
        await checked(root, MAP_FILES.replace('FILES', FILES[args.task]))
        files = json.loads(replies[root][-1]['stdout'])
        snapshot = await backend.snapshot(root)
        await asyncio.sleep(.1)
        await backend.delete(root)
        check_extents(args.out / root, files, hashes)
        await successor('trunk')
        async with asyncio.TaskGroup() as group:
            for name in 'ABC':
                group.create_task(successor(name))
        await backend.delete_snapshot(snapshot)
        ok = True
    finally:
        for sid in list(backend.live):
            await backend.delete(sid)
        result = dict(kind='correctness-only', passed=ok, image=backend.base, vms=backend.records,
                      replies=replies, config=backend.cfg, files=files)
        (args.out / 'receipt.json').write_text(json.dumps(result, indent=2))
        if args.archive:
            archive(args.out, args.archive)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--archive', type=Path)
    parser.add_argument('--task', choices=PROBES, required=True)
    parser.add_argument('--mode', choices=['shale-seal', 'shale-blk'], required=True)
    asyncio.run(exercise(parser.parse_args()))
