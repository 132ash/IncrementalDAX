"""Offline, reversible b16 cache storage. Run pack, then park, and restore before reuse.

Only the two completed tasks are eligible. All links of each file have to be
accounted for by the frozen preparations and their retired runtimes. A hidden
name always denotes an unavailable file, including during interrupted restores.
Rerun the interrupted command, or run restore to undo a partial park.
"""
import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile

from .storage import LAYERS, RESERVE
from evaluation.rollout.events import canonical, check, identity
from evaluation.rollout.runtime import load_asb_runtime

BATCH = Path(__file__).resolve().parents[1] / '.artifacts/b16'
VOLUME = Path('/data/idax-branch-b16')
TASKS = {'mozilla__pdf.js-20957', 'build-cython-ext'}
INPUTS = '0734ca15e091eaffec2c89466b5af3f463d156612f8f8c473ebda24ba526eaba'
BLOCK = 4 << 20


def _hidden(path):
    return path.with_name('.' + path.name + '.b16-parked')


def _present(path):
    check(path.is_relative_to(VOLUME) and path.parent.resolve() == path.parent, 'redirected cache path')
    parked = _hidden(path)
    check(not path.is_symlink() and not parked.is_symlink(), 'cache symlink')
    check(not (path.exists() and parked.exists()), 'ambiguous parked name')
    return parked if parked.exists() else path


def _regular(path):
    s = path.lstat()
    check(stat.S_ISREG(s.st_mode) and s.st_uid == os.geteuid(), 'not an owned regular file')
    return s


def _retired():
    """Only consider the image aliases named by cleaned-up PDF and Cython receipts."""
    locations = {}
    protected = set()
    for task in TASKS:
        for pattern in (f'sampling/{task}/*/measurement/result.json',
                        'runs/' + ('pdf' if task.startswith('mozilla') else 'cython') + '-*/attempt-*/result.json'):
            for path in BATCH.glob(pattern):
                result = json.loads(path.read_bytes())
                runtime = Path(result['runtime'])
                backend = result['backend']
                check(result['service_cleanup']['verified'] is True and runtime == runtime.resolve()
                      and runtime.parent == VOLUME / 'runtime' / backend and re.fullmatch('[a-f0-9]{16}', runtime.name)
                      and runtime not in locations, 'unverified runtime')
                locations[runtime] = Path(result['prepared_cache_root'])
                for e in result.get('events', []):
                    protected.update(item['digest'] for item in e.get('ram_layers', []))
    return locations, protected


def inventory():
    check(BATCH == BATCH.resolve() and VOLUME == VOLUME.resolve(), 'redirected experiment volume')
    manifest = json.loads((BATCH / 'inputs.json').read_bytes())
    check(identity(manifest) == INPUTS and manifest['prepared'].keys() == TASKS, 'different b16 inputs')
    runtimes, protected = _retired()
    groups = {}
    for systems in manifest['prepared'].values():
        for backend, entry in systems.items():
            root = Path(entry['root'])
            check(root.parent == VOLUME / 'prepared-caches' / backend and root == root.resolve()
                  and re.fullmatch('[a-f0-9]{16}-[a-f0-9]{12}', root.name), 'unexpected cache root')
            for item in entry['files']:
                if item['metadata'] or item['size'] < 1 << 20:
                    continue
                rel = Path(item['path'])
                master = root / rel
                check(master.is_relative_to(root) and '..' not in rel.parts, 'wrong prepared path')
                candidates = [master]
                for runtime, source in runtimes.items():
                    if source != root:
                        continue
                    check(runtime.parent.name == backend, 'different cache backend')
                    candidates.append(runtime / rel)
                    if rel.name == 'overlaybd.commit':
                        digest = rel.parent.name.replace('sha256-', 'sha256:')
                        check(digest not in protected, 'cache overlaps a RAM layer')
                        candidates.append(runtime / LAYERS / (digest.replace(':', '_') + '.overlaybd.commit'))
                paths = [p for p in candidates if _present(p).exists()]
                s = _regular(_present(master))
                check((s.st_dev, s.st_ino) == (item['device'], item['inode'])
                      and len(paths) == s.st_nlink and s.st_ino not in groups
                      and all(_present(p).samefile(_present(master)) for p in paths),
                      'changed inode or unaccounted hard link')
                groups[s.st_ino] = dict(device=s.st_dev, inode=s.st_ino, mode=s.st_mode, gid=s.st_gid,
                                         size=item['size'], mtime_ns=item['mtime_ns'],
                                         paths=sorted(str(p) for p in paths))
    check(groups, 'no eligible cache files')
    return [groups[i] for i in sorted(groups)]


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _rename(src, dst):
    # renameat2(RENAME_NOREPLACE) never clobbers a new file or a dangling link.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.renameat2(-100, os.fsencode(src), -100, os.fsencode(dst), 1):
        raise OSError(ctypes.get_errno(), 'exclusive cache rename failed', str(dst))
    _sync_dir(dst.parent)


def _space(folder, size):
    check(shutil.disk_usage(folder).free > RESERVE + size, 'insufficient space above 20 GiB reserve')


def _transfer(src, dst=None, *, encode=False, expected=None):
    """Stream zstd with a bounded output and a free-space check on the destination."""
    digest, total = hashlib.sha256(), 0
    command = ['/usr/bin/zstd', '-q', '-c'] + (['-3', '-T2'] if encode else ['-d'])
    with subprocess.Popen(command, stdin=src, stdout=subprocess.PIPE) as proc:
        try:
            while data := proc.stdout.read(BLOCK):
                total += len(data)
                if expected:
                    check(total <= expected['size'], 'oversized cache backup')
                    digest.update(data)
                if dst is not None:
                    _space(BATCH if encode else VOLUME, len(data))
                    dst.write(data)
            check(proc.wait() == 0, 'zstd failed')
        finally:
            if proc.poll() is None:
                proc.kill()
    if expected:
        check(total == expected['size'] and digest.hexdigest() == expected['sha256'], 'wrong cache backup digest')


def _publish(path, write):
    _space(path.parent, BLOCK)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        try:
            write(temp)
            temp.flush()
            os.fsync(temp.fileno())
            _rename(Path(temp.name), path)
        finally:
            Path(temp.name).unlink(missing_ok=True)


def _open(path, row, *, write=False):
    stream = os.fdopen(os.open(path, (os.O_RDWR if write else os.O_RDONLY) | os.O_NOFOLLOW),
                       'r+b' if write else 'rb')
    s = os.fstat(stream.fileno())
    if ((s.st_dev, s.st_ino, s.st_mode, s.st_uid, s.st_gid, s.st_nlink) !=
            (row['device'], row['inode'], row['mode'], os.geteuid(), row['gid'], len(row['paths']))):
        stream.close()
        raise ValueError('invalid cache descriptor')
    return stream


def _hash(stream):
    stream.seek(0)
    return hashlib.file_digest(stream, 'sha256').hexdigest()


def _verify_blob(folder, row, dst=None):
    blob = folder / (row['sha256'] + '.zst')
    check(re.fullmatch('[a-f0-9]{64}', row['sha256']) and _regular(blob).st_nlink == 1, 'invalid cache blob')
    with blob.open('rb') as src:
        _transfer(src, dst, expected=row)


def _pack(folder, rows):
    for row in rows:
        path = Path(row['paths'][0])
        with _open(path, row) as src:
            s = os.fstat(src.fileno())
            check((s.st_size, s.st_mtime_ns) == (row['size'], row['mtime_ns']), 'cache has changed')
            row['sha256'] = _hash(src)
            dest = folder / (row['sha256'] + '.zst')
            if not dest.exists():
                src.seek(0)
                _publish(dest, lambda out: _transfer(src, out, encode=True))

def _verify(folder, rows, operation):
    checked = set()
    needed = 0
    for row in rows:
        paths = [Path(p) for p in row['paths']]
        hidden = all(_present(p) != p for p in paths)
        with _open(_present(paths[0]), row) as src:
            s = os.fstat(src.fileno())
            if hidden and operation == 'restore':
                check(s.st_size <= row['size'], 'oversized parked cache')
                needed += row['size'] - s.st_size
            elif not (hidden and operation == 'park' and s.st_size == 0):
                check((s.st_size, s.st_mtime_ns) == (row['size'], row['mtime_ns'])
                      and _hash(src) == row['sha256'], 'cache changed since packing')
        if row['sha256'] not in checked:
            _verify_blob(folder, row)
            checked.add(row['sha256'])
    if operation == 'restore':
        _space(VOLUME, needed)


def _move(row, *, hide):
    for name in row['paths']:
        normal = Path(name)
        current = _present(normal)
        target = _hidden(normal) if hide else normal
        if current != target:
            with _open(current, row):
                _rename(current, target)


def _park(row):
    _move(row, hide=True)
    with _open(_hidden(Path(row['paths'][0])), row, write=True) as stream:
        if os.fstat(stream.fileno()).st_size:
            check(_hash(stream) == row['sha256'], 'cache changed before parking')
            current = os.fstat(stream.fileno())
            check(current.st_nlink == len(row['paths']) and all(
                      os.path.samestat(_hidden(Path(p)).lstat(), current) and not Path(p).exists()
                      for p in row['paths']), 'cache aliases changed during parking')
            stream.truncate(0)
            os.fsync(stream.fileno())


def _restore(folder, row):
    paths = [Path(p) for p in row['paths']]
    if all(_present(p) != p for p in paths):
        with _open(_hidden(paths[0]), row, write=True) as stream:
            s = os.fstat(stream.fileno())
            check(s.st_size <= row['size'], 'oversized parked cache')
            _verify_blob(folder, row, stream)
            stream.flush()
            check(_hash(stream) == row['sha256'], 'restore checksum mismatch')
            os.utime(stream.fileno(), ns=(s.st_atime_ns, row['mtime_ns']))
            os.fsync(stream.fileno())
    _move(row, hide=False)


def execute(operation):
    check(operation in ('pack', 'park', 'restore'), 'unknown action')
    with load_asb_runtime().writer_lock():
        rows = inventory()
        folder = BATCH / 'cache-archive'
        index = folder / 'manifest.json'
        if operation == 'pack':
            folder.mkdir(mode=0o700, exist_ok=True)
            _sync_dir(BATCH)
        info = folder.lstat()
        check(folder == folder.resolve() and info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700,
              'not a private cache archive')
        if operation == 'pack' and not index.exists():
            _pack(folder, rows)
            _verify(folder, rows, operation)
            _publish(index, lambda out: out.write(canonical(dict(files=rows, digest=identity(rows), inputs=INPUTS))))
        else:
            check(_regular(index).st_nlink == 1, 'invalid cache manifest')
            saved = json.loads(index.read_bytes())
            check(saved['inputs'] == INPUTS and saved['digest'] == identity(saved['files'])
                  and rows == [{k: v for k, v in row.items() if k != 'sha256'} for row in saved['files']],
                  'cache manifest differs from original receipts')
            rows = saved['files']
            _verify(folder, rows, operation)
            for row in rows:
                if operation == 'park':
                    _park(row)
                elif operation == 'restore':
                    _restore(folder, row)
                for name in row['paths']:
                    path = Path(name)
                    current = _present(path)
                    info = _regular(current)
                    parked = operation == 'park'
                    check((current != path) == parked and info.st_ino == row['inode']
                          and info.st_size == (0 if parked else row['size'])
                          and (parked or info.st_mtime_ns == row['mtime_ns']), 'incomplete cache transition')
        return dict(action=operation, files=len(rows), links=sum(len(r['paths']) for r in rows),
                    bytes=sum(r['size'] for r in rows), unique_blobs=len({r['sha256'] for r in rows}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=('pack', 'park', 'restore'))
    print(json.dumps(execute(parser.parse_args().operation)))
