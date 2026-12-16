"""Lossless post-run storage for large immutable layers on the experiment volume."""
from contextlib import contextmanager
from hashlib import file_digest
import os
from pathlib import Path
import re
from shutil import disk_usage
import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory

from evaluation.rollout.events import check

LAYERS = 'service/snapshot-store/repository/managed-layers'
COMMIT = re.compile(r'sha256_([0-9a-f]{64})\.overlaybd\.commit')
RESERVE = 20 << 30


def _encode(path, tmp):
    """Charge actual compressed bytes and stop before crossing the disk guard."""
    with subprocess.Popen(['zstd', '-q', '-T3', '-3', '-c', path], stdout=subprocess.PIPE) as proc:
        try:
            while block := proc.stdout.read(8 << 20):
                check(disk_usage(path.parent).free > RESERVE + len(block), 'insufficient packing reserve')
                tmp.write(block)
            check(proc.wait() == 0, 'layer compression failed')
        finally:
            if proc.poll() is None:
                proc.kill()
    tmp.flush()
    os.fsync(tmp.fileno())


def compress(path):
    """Only retire a private commit after checking the full decompressed SHA-256."""
    match = COMMIT.fullmatch(path.name)
    before = path.stat()
    check(match and not path.is_symlink() and before.st_nlink == 1, 'not a private layer')
    packed = path.with_name(path.name+'.zst')
    if not packed.exists():
        with NamedTemporaryFile(dir=path.parent) as tmp:
            _encode(path, tmp)
            if tmp.tell() >= before.st_size:
                return 0
            os.link(tmp.name, packed)
    check(not packed.is_symlink(), 'unexpected layer archive')
    with subprocess.Popen(['zstd', '-qdc', packed], stdout=subprocess.PIPE) as proc:
        digest = file_digest(proc.stdout, 'sha256').hexdigest()
        check(proc.wait() == 0 and digest == match[1], 'layer archive checksum mismatch')
    after = path.stat()
    check(before.st_ino == after.st_ino and before.st_mtime_ns == after.st_mtime_ns
          and before.st_size == after.st_size and after.st_nlink == 1, 'layer changed while packing')
    path.unlink()
    return before.st_size - packed.stat().st_size


def pack_run(result, target):
    """Only process a retired run under this batch's runtime. Exclude shared prepared images."""
    if not result.get('runtime') or not result.get('service_cleanup', {}).get('verified'):
        return 0
    runtime = Path(result['runtime'])
    check(runtime == runtime.resolve() and runtime.parent == Path(target['runtime_root'])/result['backend']
          and re.fullmatch('[a-f0-9]{16}', runtime.name), 'wrong runtime directory')
    directory = runtime/LAYERS
    check(directory == directory.resolve(), 'redirected layer store')
    saved = 0
    for path in sorted(directory.glob('sha256_*.overlaybd.commit')):
        st = path.stat()
        if st.st_nlink == 1 and st.st_size >= 8 << 20:
            saved += compress(path)
    return saved


def pack_completed(root, target):
    from evaluation.rollout.runtime import load_asb_runtime
    from ..graphs import read
    with load_asb_runtime().writer_lock():
        receipts = [*root.glob('sampling/*/*/measurement/result.json'), *root.glob('runs/*/attempt-*/result.json')]
        total = sum(pack_run(read(p), target) for p in receipts)
    print('archive saved bytes', total, flush=True)


@contextmanager
def ram_layer(runtime, save):
    """Restore privately. inspect_layer checks the digest and LSMT format."""
    from evaluation.ablation.analysis.hf_memory import recorded_layer
    try:
        path = recorded_layer(runtime, save)
    except FileNotFoundError:
        item = save['ram_layers'][-1]
        name = item['digest'].replace(':', '_')+'.overlaybd.commit'
        archive = runtime/LAYERS/(name+'.zst')
        check(COMMIT.fullmatch(name) and archive.is_file() and not archive.is_symlink()
              and 0 < item['size'] <= 17 << 30, 'missing archived RAM layer')
        with TemporaryDirectory(dir='/dev/shm') as temp:
            path = Path(temp)/name
            with path.open('xb') as out:
                subprocess.run(['zstd', '-qdc', archive], stdout=out, check=True)
            check(path.stat().st_size == item['size'], 'wrong archived layer size')
            yield path
        return
    yield path
