"""Compare independently converted native bases, excluding only format UUIDs."""
import hashlib
from pathlib import Path
import uuid

from evaluation.workloads.runner.events import check


def normalized_sha256(path):
    """Mask per-conversion identifiers in the LSMT header/trailer and radix root."""
    sha = hashlib.sha256()
    with path.open('rb') as stream:
        size = path.stat().st_size
        if path.name == 'root.nodes':
            header = stream.read(32)
            check(header[:8] == b'IDAXBLK1' and uuid.UUID(bytes=header[16:]).int, 'invalid native root')
            sha.update(header[:16] + bytes(16))
        else:
            offsets = (0, size - 4096) if path.name == 'base.data' else (0,)
            for offset in offsets:
                remaining = offset - stream.tell()
                while remaining:
                    chunk = stream.read(min(remaining, 4 << 20))
                    check(chunk, 'short native base')
                    sha.update(chunk)
                    remaining -= len(chunk)
                header = stream.read(92)
                check(header[:4] == b'LSMT' and str(uuid.UUID(header[56:].decode())).encode() == header[56:],
                      'invalid LSMT UUID')
                sha.update(header[:56] + bytes(36))
        for chunk in iter(lambda: stream.read(4 << 20), b''):
            sha.update(chunk)
        check(stream.tell() == size, 'base length changed')
    return sha.hexdigest()


def base_digest(prepared):
    base, = Path(prepared['root']).glob('native-cache/base-*')
    return {name: normalized_sha256(base/name) for name in ('base.data', 'base.index', 'root.nodes')}
